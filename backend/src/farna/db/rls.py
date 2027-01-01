"""Row-level security and tenant-filtering helpers.

On Postgres, tenant scoping uses set_config('app.organisation_id', value, is_local=true),
which is equivalent to SET LOCAL and supports bound parameters. The semgrep rule
rls_set_local enforces that bare SET (without is_local) is never used.

On the generic backend (SQLite, test-only), tenant scoping stores the org_id in
``session.info`` and a ``do_orm_execute`` listener injects ``WHERE organisation_id = :oid``
into every SELECT/UPDATE/DELETE automatically.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import ORMExecuteState
from sqlalchemy.orm import Session as SASession
from sqlalchemy.sql.schema import Table
from sqlalchemy.sql.selectable import Join, Select
from typing_extensions import TypeIs

from farna.settings import get_settings

_log = logging.getLogger(__name__)

_TENANT_KEY = "org_id"
_TENANT_COLUMN = "organisation_id"

# The RLS GUC names the pool-checkout reset hook clears. Module-level constant
# so any consumer of the hook is validated against one authoritative set.
#
# ``app.bootstrap_context`` (ADR 070 §2/§3, migration 0367) is the pre-auth
# grant for the four tables a legitimate flow must read BEFORE any organisation
# is known (oauth_clients, oauth_consent_states, org_memberships,
# token_families). It lives here for the same reason as
# ``app.execution_context``: it must never survive a pool checkout, or a later
# request sharing the connection would inherit it.
_RLS_CONFIG_NAMES: tuple[str, ...] = (
    "app.organisation_id",
    "app.user_id",
    "app.org_role",
    "app.execution_context",
    "app.bootstrap_context",
    "app.credential_scope",
)

#: The GUC that carries the explicit pre-auth bootstrap grant. The policy arm is
#: ``current_setting('app.bootstrap_context', true) = 'true'`` — a NULL (unset)
#: or empty-string (post-checkout reset) value fails closed.
BOOTSTRAP_CONTEXT_GUC = "app.bootstrap_context"

#: The GUC reserved for the ADR 070 §5 org-scoped-credential arm. No policy in
#: the current schema reads it.
CREDENTIAL_SCOPE_GUC = "app.credential_scope"

#: The only value ``set_rls_credential_scope`` accepts — an org-scoped API key
#: with no team. Any other value raises instead of being stored.
CREDENTIAL_SCOPE_ORG = "org"

_CREDENTIAL_SCOPE_VALUES: frozenset[str] = frozenset({CREDENTIAL_SCOPE_ORG})

_TENANT_KEY_BOOTSTRAP = "bootstrap_context"


def _set_config_statement(config_name: str) -> str:
    """Build the pool-level ``SELECT set_config(...)`` statement for a GUC reset.

    The DBAPI2 sync cursor API used by the checkout listener has no portable
    parameter binding, so the statement is interpolated — but the value is a
    GUC NAME that must come from ``_RLS_CONFIG_NAMES`` (fail closed rather
    than interpolate an unvalidated name). FAR-915 / GitHub #126 hygiene:
    callers pass only known constants today; the guard keeps it that way.
    """
    if config_name not in _RLS_CONFIG_NAMES:
        raise ValueError(f"Unknown RLS config name: {config_name!r} — must be one of {_RLS_CONFIG_NAMES}")
    return f"SELECT set_config('{config_name}', '', false)"


class OutputsRlsMismatch(RuntimeError):  # noqa: N818  # name mandated by the reviewed FAR-583 design
    """The session's RLS org context disagrees with the run_node_outputs org.

    Raised by the run_node_outputs repo module (FAR-583): the new table's
    Python-side org gate must catch what the database does not — Postgres'
    strict fail-closed policy kills a NULL-context write with 42501 anyway,
    but SQLite's ``_inject_tenant_filter`` does not cover INSERT (and raw
    text() reads bypass it entirely), so write paths REQUIRE a bound,
    matching org context and read paths reject a mismatched one here.
    """


async def read_rls_org(session: AsyncSession) -> uuid.UUID | None:
    """Read the RLS org id currently bound to *session*, or ``None``.

    The authoritative source is selected by the session's DIALECT FIRST, so the
    mechanism the dialect actually enforces is the one that is read:

    * Postgres — the ``current_setting('app.organisation_id', true)`` GUC is the
      only authoritative source. ``set_rls_org`` writes the GUC (never
      ``session.info``) on Postgres, so a populated ``session.info['org_id']`` is
      unrelated to the transaction's real RLS context and must not shadow it — a
      stale or foreign info value would otherwise report a different org than RLS
      actually enforces.
    * Generic backend (SQLite, test-only) — store the org in
      ``session.info['org_id']`` and have no GUC, so the info lookup is
      authoritative there.

    ``auth/secret_storage._read_rls_org_id`` delegates here, so this module is
    the ONE implementation of the ordering: the two paths cannot drift into
    divergent precedence (a drifted ordering on Postgres would resolve a decrypt
    against a stale or foreign org). The empty string (GUC unset) normalises to
    ``None``; a value that cannot be coerced to a UUID is treated as absent. Any
    failure executing the GUC read (non-Postgres backend without the function,
    closed session) degrades to ``None``.
    """
    dialect = await _resolve_session_dialect(session)
    if dialect == "postgresql" or dialect is None:
        # Postgres reads the GUC. An UNREADABLE dialect (``None`` — a bind
        # existed but its name could not be read) fails CLOSED to this same
        # probe rather than re-entering the info-first ordering FAR-1884
        # removes: a bind that cannot be identified might be Postgres, and
        # consulting ``session.info`` first there is the defect this change
        # exists to eliminate. A session with NO bind at all returns ``""`` and
        # keeps the generic path below.
        return await _read_guc_org(session)

    info = getattr(session, "info", None)
    if isinstance(info, dict):
        value = info.get(_TENANT_KEY)
        if value is not None:
            parsed = _coerce_org_id(value)
            if parsed is not None:
                return parsed

    # Generic backends have no ``app.organisation_id`` GUC, so this probe
    # degrades to ``None`` there (the function is absent). It is retained so a
    # session double that exposes only ``execute`` — and no resolvable dialect —
    # behaves exactly as it did before the dialect split.
    return await _read_guc_org(session)


async def _resolve_session_dialect(session: AsyncSession) -> str | None:
    """Resolve the session bind's dialect name, distinguishing the failure modes.

    Mirrors the bind dance the other dialect guards use
    (``db.crud.run.get_dialect_name``, ``db.crud.row_lock._dialect_name``) but
    classifies a failure instead of collapsing every one to ``""``:

    * a dialect name (e.g. ``"postgresql"``) when the bind's dialect is readable;
    * ``""`` when there is NO bind at all — no ``get_bind`` attribute (a session
      double exposing only ``execute``/``info``) or ``get_bind()`` raised
      ``sqlalchemy.exc.UnboundExecutionError`` (an unbound session; it is a
      subclass of ``InvalidRequestError``, which is the class caught below).
      ``""`` keeps the pre-FAR-1884 generic (``session.info``-first) read order;
    * ``None`` when a bind EXISTED but its dialect could not be read. This must
      NOT silently degrade to the generic order — that is exactly the ordering
      FAR-1884 removes on the authoritative backend — so the caller fails closed
      to the GUC probe instead, and the condition is logged loudly here.
    """
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return ""
    try:
        bind = get_bind()
        if asyncio.iscoroutine(bind):
            bind = await bind
    except InvalidRequestError:
        # No bind at all: either ``get_bind()`` raised because nothing is bound
        # (``sqlalchemy.exc.UnboundExecutionError`` — a subclass of
        # ``InvalidRequestError``, so the base catch covers it), or the session
        # is a lightweight double whose bind lookup is unavailable. Either way
        # the pre-FAR-1884 generic path is correct and must be preserved.
        return ""
    try:
        return str(bind.dialect.name)
    except AttributeError:
        # A bind existed but carried no readable dialect. Never swallow this:
        # the caller falls closed to the GUC probe rather than re-entering the
        # info-first ordering FAR-1884 exists to eliminate.
        _log.warning(
            "read_rls_org: session bind %r exposes no readable dialect; failing closed to the Postgres GUC probe",
            bind,
            exc_info=True,
        )
        return None


async def _read_guc_org(session: AsyncSession) -> uuid.UUID | None:
    """Read ``current_setting('app.organisation_id', true)``, degrading to ``None``.

    Non-Postgres backends have no such function; a closed session or a driver
    error degrades to ``None`` rather than raising — the public contract of
    :func:`read_rls_org`. The WHOLE read (``execute`` AND the ``scalar()`` fetch)
    is inside the guard: a fetch-time failure (server-side cursor, connection
    closed mid-fetch) must honour this contract too, not escape.
    """
    try:
        result = await session.execute(text("SELECT current_setting('app.organisation_id', true)"))
        raw: object = result.scalar()
    except Exception:
        return None
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip() == "":
        return None
    return _coerce_org_id(raw)


def _coerce_org_id(value: object) -> uuid.UUID | None:
    """Return a ``UUID`` when *value* is a valid UUID/str, else ``None``."""
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None


async def _ensure_active_transaction(session: AsyncSession) -> str:
    """Verify an active transaction exists and return the dialect name.

    Shared preamble for set_rls_org and set_rls_user_context to avoid
    duplicating the in_transaction guard and get_bind call.

    Works with both async (AsyncSession) and sync (Session) sessions.
    For sync sessions, get_bind() returns a sync Engine directly;
    for async sessions, it returns a coroutine that must be awaited.
    """
    if not session.in_transaction():
        raise RuntimeError("set_rls_* requires an active transaction; wrap the call in `async with session.begin():`")
    bind = session.get_bind()
    if asyncio.iscoroutine(bind):
        # AsyncSession — get_bind() returns a coroutine
        bind = await bind
    # Sync Session — get_bind() returns Engine directly
    return bind.dialect.name


async def _set_org_scope(target: AsyncSession | AsyncConnection, org_id: uuid.UUID | str) -> None:
    """Issue the ONE ``app.organisation_id`` write on *target*.

    ``set_config(name, value, is_local=true)`` is equivalent to SET LOCAL and
    supports parameterised queries (bare SET LOCAL does not accept ``$1``
    placeholders), so the scope dies at COMMIT/ROLLBACK by construction.

    Private on purpose: this is the single STATEMENT the org scope is defined
    by, and every public entry point below composes it rather than restating
    the SQL. ``db.background`` and this module are the only modules allowed to
    carry the literal.
    """
    await target.execute(
        text("SELECT set_config('app.organisation_id', :oid, true)"),
        {"oid": str(org_id)},
    )


def _target_is_connection(target: AsyncSession | AsyncConnection) -> TypeIs[AsyncConnection]:
    """Whether *target* is a raw connection rather than a session.

    A real ``AsyncConnection`` is the production shape: the dispatch and sweep
    writers in ``core.pipeline_execution`` and ``core.run_admission`` drive
    their per-org transaction off ``engine.connect()``, not a session. It has no
    session transaction guard (autobegin opens the transaction on the first
    statement) and no writable ``session.info``, so it needs only the org-scope
    write — never the session preamble (active-transaction check, bind dialect
    lookup and ``session.info`` fallback).

    The unit suites drive these helpers with lightweight doubles too. A double
    that omits ``in_transaction`` is a connection (a raw connection has no
    session guard), and a bare ``AsyncMock`` — as handed out by a mocked
    ``engine.connect()`` — auto-creates an ASYNC ``in_transaction`` coroutine
    function. A real session, or an ``AsyncMock`` spec'd to ``AsyncSession``,
    carries the real SYNCHRONOUS ``in_transaction`` method, so it keeps the
    session preamble. This is deliberately not ``isinstance(target,
    AsyncSession)``: an ``AsyncMock`` (no spec) that stands in for a session
    does not satisfy that check, but its sync ``in_transaction`` double does.
    """
    if isinstance(target, AsyncConnection):
        return True
    in_transaction = getattr(target, "in_transaction", None)
    if in_transaction is None:
        return True
    return bool(asyncio.iscoroutinefunction(in_transaction))


async def set_rls_org(session: AsyncSession | AsyncConnection, org_id: uuid.UUID | str | None) -> None:
    """Activate RLS / tenant scoping for *org_id* within the current transaction.

    Requires an active transaction — raises RuntimeError otherwise so callers
    cannot accidentally call this outside a BEGIN block and get silent no-ops.

    When *org_id* is ``None`` (system admin with no org claim), RLS is skipped
    so the operation runs unscoped — the caller must scope manually.

    Postgres: calls ``SELECT set_config('app.organisation_id', :oid, true)``.
    Generic backend (SQLite, test-only): stores *org_id* in ``session.info``
    for the ``do_orm_execute`` tenant-filter listener to pick up.

    Accepts a raw ``AsyncConnection`` as well as an ``AsyncSession``. This is
    the same widening ``db.crud.row_lock.set_mutation_row_lock_timeout`` took
    (FAR-1592), and it is why those modules no longer restate the org-scope SQL
    themselves: the statement is issued unchanged, ``is_local => true`` scopes
    it to the connection's transaction (autobegin opens it when the scope is the
    first statement), and the in-process tripwire markers are session-only by
    design because raw SQL never reaches the ORM ``do_orm_execute`` listener.
    The connection/session split is decided by :func:`_target_is_connection`.
    """
    if org_id is None:
        return

    if _target_is_connection(session):
        await _set_org_scope(session, org_id)
        return

    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await _set_org_scope(session, org_id)
    else:
        session.info[_TENANT_KEY] = org_id


async def clear_rls_org(session: AsyncSession) -> None:
    """Clear the RLS / tenant scoping bound to *session* for this transaction.

    Requires an active transaction — raises ``RuntimeError`` otherwise, exactly
    like :func:`set_rls_org`, so callers cannot believe the scope was cleared
    outside a BEGIN block.

    Postgres: writes the empty string to ``app.organisation_id`` through the
    same canonical :func:`_set_org_scope` statement ``set_rls_org`` issues, so
    the org scope keeps exactly one definition and :func:`read_rls_org`
    normalises the cleared GUC to ``None``.

    Generic backend (SQLite, test-only): removes the tenant key from
    ``session.info`` so the ``do_orm_execute`` tenant-filter listener stops
    scoping queries.
    """
    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await _set_org_scope(session, "")
    else:
        session.info.pop(_TENANT_KEY, None)


def _record_context_marker(session: AsyncSession, key: str, value: object) -> None:
    """Record an in-process RLS-context marker on ``session.info``, best-effort.

    ADR 070 Phase 1A: the non-production ``db.rls_tripwire`` listener is SYNC and
    cannot read the server-side GUCs, so the grant helpers leave a marker here
    for it. This is bookkeeping ONLY — never an authorisation input, and
    ``read_rls_org`` on Postgres still reads the GUC first.

    Tolerant of a session double with no ``info`` (the settle/neighbour unit
    suites drive these helpers with lightweight doubles): a missing marker can
    only ever make the tripwire quieter, never change a grant.
    """
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        info[key] = value


async def set_rls_user_context(session: AsyncSession, user_id: uuid.UUID, org_role: str) -> None:
    """Set the current user identity and role for team-scoped RLS policies.

    Must be called inside an active transaction alongside set_rls_org.

    Postgres: calls ``set_config`` for ``app.user_id`` and ``app.org_role``.
    Generic backends: stores values in ``session.info`` for future use.

    ``session.info`` is populated on EVERY dialect (ADR 070 tripwire): the
    non-production ``db.rls_tripwire`` listener is sync and cannot read the
    server-side GUCs, so it needs an in-process marker that this session was
    given an identity.  ``info`` is bookkeeping only — never an authorisation
    input, and ``read_rls_org`` on Postgres still ignores it.
    """
    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await session.execute(
            text("SELECT set_config('app.user_id', :uid, true)"),
            {"uid": str(user_id)},
        )
        await session.execute(
            text("SELECT set_config('app.org_role', :role, true)"),
            {"role": org_role},
        )
    _record_context_marker(session, "user_id", user_id)
    _record_context_marker(session, "org_role", org_role)


async def set_rls_execution_context(session: AsyncSession) -> None:
    """Mark the transaction as internal execution (org-scoped, team-blind).

    Background machinery (executor, cron, dispatch, recovery, cost controller,
    housekeeping) reads team-scoped tables with org scope only — there is no
    single user context for a run. The ``rls_team_isolation`` policy ORs in
    ``app.execution_context`` so internal reads see all org rows while
    user-facing sessions (which never set it) stay team-filtered.

    Must be called inside an active transaction alongside set_rls_org.

    ``session.info["execution_context"]`` is set on EVERY dialect for the same
    ADR 070 tripwire reason as ``set_rls_user_context`` above: the marker is
    in-process bookkeeping for a sync listener, never an authorisation input.
    """
    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await session.execute(
            text("SELECT set_config('app.execution_context', 'true', true)"),
        )
    _record_context_marker(session, "execution_context", True)


async def set_rls_bootstrap_context(session: AsyncSession) -> None:
    """Grant the transaction-scoped pre-auth bootstrap read (ADR 070 §2/§3).

    Four tables must be readable BEFORE any organisation is known — the OAuth
    client lookup, the consent-state handoff, org-membership resolution for
    login/SSO, and the refresh-token family. Their legacy policies said
    ``... OR current_setting('app.organisation_id') IS NULL``, which the
    pool-checkout reset turns into ``NULLIF('','') IS NULL`` — i.e. *any*
    unbound session read *every* row. "No context" must not mean "everything".

    Migration 0367 replaces that NULL arm with an explicit arm on THIS GUC, so
    a pre-context read only succeeds when the caller has said, in so many
    words, that it is performing a pinned bootstrap lookup.

    Transaction-local (``set_config(..., is_local=true)``), so it dies at
    COMMIT/ROLLBACK by construction; ``app.bootstrap_context`` is also in
    ``_RLS_CONFIG_NAMES``, so the pool-checkout reset clears it. Requires an
    active transaction — raises ``RuntimeError`` otherwise, exactly like
    :func:`set_rls_execution_context`.

    Prefer :func:`bootstrap_read` (which clears the grant again) unless the
    whole remaining transaction is the pre-auth flow.
    """
    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await session.execute(
            text("SELECT set_config(:name, 'true', true)"),
            {"name": BOOTSTRAP_CONTEXT_GUC},
        )
    else:
        info = getattr(session, "info", None)
        if isinstance(info, dict):
            info[_TENANT_KEY_BOOTSTRAP] = True


async def set_rls_credential_scope(session: AsyncSession, credential_scope: str | None) -> None:
    """Bind the ADR 070 §5 org-scoped-credential arm for the current transaction.

    Called ONLY with a value derived from the server-side principal binding
    (:func:`farna.auth.dependencies.credential_scope_for_principal`) — never from
    request input. ``credential_scope`` is drawn from a closed vocabulary
    (``CREDENTIAL_SCOPE_ORG``) so an arbitrary caller cannot store a client
    string: a value outside the set raises ``ValueError``. ``None`` is a
    deliberate no-op (the GUC stays unset, failing closed), so every principal
    that is not an org-scoped API key with no team writes nothing.

    Transaction-local (``set_config(..., is_local=true)``) so it dies at
    COMMIT/ROLLBACK by construction, and it is in ``_RLS_CONFIG_NAMES`` so the
    pool-checkout reset clears it. Requires an active transaction — raises
    ``RuntimeError`` otherwise, exactly like :func:`set_rls_execution_context`.

    This is the ONE place the ``app.credential_scope`` GUC is written.
    """
    if credential_scope is None:
        return
    if credential_scope not in _CREDENTIAL_SCOPE_VALUES:
        raise ValueError(
            f"Unknown RLS credential scope: {credential_scope!r} — must be one of {sorted(_CREDENTIAL_SCOPE_VALUES)}",
        )

    dialect = await _ensure_active_transaction(session)

    if dialect == "postgresql":
        await session.execute(
            text("SELECT set_config(:name, :scope, true)"),
            {"name": CREDENTIAL_SCOPE_GUC, "scope": credential_scope},
        )


async def clear_rls_bootstrap_context(session: AsyncSession) -> None:
    """Drop the bootstrap grant for the rest of the transaction.

    Sets the GUC to ``'false'`` (not ``''``) so the state is explicit on every
    backend; both fail the ``= 'true'`` policy arm. A statement on an ABORTED
    transaction raises, so the failure is swallowed at debug level — the
    transaction's own rollback discards a LOCAL GUC anyway, so there is nothing
    to recover.
    """
    if not getattr(session, "in_transaction", lambda: False)():
        return
    try:
        dialect = await _ensure_active_transaction(session)
        if dialect == "postgresql":
            await session.execute(
                text("SELECT set_config(:name, 'false', true)"),
                {"name": BOOTSTRAP_CONTEXT_GUC},
            )
        else:
            info = getattr(session, "info", None)
            if isinstance(info, dict):
                info.pop(_TENANT_KEY_BOOTSTRAP, None)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.debug("rls.bootstrap_context_clear_failed — transaction already unwound", exc_info=True)


@asynccontextmanager
async def bootstrap_read(session: AsyncSession) -> AsyncIterator[None]:
    """Scope the pre-auth bootstrap grant to one pinned lookup.

    Usage (inside an already-open transaction)::

        async with bootstrap_read(session):
            row = await get_oauth_client_by_client_id(session, client_id)

    The grant is set before the block and cleared after it, so a transaction
    that resolves a pre-auth identity and then continues into org-scoped work
    cannot carry the widening with it. Every call site pins an exact key
    (``client_id`` / consent ``state`` / ``token hash`` / ``account + org``) —
    the grant authorises the *lookup*, never a table-wide scan.
    """
    await set_rls_bootstrap_context(session)
    try:
        yield
    finally:
        await clear_rls_bootstrap_context(session)


def register_rls_reset_hook(engine: AsyncEngine) -> None:
    """Register a pool-checkout listener that clears stale org context.

    Postgres: Sets ``app.organisation_id`` to the empty string at session level
    whenever a connection is checked out from the pool. Combined with
    set_config(is_local=true) (which reverts to the session-level value on
    transaction end), this guarantees no org_id leaks across requests sharing
    a pooled connection.

    Generic backends: no-op (session.info is scoped to the session, not the
    connection pool, so there is nothing to reset at the pool level).

    Must be called once after the engine is created, typically in session.py.

    Note: For asyncpg, ``set_config`` is already transaction-scoped via
    ``is_local=true``, so the pool-level reset is defense-in-depth only.
    The sync connection API (``cursor()``) is compatible with all DBAPI2
    drivers including asyncpg's sync proxy.
    """
    dialect = engine.dialect.name
    if dialect != "postgresql":
        _log.info("Skipping pool-level RLS reset hook — %s backend", dialect)
        return

    @event.listens_for(engine.sync_engine, "checkout")
    def _reset_org_on_checkout(
        dbapi_connection: object,
        _connection_record: object,
        _connection_proxy: object,
    ) -> None:
        try:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            try:
                for config_name in _RLS_CONFIG_NAMES:
                    cursor.execute(_set_config_statement(config_name))
            finally:
                cursor.close()
        except AttributeError:
            _log.warning(
                "rls_reset_hook: sync cursor API not available on this driver",
                exc_info=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning(
                "rls_reset_hook: failed to clear RLS session context on checkout",
                exc_info=True,
            )


def _operation_label(execute_state: ORMExecuteState) -> str:
    """Human label for the statement kind in the missing-context debug log."""
    if execute_state.is_select:
        return "select/update/delete"
    if execute_state.is_update:
        return "update/delete"
    return "delete"


def _log_missing_org_context(execute_state: ORMExecuteState) -> None:
    """Debug-log a scoped statement executed with no org context set."""
    if not (execute_state.is_select or execute_state.is_update or execute_state.is_delete):
        return
    _log.debug(
        "_inject_tenant_filter: no org_id in session.info for %s on %s",
        _operation_label(execute_state),
        execute_state.statement,
    )


def _apply_entity_tenant_filter(stmt: Any, entity: Any, org_id: Any) -> tuple[Any, bool]:
    """Add the tenant predicate for one entity; return (statement, applied)."""
    if entity is None or entity is object:
        return stmt, False
    if not hasattr(entity, _TENANT_COLUMN):
        return stmt, False
    return stmt.where(getattr(entity, _TENANT_COLUMN) == org_id), True


def _inject_from_column_descriptions(
    stmt: Any,
    org_id: Any,
) -> tuple[Any, bool]:
    """Inject for every entity exposed via ``column_descriptions`` (SELECTs)."""
    if not hasattr(stmt, "column_descriptions"):
        return stmt, False
    injected = False
    for desc in stmt.column_descriptions:
        stmt, applied = _apply_entity_tenant_filter(stmt, desc.get("entity"), org_id)
        injected = injected or applied
    return stmt, injected


def _inject_from_mapper_classes(
    stmt: Any,
    execute_state: ORMExecuteState,
    org_id: Any,
) -> tuple[Any, bool]:
    """Inject for every mapper exposed via ``all_mappers`` (UPDATE/DELETE).

    ``ORMExecuteState.all_mappers`` is the SQLAlchemy 2.1 API: for a Core bulk
    ``UPDATE``/``DELETE`` it is ``[bind_mapper]`` (the statement's main subject)
    and for a ``SELECT`` it is the column-description mappers. Iterating it —
    rather than the fabricated ``all_mapper_classes`` attribute the old guard
    keyed off, which SQLAlchemy never exposes — is what makes the DML arm
    reachable. The read is a direct attribute access, never a ``getattr``
    fallback, so a future SQLAlchemy rename fails loudly here instead of
    silently disabling the tenant filter (fail-closed for a security control).
    """
    mappers = execute_state.all_mappers
    if not mappers:
        return stmt, False
    injected = False
    for mapper in mappers:
        stmt, applied = _apply_entity_tenant_filter(stmt, mapper.class_, org_id)
        injected = injected or applied
    return stmt, injected


def _org_scoped_table_names() -> set[str]:
    """Return the table NAME of every org-scoped model.

    Built from the live ORM registry (``Base.registry.mappers``). ``farna.db.models``
    is imported lazily: it is a heavy package, and by the time any ORM statement
    executes a class can only be referenced after its module has already been
    imported, so the registry is fully populated — importing it at module scope
    would instead pull the whole model tree into ``rls``'s import graph. Only
    classes carrying an ``organisation_id`` column are included, so a bare-count
    FROM table is scoped iff its mapped class is org-scoped. A set of table NAMES
    (unique per schema) is returned — not the class, which no caller needs — so the
    lookup is robust against the annotated-table wrapper SQLAlchemy puts in a
    statement's FROM clause.
    """
    from farna.db.models.base import Base

    names: set[str] = set()
    for mapper in Base.registry.mappers:
        if _TENANT_COLUMN not in {attr.key for attr in mapper.column_attrs}:
            continue
        table = mapper.local_table
        if isinstance(table, Table):
            names.add(table.name)
    return names


def _collect_outer_from_tables(element: Any, out: list[Table]) -> None:
    """Append the real tables in *element*'s outer FROM, never descending.

    Only the statement's OUTER FROM is a safe source for a WHERE predicate: a
    table that lives only INSIDE a subquery or CTE is not addressable from the
    outer query, so adding ``table.organisation_id = :oid`` there would pull the
    table into the outer FROM as a second element (a cartesian product) and
    silently change the result. A ``Join`` is walked on both sides; anything else
    (``Subquery``, ``CTE``, ``Select``, raw ``TextClause``) is skipped rather than
    scoped, so an unreachable table is left alone instead of corrupting the query.
    """
    if isinstance(element, Table):
        out.append(element)
        return
    if isinstance(element, Join):
        _collect_outer_from_tables(element.left, out)
        _collect_outer_from_tables(element.right, out)


def _inject_from_from_tables(
    stmt: Any,
    org_id: Any,
) -> Any:
    """Third arm: scope a bare aggregate by the tables in its outer FROM.

    Reached only when the column-description and mapper arms injected nothing —
    the shape ``select(func.count()).select_from(Model)`` (and its joins) that
    exposes no entity to anchor on. ``find_tables`` is NOT used directly because
    it descends into subqueries/CTEs and would return a table that the outer query
    cannot address; the FROM clause is walked at outer depth instead. Each real
    outer FROM table whose mapped class carries ``organisation_id`` gains one
    ``table.organisation_id = :oid`` predicate; a table with no org column, or one
    that is not a real outer table, is skipped without raising. Returns the
    (possibly rewritten) statement; the caller detects an injected predicate by
    object identity, so an unscoped statement is returned unchanged.
    """
    if not isinstance(stmt, Select):
        # Only a real ``Select`` exposes a single outer FROM to recover.
        # ``CompoundSelect`` (UNION/EXCEPT/INTERSECT) and ``TextualSelect`` are
        # ``SelectBase`` subclasses that lack ``get_final_froms``/``where``, so
        # narrowing to ``Select`` leaves a compound/textual statement unchanged
        # (nothing to scope) instead of raising on a missing method. Guarding on the
        # actual type also keeps a statement with no introspectable FROM untouched —
        # ``execute_state.is_select`` is a flag a test double can set on a
        # non-selectable object.
        return stmt
    # ``get_final_froms`` / ``where`` are declared on ``Select``; the parameter is
    # typed ``Any``, so alias it to a fresh ``Any`` for the rewrite chain.
    selectable: Any = stmt
    table_names = _org_scoped_table_names()
    outer_tables: list[Table] = []
    for element in selectable.get_final_froms():
        _collect_outer_from_tables(element, outer_tables)
    seen: set[str] = set()
    for table in outer_tables:
        name = table.name
        # A name in ``table_names`` is, by construction, a mapper's local table
        # carrying ``organisation_id`` — so no separate column re-check is needed.
        if name in seen or name not in table_names:
            continue
        seen.add(name)
        selectable = selectable.where(table.c[_TENANT_COLUMN] == org_id)
    return selectable


def _inject_tenant_filter(execute_state: ORMExecuteState) -> None:
    """ORM execute listener that injects ``WHERE organisation_id = :oid``.

    Reads ``org_id`` from ``session.info`` (set by ``set_rls_org``) and adds
    the WHERE clause to every SELECT, UPDATE, and DELETE statement targeting
    a model that has an ``organisation_id`` column.
    """
    org_id = execute_state.session.info.get(_TENANT_KEY)
    if org_id is None:
        _log_missing_org_context(execute_state)
        return

    if not (execute_state.is_select or execute_state.is_update or execute_state.is_delete):
        return

    stmt = execute_state.statement

    # SELECT / bulk operations expose entities via column_descriptions.
    stmt, injected = _inject_from_column_descriptions(stmt, org_id)

    # ORM UPDATE/DELETE expose their main subject via all_mappers / bind_mapper.
    if not injected:
        stmt, injected = _inject_from_mapper_classes(stmt, execute_state, org_id)

    # A bare aggregate (``select(func.count()).select_from(Model)``) exposes no
    # entity to either arm above, but still names org-scoped tables in its FROM.
    # Reached only when neither prior arm injected, so a statement is never
    # double-scoped. The arm returns the statement unchanged when it scoped
    # nothing, so an identity check detects whether a predicate was added.
    if not injected and execute_state.is_select:
        scoped_stmt = _inject_from_from_tables(stmt, org_id)
        if scoped_stmt is not stmt:
            stmt = scoped_stmt
            injected = True

    if injected:
        execute_state.statement = stmt


def register_tenant_filter() -> None:
    """Register a ``do_orm_execute`` listener on the ORM ``Session`` class
    (propagates to ``AsyncSession`` instances).

    Only activates for non-Postgres backends where RLS is unavailable.
    Reads ``org_id`` from ``session.info`` (set by ``set_rls_org``) and injects
    ``WHERE organisation_id = :oid`` into every SELECT, UPDATE, and DELETE.

    This is the generic-backend counterpart to Postgres RLS — it makes the
    same 200+ CRUD functions and 30+ route handlers work on SQLite (test-only)
    without any code changes.
    """
    db_type = get_settings().db.lower()
    if db_type == "postgres":
        _log.info("Skipping ORM tenant filter — Postgres RLS handles scoping")
        return

    _log.info("Registering ORM tenant filter for %s backend", db_type)
    event.listen(SASession, "do_orm_execute", _inject_tenant_filter)
