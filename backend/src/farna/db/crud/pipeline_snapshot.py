"""Create immutable execution snapshots from the editable pipeline graph."""

import asyncio
import copy
import hashlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from farna.connectors.credential_issuance import (
    agent_identities_for_nodes,
    agent_identity_for_node,
    connector_credential_class,
)
from farna.core.composite_engine.expander import (
    ENVIRONMENT_PROFILE_PINS_SCHEMA_VERSION,
    ENVIRONMENT_PROFILE_SCOPE_SOURCE_FIELD,
    NODE_ENV_PROFILE_INVALID,
    RESOLVED_ENVIRONMENT_PROFILE_FIELD,
    AgentVersionBindingError,
    EnvironmentProfileBindingError,
    build_pin_entry,
    canonical_profile_id_text,
    canonical_profile_runtime_digest,
    expand_composites_in_graph,
    is_environment_profile_team_mismatch,
    profile_missing_error,
    profile_team_mismatch_error,
    resolve_node_environment_profile_binding_for_mint,
    validate_effective_environment_profile_capabilities,
)
from farna.core.exceptions import SnapshotLockNotAvailableError
from farna.core.model_class_registry import ModelClassResolutionError, resolve_graph_model_classes
from farna.db.crud.agent_version import load_agent_versions
from farna.db.crud.team_scope import team_blind_org_scope
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.parameter_set import ParameterSet
from farna.db.models.pipeline import Pipeline, read_pipeline_config
from farna.db.models.pipeline_edge import PipelineEdge
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_gate import PolicyGate
from farna.db.models.schema import Schema
from farna.db.models.snapshot_agent_pin import (
    AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT,
    AGENT_NOT_EXECUTABLE,
    AGENT_VERSION_AGENT_MISMATCH,
    AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING,
    AGENT_VERSION_KIND_MISMATCH,
    AGENT_VERSION_KIND_NODE_TYPES,
    AGENT_VERSION_MODEL_CLASS_MISMATCH,
    AGENT_VERSION_NOT_FOUND,
    AGENT_VERSION_NOT_PUBLISHED,
    NODE_AGENT_VERSION_INVALID,
    RESOLVED_AGENT_VERSION_FIELD,
    AgentVersionDefinitionError,
    SnapshotAgentPin,
    agent_version_required_capabilities,
    build_agent_pins_summary,
    capability_mismatch_error_code,
    effective_harness_for_version,
    effective_model_class_for_version,
    missing_profile_capabilities,
    required_capabilities_for_version,
    validate_agent_version_shape_definition,
)
from farna.db.models.snapshot_schema_pin import SnapshotSchemaPin
from farna.db.soft_delete import include_soft_deleted
from farna.db.sqlstates import is_row_lock_timeout, sqlstate_of
from farna.db.url_utils import split_engine_sslmode
from farna.settings import get_settings


def _ids(values: Iterable[Any]) -> set[uuid.UUID]:
    return {uuid.UUID(str(value)) for value in values if value is not None}


def _pipeline_lock_keys(pipeline_id: uuid.UUID) -> tuple[int, int]:
    """Derive two int4 advisory lock keys from a pipeline UUID using MD5."""
    digest = hashlib.md5(str(pipeline_id).encode("ascii"), usedforsecurity=False).digest()
    key1 = int.from_bytes(digest[:4], "big", signed=True)
    key2 = int.from_bytes(digest[4:8], "big", signed=True)
    return (key1, key2)


# FAR-527: bounded-wait acquisition of the snapshot advisory lock. Snapshot
# creation is a fast graph copy, so contention between two near-simultaneous
# run-starts resolves in milliseconds — a short retry loop nearly always
# succeeds where a single pg_try_advisory_lock attempt raised and the caller
# silently dropped the trigger. Module-level so tests can patch them.
#
# FAR-1625: the budget was widened from 5 to cover the reproduced burst (12
# simultaneous triggers for one pipeline); the wall-clock bound below still caps
# the worst case.
SNAPSHOT_LOCK_ATTEMPTS = 40
SNAPSHOT_LOCK_RETRY_SLEEP_SECONDS = 0.1

# FAR-1287: bound on the WHOLE acquisition (connect + poll). The poll budget
# above is 40 x 0.1s of sleeps (4s), so 5s is several times the normal case while
# staying far below the main pool's 30s ``pool_timeout`` — a saturated or dead
# lock source fails fast as SnapshotLockNotAvailableError instead of stalling a
# waiter (and a route) for half a minute. Module-level so tests can patch it.
_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_SECONDS = 5.0

# FAR-1287: one dedicated NullPool engine per source URL (see
# ``_dedicated_lock_engine``). Cached at module level like ``db.session``'s
# shared engine; a NullPool engine holds no pooled connections between calls,
# so the entry costs nothing but the engine object.
_SNAPSHOT_LOCK_ENGINES: dict[str, AsyncEngine] = {}

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# FAR-1287 Part 2: snapshot_version allocation backstop
# ---------------------------------------------------------------------------
# FAR-1625 serialises the version read+insert with a transaction-scoped row lock
# on the pipelines row — see :func:`_acquire_snapshot_allocation_lock`. The
# OPTIMISTIC retry below is kept as a DEFENSIVE BACKSTOP: a SAVEPOINT contains
# the read+insert and an ``IntegrityError`` on that unique constraint is rolled
# back to the savepoint and retried with a freshly read version. With the
# allocation lock in place a collision should essentially never occur, but if the
# lock is ever bypassed (a caller outside a transaction, a backend without row
# locks) the retry still contains a two-creator collision rather than surfacing
# it. Module-level so tests can patch the bound.
SNAPSHOT_VERSION_ATTEMPTS = 3

# The unique constraint whose violation identifies an allocation collision.
_SNAPSHOT_VERSION_CONSTRAINT = "uq_pipeline_snapshot_version"

# SQLSTATE ``insufficient_privilege`` — what Postgres raises when
# ``pg_terminate_backend`` is called by a role that is neither superuser nor a
# member of ``pg_signal_backend``.
_INSUFFICIENT_PRIVILEGE_SQLSTATE = "42501"


class SnapshotVersionAllocationError(IntegrityError):
    """Raised when the bounded snapshot_version allocation retry is exhausted.

    Subclasses ``IntegrityError`` on purpose: the collision it reports is
    exactly the unique-constraint failure callers already handle, so every
    existing ``except IntegrityError`` arm (route → 409 via ``handle_db_errors``,
    trigger engine, MCP) keeps its current mapping while this subclass carries a
    specific, actionable message. It is raised — never a silent ``None`` — after
    ``SNAPSHOT_VERSION_ATTEMPTS`` attempts, with the original driver error
    chained as ``__cause__``.
    """

    def __init__(self, pipeline_id: uuid.UUID, attempts: int) -> None:
        self.pipeline_id = pipeline_id
        self.attempts = attempts
        message = f"could not allocate snapshot_version for pipeline {pipeline_id} after {attempts} attempts: concurrent creators kept colliding on {_SNAPSHOT_VERSION_CONSTRAINT}"
        super().__init__(message, {}, RuntimeError(message))


class SnapshotLockTerminateDeniedError(RuntimeError):
    """``pg_terminate_backend`` refused: the database role lacks the signal right.

    ``pg_terminate_backend`` requires superuser or membership in the
    ``pg_signal_backend`` predefined role. The endpoint that raises this stays
    live and answers with a typed 403 so an operator sees the exact grant to
    apply (``GRANT pg_signal_backend TO "<app role>";``) instead of a generic
    500. Raised by :func:`terminate_snapshot_lock_holders`.
    """

    def __init__(self, sqlstate: str | None) -> None:
        self.sqlstate = sqlstate
        super().__init__('the database role is not permitted to terminate other backends: pg_terminate_backend requires superuser or membership in pg_signal_backend (GRANT pg_signal_backend TO "<app role>";)')


def _snapshot_lock_engine(session: AsyncSession) -> AsyncEngine:
    """Resolve the engine that owns this caller's snapshot advisory locks.

    FAR-1287: the lock connection must NEVER be checked out of the caller's
    pool. Snapshot creation therefore draws it from a DEDICATED NullPool engine
    (:func:`_dedicated_lock_engine`) instead of ``session.bind``'s pool — so a
    burst of concurrent snapshot creations cannot consume a second main-pool
    slot per call and push every waiter into the 30s pool checkout timeout.

    The lock must also never live on the caller's *session*: the caller's
    transaction is frequently aborted by the time the ``finally`` runs (the
    ``ProgrammingError`` at snapshot-version read, an ``IntegrityError`` at
    ``flush``), and a ``pg_advisory_unlock`` issued from an aborted session is
    rejected (SQLSTATE 25P02 / SQLAlchemy ``PendingRollbackError``). Because the
    lock is SESSION-scoped, ROLLBACK does not release it either — the pooled
    connection goes back to the pool still holding it and snapshot creation
    fails permanently with ``snapshot_lock_busy`` (observed on control.farna.dev as
    HTTP 503 "Pipeline snapshot lock unavailable after 5 attempts").

    Engine derivation, verified against the pinned SQLAlchemy 2.1.1:
    ``AsyncSession.bind`` IS the ``AsyncEngine`` (or ``AsyncConnection``) the
    session was built from; ``AsyncSession.get_bind()`` is documented as
    "currently not used by AsyncSession" and returns the *sync*
    ``Engine``/``Connection``, which cannot drive an async connect. A session
    with no usable engine binding is a hard error, never a fallback to the
    caller's own connection.

    Module-level and side-effect-free: unit tests mock ``session.bind`` and
    monkeypatch :func:`_dedicated_lock_engine`, so they never reach a real engine.
    """
    bind = session.bind
    if isinstance(bind, AsyncEngine):
        return _dedicated_lock_engine(bind)
    raise RuntimeError(f"create_snapshot_from_live_graph requires a session bound to an AsyncEngine so the snapshot advisory lock can live on a dedicated connection; got {type(bind).__name__}")


def _dedicated_lock_engine(bind: AsyncEngine) -> AsyncEngine:
    """Return the cached NullPool lock engine for *bind*'s database.

    Keyed by the caller engine's URL (including credentials), so the lock always
    lands in the SAME database the snapshot is written to — a lock keyed to some
    other URL would serialise nothing. One engine per distinct URL, exactly like
    ``db.session.get_shared_engine()``.

    ``poolclass=NullPool`` is what satisfies both FAR-1287 requirements at once:
    there are no pooled slots to contend (nothing to starve the main pool with,
    nothing to time out after 30s), and ``close()`` physically ends the PG
    session, so a released lock can never outlive its connection.

    This is the monkeypatch seam unit tests replace.
    """
    key = bind.url.render_as_string(hide_password=False)
    engine = _SNAPSHOT_LOCK_ENGINES.get(key)
    if engine is None:
        engine = _build_lock_engine(bind)
        _SNAPSHOT_LOCK_ENGINES[key] = engine
    return engine


def _build_lock_engine(bind: AsyncEngine) -> AsyncEngine:
    """Build the NullPool lock engine for *bind*'s database.

    Connect args mirror ``db.session._build_engine`` so a lock connection behaves
    like every other application connection and nothing can drift:

    * ``timeout=10`` — the app's connect timeout (the acquisition bound below
      is tighter anyway);
    * Postgres: ``statement_cache_size=0`` (the asyncpg prepared-statement cache
      is incompatible with HAProxy) and the deployment's TLS posture.

    The TLS value is read from ``settings.database_url``, NOT ``bind.url``:
    ``_build_engine`` has already split ``sslmode`` out of the URL it stores on
    the engine (FAR-1440), so reading it back from ``bind.url`` would always
    resolve to "absent" and silently downgrade a TLS deployment to plaintext.
    ``split_engine_sslmode`` is the single gate every asyncpg factory routes
    through, and it already resolved the deployment's posture once at boot.

    Deliberately NOT mirrored: pool sizing and ``pool_pre_ping`` — a NullPool
    engine has no pool to size and opens a fresh connection per checkout, so a
    ping would be a wasted round trip. No RLS reset hook either: this connection
    only ever runs advisory-lock SQL, never ORM queries.
    """
    connect_args: dict[str, Any] = {"timeout": 10}
    if str(bind.url.drivername).startswith("postgres"):
        # ssl is None exactly when settings is not a Postgres URL (a SQLite
        # test-only deployment), whose driver takes none of these knobs.
        _, ssl = split_engine_sslmode(get_settings().database_url)
        if ssl is not None:
            connect_args["ssl"] = ssl
            connect_args["statement_cache_size"] = 0
    return create_async_engine(bind.url, poolclass=NullPool, connect_args=connect_args)


async def _dispose_snapshot_lock_connection(lock_conn: AsyncConnection, *, can_pool: bool) -> None:
    """Dispose the dedicated lock connection — ALWAYS, even under cancellation.

    ``can_pool=True`` (the lock is provably not held): a plain ``close()`` ends
    the physical session on the NullPool lock engine, which releases every
    advisory lock it holds.

    ``can_pool=False`` (the lock state is unknown — the unlock attempt was
    interrupted, or acquisition itself was interrupted): ``invalidate()`` is kept
    as belt-and-braces. On a POOLED engine this distinction is load-bearing
    (verified against real Postgres: pooled ``close()`` left the lock in
    ``pg_locks``, ``invalidate()`` dropped it to 0, only NullPool's ``close()``
    physically ends the session), and an unexpected non-NullPool engine must
    never be handed back to a pool still holding the lock.

    ``asyncio.shield`` is what keeps ``asyncio.CancelledError`` from stranding
    the connection: a cancellation delivered mid-dispose fails THIS ``await``
    but the dispose coroutine already wrapped by the shield keeps running to
    completion, so the lock cannot leak. The ``CancelledError`` still propagates
    afterwards (it is re-raised here), so the caller's own cancellation is
    never swallowed.
    """
    dispose = lock_conn.close() if can_pool else lock_conn.invalidate()
    try:
        await asyncio.shield(dispose)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Best-effort teardown: report loudly (a failed teardown can strand a
        # lock) but never mask the caller's error.
        _log.warning("snapshot_lock_connection_dispose_failed", exc_info=True)


async def _open_and_poll_snapshot_lock(
    engine: AsyncEngine,
    *,
    pipeline_id: uuid.UUID,
    key1: int,
    key2: int,
) -> AsyncConnection:
    """Open a dedicated connection and poll for the per-pipeline advisory lock.

    Runs inside :func:`_acquire_snapshot_lock`'s ``asyncio.wait_for`` bound, so a
    lock source that hangs (dead host, saturated Postgres) is cancelled and
    disposed rather than left waiting. Keeps FAR-527's bounded-wait semantics:
    up to ``SNAPSHOT_LOCK_ATTEMPTS`` ``pg_try_advisory_lock`` attempts sleeping
    ``SNAPSHOT_LOCK_RETRY_SLEEP_SECONDS`` between them, raising
    ``SnapshotLockNotAvailableError`` once the budget is exhausted (mirrors
    ``core.runner_capacity._acquire_sweep_dedup_lock``).

    The returned connection HOLDS the lock and must be handed to
    :func:`_release_snapshot_lock`. Every path that leaves without it disposes
    the connection first, so an interrupted attempt can never strand the
    connection (and its lock).
    """
    lock_conn = await engine.connect()
    acquired = False
    exhausted = False
    try:
        for attempt in range(1, SNAPSHOT_LOCK_ATTEMPTS + 1):
            lock_result = await lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:key1, :key2)"),
                {"key1": key1, "key2": key2},
            )
            if lock_result.scalar_one():
                acquired = True
                break
            if attempt < SNAPSHOT_LOCK_ATTEMPTS:
                await asyncio.sleep(SNAPSHOT_LOCK_RETRY_SLEEP_SECONDS)
        if not acquired:
            # Every attempt completed and reported "not held" and the loop ended
            # without a break, so the budget is exhausted and the connection is
            # provably lock-free when it is disposed below.
            exhausted = True
            raise SnapshotLockNotAvailableError(f"Cannot acquire snapshot lock for pipeline {pipeline_id} after {SNAPSHOT_LOCK_ATTEMPTS} attempts")
    finally:
        if not acquired:
            # Budget exhausted cleanly -> the connection is provably lock-free;
            # a DB error or a cancellation mid-attempt -> the lock state is
            # unknown, so invalidate (physical close) rather than risk keeping a
            # holder alive.
            await _dispose_snapshot_lock_connection(lock_conn, can_pool=exhausted)
    return lock_conn


async def _acquire_snapshot_lock(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    key1: int,
    key2: int,
) -> AsyncConnection:
    """Acquire the per-pipeline snapshot advisory lock on a dedicated connection.

    Two bounds, both surfaced as ``SnapshotLockNotAvailableError`` (FAR-1287):

    * the POLITICAL bound — ``SNAPSHOT_LOCK_ATTEMPTS`` x ``SNAPSHOT_LOCK_RETRY_SLEEP_SECONDS``
      — covers ordinary contention between near-simultaneous run-starts;
    * the PHYSICAL bound — ``asyncio.wait_for`` around connect + poll — covers a
      lock source that never answers, so acquisition can never stall for a
      pool checkout timeout (30s) and then surface as a raw
      ``sqlalchemy.exc.TimeoutError``/503.

    Engine derivation happens OUTSIDE the bounded block so its loud
    ``RuntimeError`` (session has no usable engine binding) is never re-labelled
    as lock contention; genuine connection failures are logged with their
    traceback and then re-labelled, because an unavailable lock source is
    exactly what this contract reports.
    """
    engine = _snapshot_lock_engine(session)
    try:
        return await asyncio.wait_for(
            _open_and_poll_snapshot_lock(engine, pipeline_id=pipeline_id, key1=key1, key2=key2),
            timeout=_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_SECONDS,
        )
    except SnapshotLockNotAvailableError:
        raise
    except TimeoutError:
        # asyncio.wait_for's own bound, or a connect-level TimeoutError from the
        # driver — either way the lock source did not answer in time.
        _log.warning(
            "snapshot_lock_acquire_timeout pipeline_id=%s budget_s=%s",
            pipeline_id,
            _SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_SECONDS,
        )
        raise SnapshotLockNotAvailableError(f"Cannot acquire snapshot lock for pipeline {pipeline_id}: lock source unavailable within {_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_SECONDS}s") from None
    except Exception as exc:
        _log.warning("snapshot_lock_acquire_failed pipeline_id=%s", pipeline_id, exc_info=True)
        raise SnapshotLockNotAvailableError(f"Cannot acquire snapshot lock for pipeline {pipeline_id}: lock source unavailable ({type(exc).__name__})") from exc


async def _release_snapshot_lock(lock_conn: AsyncConnection, *, key1: int, key2: int) -> None:
    """Release the snapshot advisory lock on the SAME connection that holds it.

    The unlock is best-effort — it runs on a dedicated, healthy connection (the
    caller's aborted transaction can no longer poison it), but a cancellation or
    a transport error can still interrupt it — so the guaranteed release is the
    disposal in the inner ``finally``: ``close()`` once the unlock is confirmed,
    ``invalidate()`` (physical session teardown) when it is not.
    """
    unlocked = False
    try:
        await lock_conn.execute(
            text("SELECT pg_advisory_unlock(:key1, :key2)"),
            {"key1": key1, "key2": key2},
        )
        unlocked = True
    except Exception:
        # CancelledError is a BaseException and propagates untouched; any other
        # failure (transport, abort) leaves `unlocked=False`, which makes the
        # dispose below invalidate the physical session instead of pooling it.
        _log.warning("snapshot_lock_unlock_failed", exc_info=True)
    finally:
        await _dispose_snapshot_lock_connection(lock_conn, can_pool=unlocked)


async def _acquire_snapshot_allocation_lock(session: AsyncSession, *, pipeline_id: uuid.UUID) -> None:
    """Serialise ``snapshot_version`` allocation for one pipeline (FAR-1625).

    Takes a transaction-scoped row lock on the ``pipelines`` row —
    ``SELECT ... FOR NO KEY UPDATE`` — held until the caller COMMITS or ROLLS
    BACK. The version read+insert must be serialised per pipeline: the graph-copy
    advisory lock is released before the caller commits, so without this a second
    creator reads the same ``max(snapshot_version)`` and collides on
    ``uq_pipeline_snapshot_version``.

    The lock RESOURCE is the load-bearing choice — it must be one the EDIT and
    ROLLBACK paths already take BEFORE they call in, or the lock order inverts
    into an ABBA cycle:

    * EDIT (``routes.pipelines._reapply_team_gate_inside_mutation_txn``) and
      ROLLBACK (``crud.pipeline_snapshot_versioning``) hold the ``pipelines``
      row ``FOR UPDATE`` FIRST, then call ``create_snapshot_from_live_graph``;
    * every RUN path reaches this helper first, before any snapshot/run insert
      takes a foreign-key ``FOR KEY SHARE`` on that same row.

    A ``FOR NO KEY UPDATE`` on the caller's session gives the consistent order:
    it is self-reentrant when the caller already holds ``FOR UPDATE`` (no wait,
    no cycle); it conflicts with itself, so concurrent creators still serialise;
    and it is COMPATIBLE with the ``FOR KEY SHARE`` the snapshot/run FK inserts
    take, so it neither blocks them nor forces a lock upgrade. An advisory
    allocation lock instead took a resource the edit/rollback paths did NOT
    already hold — RUN held advisory and wanted the row, EDIT held the row and
    wanted advisory.

    The wait is bounded by transaction-scoped ``SET LOCAL lock_timeout``
    (``db.crud.row_lock.set_mutation_row_lock_timeout``, default 5s). A 55P03
    expiry is re-raised as :class:`SnapshotLockNotAvailableError` — the same
    retryable 503 the graph-copy bounded wait maps to — so a contended
    allocation never parks a pooled connection unbounded and never surfaces as a
    generic 500.
    """
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    try:
        await session.execute(select(Pipeline).where(Pipeline.id == pipeline_id).with_for_update(key_share=True).execution_options(populate_existing=True))
    except SQLAlchemyError as exc:
        if not is_row_lock_timeout(exc):
            raise
        _log.warning("snapshot_allocation_lock_timeout pipeline_id=%s", pipeline_id)
        raise SnapshotLockNotAvailableError(f"Cannot acquire snapshot allocation lock for pipeline {pipeline_id}: a concurrent creator held it past the lock_timeout bound") from exc


# ---------------------------------------------------------------------------
# FAR-1287 Part 2 (Workstream A): operator inspection / clear path for a
# wedged snapshot advisory lock.
# ---------------------------------------------------------------------------
# ``pg_advisory_unlock`` only works on the connection that holds the lock, so a
# lock stranded by a dead or wedged backend CANNOT be unlocked from another
# session — the only primitive that clears it is terminating the holding
# backend. These two helpers derive the SAME keys :func:`_pipeline_lock_keys`
# derives for acquisition and read/act on ``pg_locks`` with those keys only.

# ``pg_locks.classid``/``objid`` are uint32: the signed int4 keys are recorded
# as a uint32 BIT-CAST (verified in Part 1 — ``pg_try_advisory_lock(-123456789)``
# lands at ``classid = 4171510507`` = ``-123456789 & 0xFFFFFFFF``, and binding
# the signed value fails with "value out of uint32 range"), so every predicate
# below binds the MASKED keys.
_SNAPSHOT_LOCK_HOLDER_SQL = text(
    "SELECT l.pid AS pid, a.application_name AS application_name, a.state AS state, "
    "a.backend_start AS backend_start, a.query_start AS query_start, l.granted AS granted "
    "FROM pg_locks AS l LEFT JOIN pg_stat_activity AS a ON a.pid = l.pid "
    "WHERE l.locktype = 'advisory' AND l.classid = :key1 AND l.objid = :key2 "
    "ORDER BY l.pid"
)

# Only GRANTED rows hold the lock — a waiter does not — and a backend is never
# asked to terminate itself (belt-and-braces: this session never acquires the
# snapshot lock, but a self-kill would take the request down mid-response).
_SNAPSHOT_LOCK_HOLDER_PIDS_SQL = text("SELECT DISTINCT l.pid AS pid FROM pg_locks AS l WHERE l.locktype = 'advisory' AND l.classid = :key1 AND l.objid = :key2 AND l.granted AND l.pid <> pg_backend_pid() ORDER BY l.pid")

_TERMINATE_BACKEND_SQL = text("SELECT pg_terminate_backend(:pid) AS terminated")


def _masked_snapshot_lock_keys(pipeline_id: uuid.UUID) -> tuple[int, int]:
    """The pipeline's advisory keys, masked to the uint32 ``pg_locks`` domain."""
    key1, key2 = _pipeline_lock_keys(pipeline_id)
    return (key1 & 0xFFFFFFFF, key2 & 0xFFFFFFFF)


async def inspect_snapshot_lock(session: AsyncSession, pipeline_id: uuid.UUID) -> dict[str, Any]:
    """Report whether *pipeline_id*'s snapshot advisory lock is held, and by whom.

    Reads ``pg_locks`` (restricted to this pipeline's derived keys) joined to
    ``pg_stat_activity`` for the operator-facing detail. ``pg_locks`` is visible
    to every role; the ``pg_stat_activity`` detail columns may come back NULL for
    a viewer without ``pg_read_all_stats`` — every holder field is therefore
    optional and the diagnostic still answers the load-bearing question
    (``held``).

    Read-only: it neither acquires nor releases anything, so it is safe to call
    on a healthy pipeline.
    """
    key1, key2 = _masked_snapshot_lock_keys(pipeline_id)
    result = await session.execute(_SNAPSHOT_LOCK_HOLDER_SQL, {"key1": key1, "key2": key2})
    holders: list[dict[str, Any]] = [dict(row) for row in result.mappings().all()]
    return {"held": bool(holders), "holders": holders}


async def terminate_snapshot_lock_holders(session: AsyncSession, pipeline_id: uuid.UUID) -> dict[str, Any]:
    """Terminate ONLY the backend(s) currently holding this pipeline's lock.

    ``{"released": N, "pids": [...]}``; idempotent — no holder means
    ``released: 0`` and success. The pids come from a ``pg_locks`` read of the
    SAME derived keys (granted rows only, never this session), so a backend that
    does not hold exactly those keys can never be touched.

    A role without the signal right is reported as
    :class:`SnapshotLockTerminateDeniedError` (SQLSTATE 42501) rather than a raw
    driver error, so the route can answer with the grant it needs. Callers must
    hold a write transaction — an aborted transaction is not recoverable here.
    """
    key1, key2 = _masked_snapshot_lock_keys(pipeline_id)
    pid_result = await session.execute(_SNAPSHOT_LOCK_HOLDER_PIDS_SQL, {"key1": key1, "key2": key2})
    pids = [int(pid) for pid in pid_result.scalars().all()]

    terminated: list[int] = []
    for pid in pids:
        try:
            result = await session.execute(_TERMINATE_BACKEND_SQL, {"pid": pid})
        except SQLAlchemyError as exc:
            # Specific before base: only the privilege refusal becomes the typed
            # error; every other failure (transport, aborted txn) re-raises
            # untouched for the route's normal error mapping.
            if sqlstate_of(exc) == _INSUFFICIENT_PRIVILEGE_SQLSTATE:
                raise SnapshotLockTerminateDeniedError(_INSUFFICIENT_PRIVILEGE_SQLSTATE) from exc
            raise
        if bool(result.scalar_one()):
            terminated.append(pid)
        else:
            # Lost the race: the holder released/died between the read and the
            # terminate. Not a failure — the lock is gone either way.
            _log.info("snapshot_lock_terminate_race pid=%s pipeline_id=%s", pid, pipeline_id)
    return {"released": len(terminated), "pids": terminated}


async def _load_pipeline_and_edges(session: AsyncSession, pipeline_id: uuid.UUID) -> tuple[Pipeline | None, list[dict[str, Any]], list[dict[str, Any]]]:
    pipeline_result = await session.execute(select(Pipeline).where(Pipeline.id == pipeline_id))
    pipeline = pipeline_result.scalar_one_or_none()
    if pipeline is None:
        return (None, [], [])
    edge_result = await session.execute(select(PipelineEdge).where(PipelineEdge.pipeline_id == pipeline_id).order_by(PipelineEdge.created_at, PipelineEdge.id))
    edges = list(edge_result.scalars())
    nodes = copy.deepcopy(list(pipeline.graph_nodes_json or []))
    edge_dicts = [
        {
            "id": str(edge.id),
            "source": str(edge.source_node_id),
            "target": str(edge.target_node_id),
            "type": edge.edge_type,
            "hitl_review_config": copy.deepcopy(edge.hitl_review_config),
            "condition_expression": edge.condition_expression,
            # FAR-2927: the frozen run graph must carry a transition edge's
            # failure policy, or every run (and every rollback replay) silently
            # loses the retry block and compensation target on the way in.
            # getattr matches the sibling serialisers in db/crud/pipeline.py and
            # tolerates older row/double shapes that predate these columns.
            "retry": copy.deepcopy(getattr(edge, "retry", None)),
            "on_failure_target": getattr(edge, "on_failure_target", None),
            "max_iterations": getattr(edge, "max_iterations", None),
            "default_target": getattr(edge, "default_target", None),
        }
        for edge in edges
    ]
    return (pipeline, nodes, edge_dicts)


def _apply_agent_version_fields(node: dict[str, Any], version: AgentVersion) -> uuid.UUID | None:
    """Overlay a frozen pinned agent version's fields onto a snapshot node.

    A versioned node never reads the live Agent row, live snippets or a
    regenerated harness bundle: every overlaid field comes from the immutable
    ``agent_versions`` row.  For a harness version the model class is copied so
    the existing mint-time registry resolution bakes ``_resolved_model``.
    """
    if version.token_budget is not None:
        node["token_budget"] = version.token_budget
    if version.prompt_template is not None:
        node["prompt_template"] = version.prompt_template
    if version.model_backend_id is not None:
        node["model_backend_id"] = str(version.model_backend_id)
    if version.agent_commands is not None:
        node["agent_commands"] = version.agent_commands
    if version.parameter_schema_id is not None:
        node["parameter_schema_id"] = str(version.parameter_schema_id)
    if getattr(version, "schema_profile", None) is not None:
        node.setdefault("schema_profile", version.schema_profile)
    if version.input_schema_id is not None and version.input_schema_version is not None:
        node["input_schema_pin"] = {
            "schema_id": str(version.input_schema_id),
            "schema_version": version.input_schema_version,
        }
    if version.output_schema_id is not None and version.output_schema_version is not None:
        node["output_schema_pin"] = {
            "schema_id": str(version.output_schema_id),
            "schema_version": version.output_schema_version,
        }
    if node.get("agent_id") is None:
        node["agent_id"] = str(version.agent_id)
    if version.kind == "harness":
        effective_model_class = effective_model_class_for_version(version)
        if effective_model_class is not None:
            node["model_class"] = effective_model_class
    node[RESOLVED_AGENT_VERSION_FIELD] = str(version.id)
    return version.parameter_schema_id if version.parameter_schema_id is not None else None


def _apply_agent_fields(
    node: dict[str, Any],
    agent: Agent | None = None,
    *,
    version: AgentVersion | None = None,
) -> uuid.UUID | None:
    """Overlay the bound Agent's settings onto a snapshot node (FAR-2008 contract).

    Field ownership, which every graph writer's save/restore sync must respect:

    * AGENT-AUTHORITATIVE — overwritten here from the row whenever the row value
      is non-NULL: ``token_budget``, ``prompt_template``, ``model_backend_id``,
      ``agent_commands``, ``parameter_schema_id``.
    * NODE-AUTHORITATIVE — ``schema_profile``: an explicit node value wins; the
      Agent row only supplies a default (``setdefault``).

    A node carrying ``agent_version_id`` is materialised through *version* from
    the immutable ``agent_versions`` row (never the live Agent row or snippets);
    the legacy unversioned path passes *agent* and behaves unchanged.

    Of the five Agent-authoritative fields only ``agent_commands`` is exposed
    as a node-level editable field on the typed graph model, so it is the only
    one a graph save/restore syncs back into the Agent row
    (``farna.core.agent_command_sync``). The other four stay owned by the
    Agent: one Agent row can be bound by many pipelines, and copying a
    historical snapshot's stale value onto it would silently revert an Agent
    edit made after that snapshot was taken.
    """
    if version is not None:
        return _apply_agent_version_fields(node, version)
    if agent is None:
        raise ValueError("_apply_agent_fields requires an agent row or a pinned version")
    if agent.token_budget is not None:
        node["token_budget"] = agent.token_budget
    if agent.prompt_template is not None:
        node["prompt_template"] = agent.prompt_template
    if agent.model_backend_id is not None:
        node["model_backend_id"] = str(agent.model_backend_id)
    if agent.agent_commands is not None:
        node["agent_commands"] = agent.agent_commands
    if agent.parameter_schema_id is not None:
        node["parameter_schema_id"] = str(agent.parameter_schema_id)
    # FAR-900: embed the agent-level schema_profile default so
    # _resolve_schema_profile in node_runner can read it without a DB query.
    if getattr(agent, "schema_profile", None) is not None:
        node.setdefault("schema_profile", agent.schema_profile)
    return agent.parameter_schema_id if agent.parameter_schema_id is not None else None


def _agent_version_mint_error(node_id: str, error_code: str, detail: str) -> AgentVersionBindingError:
    return AgentVersionBindingError(f"{error_code}: node '{node_id}' {detail}", error_code=error_code)


def _validate_agent_version_for_node(node: dict[str, Any], version: AgentVersion) -> None:  # NOSONAR S3776 - one node agent-version validation contract over pin and kind arms
    node_id = str(node.get("id") or "")
    node_type = str(node.get("node_type") or "")
    version_id = str(version.id)
    if node_type not in ("sandbox_agent", "agent"):
        raise _agent_version_mint_error(node_id, NODE_AGENT_VERSION_INVALID, "agent_version_id is only allowed on sandbox_agent and agent nodes")
    try:
        uuid.UUID(node_id)
    except (TypeError, ValueError):
        raise _agent_version_mint_error(node_id, NODE_AGENT_VERSION_INVALID, "node id must be a UUID when agent_version_id is pinned") from None
    if str(version.status) != "published":
        raise _agent_version_mint_error(node_id, AGENT_VERSION_NOT_PUBLISHED, f"pinned agent version '{version_id}' is {version.status!r}, not published")
    if AGENT_VERSION_KIND_NODE_TYPES.get(str(version.kind)) != node_type:
        raise _agent_version_mint_error(node_id, AGENT_VERSION_KIND_MISMATCH, f"pinned agent version '{version_id}' has kind {version.kind!r}, incompatible with node type {node_type!r}")
    raw_agent_id = node.get("agent_id")
    if raw_agent_id is not None and str(raw_agent_id) != str(version.agent_id):
        raise _agent_version_mint_error(node_id, AGENT_VERSION_AGENT_MISMATCH, f"agent_id '{raw_agent_id}' does not match pinned version agent '{version.agent_id}'")
    if version.kind == "harness":
        effective_model_class = effective_model_class_for_version(version)
        declared_model_class = node.get("model_class")
        if declared_model_class is not None and str(declared_model_class) != str(effective_model_class):
            raise _agent_version_mint_error(node_id, AGENT_VERSION_MODEL_CLASS_MISMATCH, f"model_class '{declared_model_class}' conflicts with pinned version model class '{effective_model_class}'")
        try:
            validate_agent_version_shape_definition(
                kind="harness",
                harness=version.harness,
                model_class=version.model_class,
                required_environment_capabilities=version.required_environment_capabilities,
                resolved_json=version.resolved_json if isinstance(getattr(version, "resolved_json", None), dict) else None,
                subject=f"harness version '{version_id}'",
            )
        except AgentVersionDefinitionError as exc:
            raise _agent_version_mint_error(node_id, exc.code, exc.detail) from None


async def _load_pinned_agent_versions(
    session: AsyncSession,
    version_ids: set[uuid.UUID],
    organisation_id: uuid.UUID | None,
) -> dict[uuid.UUID, AgentVersion]:
    return await load_agent_versions(session, organisation_id, version_ids)


async def _materialize_agent_fields(  # NOSONAR S3776 - one materialisation pass over pinned agent fields and overrides
    session: AsyncSession,
    nodes: list[dict[str, Any]],
    *,
    organisation_id: uuid.UUID | None = None,
) -> tuple[list[Agent], dict[uuid.UUID, Agent], set[uuid.UUID], list[AgentVersion], dict[str, AgentVersion]]:
    version_ids: set[uuid.UUID] = set()
    for node in nodes:
        raw_version_id = node.get("agent_version_id")
        if raw_version_id is None:
            continue
        try:
            version_ids.add(uuid.UUID(str(raw_version_id)))
        except (TypeError, ValueError):
            raise _agent_version_mint_error(str(node.get("id") or ""), NODE_AGENT_VERSION_INVALID, f"has an invalid agent_version_id value {raw_version_id!r}") from None
    versions_by_id = await _load_pinned_agent_versions(session, version_ids, organisation_id)
    pinned_agent_ids = {version.agent_id for version in versions_by_id.values() if getattr(version, "agent_id", None) is not None}
    pinned_agents_by_id: dict[uuid.UUID, Agent] = {}
    if pinned_agent_ids:
        pinned_stmt = include_soft_deleted(select(Agent).where(Agent.id.in_(pinned_agent_ids)))
        if organisation_id is not None:
            pinned_stmt = pinned_stmt.where(Agent.organisation_id == organisation_id)
        pinned_agents_by_id = {row.id: row for row in (await session.execute(pinned_stmt)).scalars().all()}

    agent_ids = _ids(node.get("agent_id") for node in nodes if node.get("agent_version_id") is None)
    agents: list[Agent] = []
    agents_by_id: dict[uuid.UUID, Agent] = {}
    if agent_ids:
        agents = list((await session.execute(include_soft_deleted(select(Agent).where(Agent.id.in_(agent_ids))))).scalars())
        agents_by_id = {a.id: a for a in agents}

    parameter_schema_ids: set[uuid.UUID] = set()
    agent_version_by_node: dict[str, AgentVersion] = {}
    pinned_versions: list[AgentVersion] = []
    seen_versions: set[uuid.UUID] = set()
    for node in nodes:
        raw_version_id = node.get("agent_version_id")
        node_id = str(node.get("id") or "")
        if raw_version_id is not None:
            version = versions_by_id.get(uuid.UUID(str(raw_version_id)))
            if version is None:
                raise _agent_version_mint_error(node_id, AGENT_VERSION_NOT_FOUND, f"agent_version_id '{raw_version_id}' does not resolve to an agent version in this organisation")
            pinned_agent = pinned_agents_by_id.get(version.agent_id)
            if pinned_agent is not None and getattr(pinned_agent, "is_executable", True) is False:
                raise _agent_version_mint_error(node_id, AGENT_NOT_EXECUTABLE, f"references non-executable agent blueprint '{version.agent_id}'")
            _validate_agent_version_for_node(node, version)
            schema_id = _apply_agent_version_fields(node, version)
            if schema_id is not None:
                parameter_schema_ids.add(schema_id)
            agent_version_by_node[node_id] = version
            if version.id not in seen_versions:
                seen_versions.add(version.id)
                pinned_versions.append(version)
            continue
        agent_id = node.get("agent_id")
        if agent_id is None:
            continue
        agent = agents_by_id.get(uuid.UUID(str(agent_id)))
        if agent is None:
            continue
        if getattr(agent, "is_executable", True) is False:
            raise _agent_version_mint_error(node_id, AGENT_NOT_EXECUTABLE, f"references non-executable agent blueprint '{agent.id}'")
        if getattr(agent, "deleted_at", None) is not None:
            continue
        schema_id = _apply_agent_fields(node, agent)
        if schema_id is not None:
            parameter_schema_ids.add(schema_id)
    active_agents = [agent for agent in agents if getattr(agent, "deleted_at", None) is None]
    active_agents_by_id = {agent.id: agent for agent in active_agents}
    return (active_agents, active_agents_by_id, parameter_schema_ids, pinned_versions, agent_version_by_node)


async def _load_parameter_schemas(session: AsyncSession, parameter_schema_ids: set[uuid.UUID]) -> dict[uuid.UUID, ParameterSchema]:
    schema_rows = (await session.execute(select(ParameterSchema).where(ParameterSchema.id.in_(parameter_schema_ids)))).scalars().all()
    return {s.id: s for s in schema_rows}


def _collect_parameter_set_ids(nodes: list[dict[str, Any]]) -> set[uuid.UUID]:
    set_ids: set[uuid.UUID] = set()
    for node in nodes:
        raw_set_id = node.get("parameter_set_id")
        if raw_set_id is not None:
            set_ids.add(uuid.UUID(str(raw_set_id)))
    return set_ids


async def _load_parameter_sets(session: AsyncSession, set_ids: set[uuid.UUID]) -> dict[uuid.UUID, ParameterSet]:
    sets_by_id: dict[uuid.UUID, ParameterSet] = {}
    if set_ids:
        set_rows = (await session.execute(select(ParameterSet).where(ParameterSet.id.in_(set_ids)))).scalars().all()
        sets_by_id = {s.id: s for s in set_rows}
    return sets_by_id


def _resolve_node_parameters(schema: ParameterSchema, sets_by_id: dict[uuid.UUID, ParameterSet], node: dict[str, Any]) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for param in schema.parameters or []:
        if isinstance(param, dict) and "name" in param:
            resolved[param["name"]] = param.get("default")

    raw_set_id = node.get("parameter_set_id")
    if raw_set_id is not None:
        ps = sets_by_id.get(uuid.UUID(str(raw_set_id)))
        if ps is not None and isinstance(ps.values, dict):
            resolved.update(ps.values)

    overrides = node.get("parameter_overrides")
    if isinstance(overrides, dict):
        resolved.update(overrides)
    return resolved


def _build_parameter_binding(node: dict[str, Any], schema_id: uuid.UUID, resolved: dict[str, Any], raw_set_id: Any) -> dict[str, Any]:
    return {
        "agent_id": str(node.get("agent_id")) if node.get("agent_id") else None,
        "parameter_schema_id": str(schema_id),
        "parameter_set_id": str(raw_set_id) if raw_set_id is not None else None,
        "resolved_values": resolved,
    }


async def _resolve_parameter_bindings(
    session: AsyncSession,
    nodes: list[dict[str, Any]],
    parameter_schema_ids: set[uuid.UUID],
) -> dict[str, Any]:
    parameter_bindings: dict[str, Any] = {}
    if parameter_schema_ids:
        schemas_by_id = await _load_parameter_schemas(session, parameter_schema_ids)
        set_ids = _collect_parameter_set_ids(nodes)
        sets_by_id = await _load_parameter_sets(session, set_ids)

        for node in nodes:
            raw_schema_id = node.get("parameter_schema_id")
            if raw_schema_id is None:
                continue
            schema_id = uuid.UUID(str(raw_schema_id))
            schema = schemas_by_id.get(schema_id)
            if schema is None:
                continue
            resolved = _resolve_node_parameters(schema, sets_by_id, node)
            node["_resolved_parameters"] = resolved
            # Bake the DECLARED parameter definitions next to the resolved
            # values so the dispatch gate can validate the merge RESULT against
            # what the schema actually declared. The key is the literal spelling
            # of ``farna.core.parameter_validation.PARAMETER_DECLARATIONS_KEY``
            # (this DB module may not import core, so the constant is not
            # imported here; the two spellings are pinned together by test).
            node["_parameter_declarations"] = list(schema.parameters or [])
            raw_set_id = node.get("parameter_set_id")
            parameter_bindings[str(node["id"])] = _build_parameter_binding(node, schema_id, resolved, raw_set_id)
    return parameter_bindings


async def _load_reference_models(
    session: AsyncSession,
    nodes: list[dict[str, Any]],
    agents: list[Agent],
    agent_versions: list[AgentVersion] | None = None,
) -> tuple[dict[uuid.UUID, ConnectorInstance], dict[uuid.UUID, Schema], dict[uuid.UUID, ModelBackend]]:
    connector_ids = _ids(binding.get("instance_id") for node in nodes if (binding := node.get("connector_binding")) is not None)
    connectors: list[ConnectorInstance] = []
    if connector_ids:
        connectors = list((await session.execute(select(ConnectorInstance).where(ConnectorInstance.id.in_(connector_ids)))).scalars())
    connectors_by_id = {connector.id: connector for connector in connectors}

    versions = list(agent_versions or [])
    schema_ids = {schema_id for agent in agents for schema_id in (agent.input_schema_id, agent.output_schema_id)}
    schema_ids.update(schema_id for version in versions for schema_id in (version.input_schema_id, version.output_schema_id) if schema_id is not None)
    schemas: list[Schema] = []
    if schema_ids:
        schemas = list((await session.execute(select(Schema).where(Schema.id.in_(schema_ids)))).scalars())
    schema_models_by_id: dict[uuid.UUID, Schema] = {schema.id: schema for schema in schemas}

    backend_ids = {agent.model_backend_id for agent in agents if agent.model_backend_id is not None}
    backend_ids.update(version.model_backend_id for version in versions if version.model_backend_id is not None)
    backends: list[ModelBackend] = []
    if backend_ids:
        backends = list((await session.execute(select(ModelBackend).where(ModelBackend.id.in_(backend_ids)))).scalars())
    backends_by_id = {backend.id: backend for backend in backends}
    return (connectors_by_id, schema_models_by_id, backends_by_id)


def _build_connector_bindings(
    nodes: list[dict[str, Any]],
    connectors_by_id: dict[uuid.UUID, ConnectorInstance],
    *,
    organisation_id: uuid.UUID | None = None,
    pipeline_id: uuid.UUID | None = None,
    agent_version_by_node: dict[str, AgentVersion] | None = None,
) -> list[dict[str, Any]]:
    connector_bindings: list[dict[str, Any]] = []
    versions = agent_version_by_node or {}
    identities = (
        agent_identities_for_nodes(
            organisation_id=organisation_id,
            pipeline_id=pipeline_id,
            nodes=nodes,
            agent_versions_by_node=versions,
        )
        if organisation_id is not None and pipeline_id is not None
        else {}
    )
    for node in nodes:
        binding = node.get("connector_binding")
        if binding is None:
            continue
        connector_id = uuid.UUID(str(binding["instance_id"]))
        connector = connectors_by_id.get(connector_id)
        connector_type = connector.connector_type_id if connector is not None else binding.get("type")
        entry: dict[str, Any] = {
            "node_id": str(node["id"]),
            "connector_instance_id": str(connector_id),
            "connector_type": connector_type,
            "instance_name": connector.name if connector is not None else None,
            "credential_class": connector_credential_class(
                connector_type,
                connector.config_json if connector is not None else None,
            ),
        }
        if node.get("id") is not None and str(node["id"]) in identities:
            entry["agent_identity"] = identities[str(node["id"])].to_dict()
        connector_bindings.append(entry)
    return connector_bindings


def _build_schema_pins(
    agents: list[Agent],
    schema_models_by_id: dict[uuid.UUID, Schema],
    agent_versions: list[AgentVersion] | None = None,
) -> list[dict[str, Any]]:
    schema_pins: list[dict[str, Any]] = []
    seen_schema_pins: set[tuple[uuid.UUID, str]] = set()

    def _append(schema_pin_id: uuid.UUID | None, schema_pin_version: str | None) -> None:
        if schema_pin_id is None or schema_pin_version is None:
            return
        key = (schema_pin_id, schema_pin_version)
        if key in seen_schema_pins:
            return
        seen_schema_pins.add(key)
        schema_model = schema_models_by_id.get(schema_pin_id)
        schema_pins.append(
            {
                "schema_id": str(schema_pin_id),
                "version": schema_pin_version,
                "abstract_name": schema_model.abstract_name if schema_model is not None else None,
            }
        )

    for agent in agents:
        _append(agent.input_schema_id, agent.input_schema_version)
        _append(agent.output_schema_id, agent.output_schema_version)
    for version in agent_versions or []:
        _append(version.input_schema_id, version.input_schema_version)
        _append(version.output_schema_id, version.output_schema_version)
    return schema_pins


def _build_prompt_and_backend_pins(
    agents: list[Agent],
    backends_by_id: dict[uuid.UUID, ModelBackend],
    agent_versions: list[AgentVersion] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    prompt_pins: list[dict[str, Any]] = [
        {
            "agent_id": str(agent.id),
            "prompt_version_hash": hashlib.sha256(agent.prompt_template.encode()).hexdigest(),
            "prompt_version_at": agent.updated_at.isoformat(),
        }
        for agent in agents
    ]
    model_backend_pins: list[dict[str, Any]] = [
        {
            "agent_id": str(agent.id),
            "model_backend_id": str(agent.model_backend_id),
            "model_id": backend.model_id,
        }
        for agent in agents
        if agent.model_backend_id is not None and (backend := backends_by_id.get(agent.model_backend_id)) is not None
    ]
    for version in agent_versions or []:
        prompt_pins.append(
            {
                "agent_id": str(version.agent_id),
                "agent_version_id": str(version.id),
                "prompt_version_hash": version.bundle_digest,
                "prompt_version_at": version.published_at.isoformat() if version.published_at is not None else None,
            }
        )
        if version.model_backend_id is not None and (backend := backends_by_id.get(version.model_backend_id)) is not None:
            model_backend_pins.append(
                {
                    "agent_id": str(version.agent_id),
                    "agent_version_id": str(version.id),
                    "model_backend_id": str(version.model_backend_id),
                    "model_id": backend.model_id,
                }
            )
    return (prompt_pins, model_backend_pins)


async def _load_guardrail_pins(session: AsyncSession, pipeline: Pipeline) -> list[dict[str, Any]] | None:
    from farna.core.guardrails import serialize_guardrail_pin
    from farna.db.crud.guardrail_config import load_pipeline_guardrail_rows

    guardrail_rows = await load_pipeline_guardrail_rows(
        session,
        pipeline_id=pipeline.id,
        organisation_id=pipeline.organisation_id,
    )
    return [serialize_guardrail_pin(row) for row in guardrail_rows] or None


def _fingerprint_guardrail_pins(pins: list[dict[str, Any]] | None) -> str | None:
    """Canonical SHA-256 over the serialized guardrail pin set (FAR-309 PR B).

    Localized wrapper so the snapshot CRUD layer never reaches into the
    engine's internals — the fingerprint is computed by the shared guardrails
    module helper and only the digest is stored on the snapshot.
    """
    from farna.core.guardrails import fingerprint_guardrail_pins

    return fingerprint_guardrail_pins(pins)


# ---------------------------------------------------------------------------
# Policy-gate snapshot pins (FAR-967 chunk 10, s3.1 - s3.3)
# ---------------------------------------------------------------------------


async def _load_policy_gate_rows_for_pipeline(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    organisation_id: uuid.UUID,
) -> list[PolicyGate]:
    """Load live, enabled PolicyGate rows bound to a pipeline's checks.

    Joins through ``checks`` (PolicyGate.check_id → Check.id) to scope to the
    pipeline.  Excludes soft-deleted gates AND disabled gates (§3.1 /
    criterion 14: disabled gates are NOT pinned at creation).
    """
    from farna.db.models.check import Check

    stmt = (
        select(PolicyGate)
        .join(Check, (PolicyGate.check_id == Check.id) & (PolicyGate.organisation_id == Check.organisation_id))
        .where(
            Check.pipeline_id == pipeline_id,
            PolicyGate.organisation_id == organisation_id,
            PolicyGate.deleted_at.is_(None),
            PolicyGate.enabled.is_(True),
        )
    )
    return list((await session.execute(stmt)).scalars().all())


def _build_policy_gate_pins(rows: list[PolicyGate]) -> list[dict[str, Any]]:
    """Serialize PolicyGate rows into snapshot pin entries (§3.2).

    Each entry carries ``policy_gate_id``, ``check_id``, ``action``,
    ``node_id``, and ``evaluation_mode`` — enough identity to reconstruct the
    gate's evaluation context, detect accidental corruption of the action
    field, and freeze the run's evaluation mode for the gate's whole
    start-time universe (FAR-1749).

    A newly created snapshot ALWAYS stores a list: zero live/enabled gates
    produces ``[]`` (+ its digest), never ``NULL``.  ``NULL`` is reserved
    for genuinely pre-mechanism snapshots (rows that predate the pin
    columns) — an empty pin set is a deliberate "no gates pinned" state
    (§3.3 empty ≠ absent), so a gate disabled at snapshot time and
    re-enabled mid-run stays outside the evaluation universe (§5.4
    interleavings 1 and 3) instead of falling back to live gates.
    """
    return [
        {
            "policy_gate_id": str(row.id),
            "check_id": str(row.check_id),
            "action": row.action,
            "node_id": str(row.node_id),
            # FAR-1749: carry the gate's evaluation mode so a run-time gate
            # (not just an already-fired one) keeps the mode the run started
            # with. The column is NOT NULL with a CHECK on the closed
            # vocabulary, but normalise defensively — a legacy/pre-0316
            # stand-in without the attribute reads as today's default.
            # Mirrors ``_governed_evaluation_mode`` in the executor WITHOUT
            # importing core into the db layer (layering: db must not depend
            # on pipeline_engine).
            "evaluation_mode": "human" if getattr(row, "evaluation_mode", None) == "human" else "automatic",
        }
        for row in rows
    ]


def _fingerprint_policy_gate_pins(pins: list[dict[str, Any]] | None) -> str | None:
    """Canonical SHA-256 over the serialized policy-gate pin set (FAR-967 §3.3).

    Localized wrapper so the snapshot CRUD layer never reaches into the
    engine's internals — the fingerprint is computed by the shared
    ``fingerprint_policy_gate_pins`` helper and only the digest is stored
    on the snapshot.

    **Different empty-set semantics from the guardrail predecessor:**
    an empty list ``[]`` produces a deterministic digest (empty ≠ absent).
    """
    from farna.core.check_engine.policy_gate import fingerprint_policy_gate_pins

    return fingerprint_policy_gate_pins(pins)


def _add_snapshot_schema_pins(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    nodes: list[dict[str, Any]],
) -> None:
    for node in nodes:
        raw_input_pin = node.get("input_schema_pin")
        raw_output_pin = node.get("output_schema_pin")
        if raw_input_pin is not None:
            session.add(
                SnapshotSchemaPin(
                    organisation_id=organisation_id,
                    snapshot_id=snapshot_id,
                    node_id=uuid.UUID(str(node["id"])),
                    direction="input",
                    schema_id=uuid.UUID(str(raw_input_pin["schema_id"])),
                    schema_version=str(raw_input_pin.get("schema_version", "")),
                )
            )
        if raw_output_pin is not None:
            session.add(
                SnapshotSchemaPin(
                    organisation_id=organisation_id,
                    snapshot_id=snapshot_id,
                    node_id=uuid.UUID(str(node["id"])),
                    direction="output",
                    schema_id=uuid.UUID(str(raw_output_pin["schema_id"])),
                    schema_version=str(raw_output_pin.get("schema_version", "")),
                )
            )


def _is_snapshot_version_conflict(exc: IntegrityError) -> bool:
    """True when *exc* is the ``uq_pipeline_snapshot_version`` unique violation.

    The retry must only ever retry the allocation collision it exists for: an
    unrelated integrity failure (FK, CHECK) would fail identically on every
    attempt and must propagate unchanged. Identified from the driver message
    (both asyncpg and psycopg name the violated constraint), with SQLSTATE
    ``23505`` + the column name as a dialect-tolerant fallback.
    """
    message = str(exc)
    if _SNAPSHOT_VERSION_CONSTRAINT in message:
        return True
    sqlstate = sqlstate_of(exc)
    return sqlstate == "23505" and "snapshot_version" in message


@dataclass(frozen=True)
class _SnapshotSource:
    """The live-graph data copied once, before the version-allocation retry."""

    pipeline: Pipeline
    nodes: list[dict[str, Any]]
    edge_dicts: list[dict[str, Any]]
    composite_bindings: list[dict[str, Any]]
    agents: list[Agent]
    parameter_bindings: dict[str, Any]
    connectors_by_id: dict[uuid.UUID, ConnectorInstance]
    schema_models_by_id: dict[uuid.UUID, Schema]
    backends_by_id: dict[uuid.UUID, ModelBackend]
    environment_profile_pins: dict[str, Any] | None = None
    agent_versions: list[AgentVersion] = field(default_factory=list)
    agent_version_by_node: dict[str, AgentVersion] = field(default_factory=dict)


@dataclass
class _SnapshotAttempt:
    """Per-attempt state: did the version read complete before an error?"""

    version_read_completed: bool = False


def _coerce_profile_id_text(value: Any) -> str | None:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(uuid.UUID(value))
        except (TypeError, ValueError):
            return None
    return None


async def _load_profiles_for_pins(
    session: AsyncSession,
    org_id: uuid.UUID,
    profile_ids: set[str],
) -> dict[str, EnvironmentProfile]:
    if not profile_ids:
        return {}
    parsed: dict[uuid.UUID, str] = {}
    for raw in profile_ids:
        canonical = canonical_profile_id_text(raw)
        if canonical is None:
            continue
        try:
            parsed[uuid.UUID(canonical)] = canonical
        except (TypeError, ValueError):
            continue
    if not parsed:
        return {}
    # Team-blind, org-scoped read: the caller's team RLS context must not hide
    # a team-private profile owned by the pipeline's owner team (the explicit
    # team-visibility check in the caller then judges the match).
    async with team_blind_org_scope(session, org_id):
        rows = (
            (
                await session.execute(
                    select(EnvironmentProfile).where(
                        EnvironmentProfile.id.in_(list(parsed)),
                        EnvironmentProfile.organisation_id == org_id,
                        EnvironmentProfile.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    return {str(row.id): row for row in rows}


async def _build_environment_profile_pins(  # NOSONAR S3776 - one documented snapshot pin builder contract
    session: AsyncSession,
    pipeline: Pipeline,
    nodes: list[dict[str, Any]],
    *,
    agent_version_by_node: dict[str, AgentVersion] | None = None,
) -> dict[str, Any] | None:
    pipeline_default = getattr(pipeline, "environment_profile_id", None)
    pipeline_default_text = _coerce_profile_id_text(pipeline_default)
    leaves = [n for n in nodes if n.get("node_type") == "sandbox_agent"]
    if not leaves and pipeline_default_text is None:
        return None
    version_by_node = agent_version_by_node or {}
    flag_on = False
    if leaves:
        flag_on = await resolve_node_environment_profile_binding_for_mint(org_id=getattr(pipeline, "organisation_id", None), session=session)
    owner_team_id = getattr(pipeline, "owner_team_id", None)
    leaf_meta: list[tuple[dict[str, Any], str, str | None, str | None]] = []
    alias_declared = False
    for node in leaves:
        node_id = str(node.get("id"))
        effective_raw = node.get(RESOLVED_ENVIRONMENT_PROFILE_FIELD)
        effective = canonical_profile_id_text(effective_raw)
        scope_source = node.get(ENVIRONMENT_PROFILE_SCOPE_SOURCE_FIELD)
        node.pop(ENVIRONMENT_PROFILE_SCOPE_SOURCE_FIELD, None)
        if not flag_on:
            node.pop(RESOLVED_ENVIRONMENT_PROFILE_FIELD, None)
        if node.get("environment_profile_id") is not None or (isinstance(scope_source, str) and scope_source.startswith("composite:")):
            alias_declared = True
        leaf_meta.append((node, node_id, effective, str(scope_source) if scope_source is not None else None))

    if not flag_on and alias_declared:
        raise EnvironmentProfileBindingError(
            "node and composite environment_profile_id bindings require the node_environment_profile_binding feature flag to be enabled",
            error_code=NODE_ENV_PROFILE_INVALID,
        )

    profile_ids: set[str] = set()
    if pipeline_default_text is not None:
        profile_ids.add(pipeline_default_text)
    if flag_on:
        profile_ids.update(effective for _, _, effective, _ in leaf_meta if effective is not None)
    profiles_by_id = await _load_profiles_for_pins(session, pipeline.organisation_id, profile_ids)

    if pipeline_default_text is not None:
        default_profile = profiles_by_id.get(pipeline_default_text)
        if default_profile is None:
            raise profile_missing_error(node_id="pipeline_default", effective_profile_id=pipeline_default_text, scope_source="pipeline_default")
        if is_environment_profile_team_mismatch(default_profile, owner_team_id):
            raise profile_team_mismatch_error(node_id="pipeline_default", effective_profile_id=pipeline_default_text, scope_source="pipeline_default")

    # FAR-3512: mint validates capability compatibility and the profile's
    # wall-clock ceiling for every effective leaf (node, composite-inherited or
    # pipeline-default), before any snapshot/run row is persisted. Composite
    # bindings can only be expanded here, so save-time validation cannot see
    # the leaves.
    legacy_agent_ids = _ids(node.get("agent_id") for node, *_ in leaf_meta if node.get("agent_id") is not None and str(node.get("id")) not in version_by_node)
    agents_by_id: dict[uuid.UUID, Agent] = {}
    if legacy_agent_ids:
        agent_rows = (await session.execute(select(Agent).where(Agent.id.in_(legacy_agent_ids), Agent.organisation_id == pipeline.organisation_id))).scalars().all()
        agents_by_id = {row.id: row for row in agent_rows if getattr(row, "id", None) is not None}
    transport_cap = int(get_settings().saq_run_timeout)

    def _validate_versioned_profile(node_id: str, version: AgentVersion, profile: Any) -> None:
        if version.kind == "harness":
            try:
                validate_agent_version_shape_definition(
                    kind="harness",
                    harness=version.harness,
                    model_class=version.model_class,
                    required_environment_capabilities=version.required_environment_capabilities,
                    resolved_json=version.resolved_json if isinstance(getattr(version, "resolved_json", None), dict) else None,
                    subject=f"pinned harness version '{version.id}'",
                )
            except AgentVersionDefinitionError as exc:
                raise _agent_version_mint_error(node_id, exc.code, exc.detail) from None
        required = required_capabilities_for_version(version)
        missing = missing_profile_capabilities(required, profile)
        if missing:
            raise _agent_version_mint_error(
                node_id,
                capability_mismatch_error_code(missing),
                f"pinned agent version '{version.id}' requires capabilities {missing} not declared by EnvironmentProfile '{getattr(profile, 'name', profile)}' ({getattr(profile, 'id', 'unknown')})",
            )

    def _validate_leaf_profile(node: dict[str, Any], node_id: str, scope_source: str | None, profile: Any) -> None:
        version = version_by_node.get(node_id)
        if version is not None:
            _validate_versioned_profile(node_id, version, profile)
            validate_effective_environment_profile_capabilities(
                node_id=node_id,
                scope_source=scope_source,
                node=node,
                profile=profile,
                agent=None,
                transport_cap=transport_cap,
            )
            return
        agent = None
        raw_agent_id = node.get("agent_id")
        if raw_agent_id is not None:
            try:
                agent = agents_by_id.get(uuid.UUID(str(raw_agent_id)))
            except (TypeError, ValueError):
                agent = None
        validate_effective_environment_profile_capabilities(
            node_id=node_id,
            scope_source=scope_source,
            node=node,
            profile=profile,
            agent=agent,
            transport_cap=transport_cap,
        )

    if not flag_on:
        for node, node_id, effective, scope_source in leaf_meta:
            version = version_by_node.get(node_id)
            if version is not None and node.get("node_type") == "sandbox_agent" and effective is None:
                raise _agent_version_mint_error(node_id, AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING, f"pinned harness agent version '{version.id}' requires an effective environment profile")
            if effective is None:
                continue
            profile = profiles_by_id.get(effective)
            if profile is not None:
                _validate_leaf_profile(node, node_id, scope_source, profile)
        return None

    entries: dict[str, Any] = {}
    for _node, node_id, effective, scope_source in leaf_meta:
        digest: str | None = None
        version = version_by_node.get(node_id)
        if effective is None and version is not None:
            raise _agent_version_mint_error(node_id, AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING, f"pinned harness agent version '{version.id}' requires an effective environment profile")
        if effective is not None:
            profile = profiles_by_id.get(effective)
            if profile is None:
                raise profile_missing_error(node_id=node_id, effective_profile_id=effective, scope_source=scope_source)
            if is_environment_profile_team_mismatch(profile, owner_team_id):
                raise profile_team_mismatch_error(node_id=node_id, effective_profile_id=effective, scope_source=scope_source)
            _validate_leaf_profile(_node, node_id, scope_source, profile)
            digest = canonical_profile_runtime_digest(profile)
        entries[node_id] = build_pin_entry(
            effective_profile_id=effective,
            scope_source=scope_source if effective is not None else None,
            profile_runtime_digest=digest,
        )
    return {
        "schemaVersion": ENVIRONMENT_PROFILE_PINS_SCHEMA_VERSION,
        "leaves": entries,
    }


async def _copy_live_graph_for_snapshot(
    session: AsyncSession,
    pipeline_id: uuid.UUID,
) -> _SnapshotSource | None:
    """Load, expand and materialise the live graph (the one-shot copy)."""
    pipeline, nodes, edge_dicts = await _load_pipeline_and_edges(session, pipeline_id)
    if pipeline is None:
        return None

    # Expand composite nodes into flat sub-pipeline nodes BEFORE agent
    # materialization so sub-node agents get their prompt/model_backend
    # embedded like top-level nodes. After this the snapshot graph contains
    # only flat node types and the compiled runtime needs no changes.
    nodes, edge_dicts, composite_bindings = await expand_composites_in_graph(
        session,
        org_id=pipeline.organisation_id,
        nodes=nodes,
        edges=edge_dicts,
        pipeline_default_profile_id=getattr(pipeline, "environment_profile_id", None),
    )
    agents, _, parameter_schema_ids, agent_versions, agent_version_by_node = await _materialize_agent_fields(
        session,
        nodes,
        organisation_id=pipeline.organisation_id,
    )
    environment_profile_pins = await _build_environment_profile_pins(
        session,
        pipeline,
        nodes,
        agent_version_by_node=agent_version_by_node,
    )
    parameter_bindings = await _resolve_parameter_bindings(session, nodes, parameter_schema_ids)
    connectors_by_id, schema_models_by_id, backends_by_id = await _load_reference_models(session, nodes, agents, agent_versions)
    return _SnapshotSource(
        pipeline=pipeline,
        nodes=nodes,
        edge_dicts=edge_dicts,
        composite_bindings=composite_bindings,
        agents=agents,
        parameter_bindings=parameter_bindings,
        connectors_by_id=connectors_by_id,
        schema_models_by_id=schema_models_by_id,
        backends_by_id=backends_by_id,
        environment_profile_pins=environment_profile_pins,
        agent_versions=agent_versions,
        agent_version_by_node=agent_version_by_node,
    )


def _resolve_model_classes_for_snapshot(source: _SnapshotSource, *, version_kind: str) -> None:
    """Resolve every node's model_class; an EDIT snapshot fails OPEN (logged)."""
    try:
        resolve_graph_model_classes(
            source.nodes,
            pipeline_name=str(source.pipeline.name),
            registry_path=get_settings().model_class_registry_path,
        )
    except ModelClassResolutionError as exc:
        if version_kind == "run":
            raise
        _log.warning(
            "snapshot_model_class_resolution_failed pipeline_id=%s version_kind=%s: %s",
            source.pipeline.id,
            version_kind,
            exc.detail,
        )


async def _next_snapshot_version(session: AsyncSession, pipeline_id: uuid.UUID) -> int:
    """Read ``max(snapshot_version)`` for the pipeline and reserve the next value."""
    version_result = await session.execute(select(func.coalesce(func.max(PipelineSnapshot.snapshot_version), 0)).where(PipelineSnapshot.pipeline_id == pipeline_id))
    return int(version_result.scalar_one()) + 1


async def _guardrail_pin_set(
    session: AsyncSession,
    pipeline: Pipeline,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Load the pipeline's guardrail pin set and its integrity fingerprint."""
    guardrail_pins = await _load_guardrail_pins(session, pipeline)
    return guardrail_pins, _fingerprint_guardrail_pins(guardrail_pins)


async def _policy_gate_pin_set(
    session: AsyncSession,
    pipeline: Pipeline,
) -> tuple[list[dict[str, Any]], str | None]:
    """Load the pipeline's live policy-gate pin set and its fingerprint."""
    policy_gate_rows = await _load_policy_gate_rows_for_pipeline(
        session,
        pipeline_id=pipeline.id,
        organisation_id=pipeline.organisation_id,
    )
    policy_gate_pins = _build_policy_gate_pins(policy_gate_rows)
    return policy_gate_pins, _fingerprint_policy_gate_pins(policy_gate_pins)


def _version_snippet_pins(resolved: dict[str, Any]) -> list[dict[str, Any]]:
    pins: list[dict[str, Any]] = []
    for field_name, key in (("roleSnippets", "role"), ("guidanceSnippets", "guidance")):
        raw_entries = resolved.get(field_name)
        if not isinstance(raw_entries, list):
            continue
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            pins.append(
                {
                    "field": key,
                    "targetKey": entry.get("targetKey"),
                    "snippetId": entry.get("snippetId"),
                    "snippetVersionId": entry.get("snippetVersionId"),
                    "kind": entry.get("kind"),
                    "slug": entry.get("slug"),
                    "bodySha256": entry.get("bodySha256"),
                    "origin": entry.get("origin"),
                    "versionId": entry.get("versionId"),
                }
            )
    return pins


def _version_file_pins(resolved: dict[str, Any]) -> list[dict[str, Any]]:
    raw_entries = resolved.get("files")
    if not isinstance(raw_entries, list):
        return []
    return [
        {
            "path": entry.get("path"),
            "sha256": entry.get("sha256"),
            "origin": entry.get("origin"),
            "versionId": entry.get("versionId"),
        }
        for entry in raw_entries
        if isinstance(entry, dict)
    ]


def _version_mcp_pins(resolved: dict[str, Any]) -> list[dict[str, Any]]:
    raw_entries = resolved.get("mcpServers")
    if not isinstance(raw_entries, list):
        return []
    return [
        {
            "mcpServerId": entry.get("mcpServerId"),
            "toolsHash": entry.get("toolsHash"),
            "allowedTools": list(entry.get("allowedTools") or []),
            "transport": entry.get("transport"),
            "origin": entry.get("origin"),
            "versionId": entry.get("versionId"),
        }
        for entry in raw_entries
        if isinstance(entry, dict)
    ]


def _version_capabilities(version: AgentVersion) -> list[str]:
    return agent_version_required_capabilities(version)


def _version_model_id(source: _SnapshotSource, node: dict[str, Any], version: AgentVersion) -> str | None:
    if version.kind == "harness":
        resolved_model = node.get("_resolved_model")
        return str(resolved_model) if isinstance(resolved_model, str) and resolved_model else None
    if version.model_backend_id is None:
        return None
    backend = source.backends_by_id.get(version.model_backend_id)
    return str(backend.model_id) if backend is not None and backend.model_id is not None else None


def _node_addendum_hash(node: dict[str, Any], version: AgentVersion) -> str | None:
    if version.kind != "harness":
        return None
    addendum = node.get("agent_prompt")
    if not isinstance(addendum, str) or not addendum:
        return None
    return hashlib.sha256(addendum.encode()).hexdigest()


def _version_agent_name(resolved: dict[str, Any]) -> str | None:
    agent = resolved.get("agent")
    if not isinstance(agent, dict):
        return None
    raw = agent.get("displayName")
    return raw if isinstance(raw, str) and raw else None


def _build_agent_pin_entries(source: _SnapshotSource) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for node in source.nodes:
        node_id = str(node.get("id"))
        version = source.agent_version_by_node.get(node_id)
        if version is None:
            continue
        resolved = version.resolved_json if isinstance(version.resolved_json, dict) else {}
        entries[node_id] = {
            "node_id": node_id,
            "agent_id": str(version.agent_id),
            "agent_name": _version_agent_name(resolved),
            "agent_version_id": str(version.id),
            "agent_version_no": int(version.version_no),
            "resolved_digest": str(version.resolved_digest),
            "bundle_digest": str(version.bundle_digest),
            "parent_version_id": str(version.parent_version_id) if version.parent_version_id is not None else None,
            "kind": str(version.kind),
            "harness": effective_harness_for_version(version),
            "model_class": effective_model_class_for_version(version),
            "model_id": _version_model_id(source, node, version),
            "bootstrap_version_requirement": AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT if version.kind == "harness" else None,
            "capabilities": _version_capabilities(version),
            "snippets": _version_snippet_pins(resolved),
            "files": _version_file_pins(resolved),
            "mcp_servers": _version_mcp_pins(resolved),
            "node_addendum_hash": _node_addendum_hash(node, version),
        }
        org_id = getattr(source.pipeline, "organisation_id", None)
        if org_id is not None and getattr(source.pipeline, "id", None) is not None:
            entries[node_id]["agent_identity"] = agent_identity_for_node(
                organisation_id=org_id,
                pipeline_id=source.pipeline.id,
                node_id=node_id,
                agent_version=str(version.id),
            ).to_dict()
    return entries


def _add_snapshot_agent_pins(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    entries: dict[str, dict[str, Any]],
) -> None:
    for node_id, entry in entries.items():
        parent_version_id = entry.get("parent_version_id")
        session.add(
            SnapshotAgentPin(
                organisation_id=organisation_id,
                snapshot_id=snapshot_id,
                node_id=uuid.UUID(node_id),
                agent_id=uuid.UUID(str(entry["agent_id"])),
                agent_version_id=uuid.UUID(str(entry["agent_version_id"])),
                agent_version_no=int(entry["agent_version_no"]),
                parent_version_id=uuid.UUID(str(parent_version_id)) if parent_version_id is not None else None,
                kind=str(entry["kind"]),
                harness=entry.get("harness"),
                model_class=entry.get("model_class"),
                model_id=entry.get("model_id"),
                resolved_digest=str(entry["resolved_digest"]),
                bundle_digest=str(entry["bundle_digest"]),
                bootstrap_version_requirement=entry.get("bootstrap_version_requirement"),
                capabilities_json=list(entry.get("capabilities") or []),
                snippet_pins_json=list(entry.get("snippets") or []),
                file_pins_json=list(entry.get("files") or []),
                mcp_pins_json=list(entry.get("mcp_servers") or []),
                node_addendum_hash=entry.get("node_addendum_hash"),
            )
        )


async def _insert_snapshot_once(
    session: AsyncSession,
    source: _SnapshotSource,
    attempt_state: _SnapshotAttempt,
    *,
    account_id: uuid.UUID | None,
    version_kind: str,
    created_kind: str,
    draft: bool,
    channel: str,
) -> PipelineSnapshot:
    """Assemble and insert one snapshot row; must run inside the savepoint."""
    pipeline = source.pipeline
    snapshot_version = await _next_snapshot_version(session, pipeline.id)
    attempt_state.version_read_completed = True

    connector_bindings = _build_connector_bindings(
        source.nodes,
        source.connectors_by_id,
        organisation_id=pipeline.organisation_id,
        pipeline_id=pipeline.id,
        agent_version_by_node=source.agent_version_by_node,
    )
    schema_pins = _build_schema_pins(source.agents, source.schema_models_by_id, source.agent_versions)
    prompt_pins, model_backend_pins = _build_prompt_and_backend_pins(source.agents, source.backends_by_id, source.agent_versions)
    agent_pin_entries = _build_agent_pin_entries(source)
    agent_pins_json = build_agent_pins_summary(agent_pin_entries) if agent_pin_entries else None

    graph_json = {
        "nodes": source.nodes,
        "edges": source.edge_dicts,
    }

    # Guardrail snapshot pin (FAR-223 item 10): serialize the pipeline's bound
    # guardrail rows so a replay evaluates the ORIGINAL conditions (the pinned
    # set), never the live rows. Loaded here — not inside create_run — so the
    # pin is immutable like the graph itself.
    guardrail_pins, guardrail_pins_fingerprint = await _guardrail_pin_set(session, pipeline)

    # FAR-967 chunk 10 (s3.1 - s3.3): policy-gate snapshot pins.
    # Only live, enabled gates are pinned (criterion 14);
    # disabled gates are excluded from the pin set at creation.
    policy_gate_pins, policy_gate_pins_fingerprint = await _policy_gate_pin_set(session, pipeline)
    pipeline_config = read_pipeline_config(pipeline)

    snapshot = PipelineSnapshot(
        organisation_id=pipeline.organisation_id,
        pipeline_id=pipeline.id,
        snapshot_version=snapshot_version,
        account_id=account_id,
        graph_json=graph_json,
        connector_bindings_json=connector_bindings,
        schema_pins_json=schema_pins,
        prompt_pins_json=prompt_pins,
        model_backend_pins_json=model_backend_pins,
        composite_bindings_json=source.composite_bindings or None,
        parameter_bindings_json=source.parameter_bindings or None,
        guardrail_pins_json=guardrail_pins,
        guardrail_pins_fingerprint=guardrail_pins_fingerprint,
        policy_gate_pins_json=policy_gate_pins,
        policy_gate_pins_fingerprint=policy_gate_pins_fingerprint,
        config_json=copy.deepcopy(pipeline_config) if pipeline_config is not None else {},
        run_context_defaults=copy.deepcopy(pipeline.run_context_defaults),
        default_autonomy_level=pipeline.default_autonomy_level,
        max_autonomy_level=pipeline.max_autonomy_level,
        stdout_retention_config=copy.deepcopy(pipeline.stdout_retention_config),
        # FAR-1558: freeze the pipeline's environment-profile binding onto the
        # snapshot. The snapshot column has existed since 0003/0110 and is what
        # dispatch reads (runner_dispatch / executor / graph_validator) — it
        # was simply never written. NULL = unbound, i.e. the historical default
        # route (provider_type "none").
        environment_profile_id=pipeline.environment_profile_id,
        environment_profile_pins_json=source.environment_profile_pins,
        agent_pins_json=agent_pins_json,
        version_kind=version_kind,
        created_kind=created_kind,
        draft=draft,
        channel=channel,
    )
    session.add(snapshot)
    await session.flush()

    # Inside the savepoint: a rolled-back attempt expunges these rows together
    # with the snapshot row, so a retry can never duplicate them.
    _add_snapshot_schema_pins(session, pipeline.organisation_id, snapshot.id, source.nodes)
    _add_snapshot_agent_pins(session, pipeline.organisation_id, snapshot.id, agent_pin_entries)
    return snapshot


def _handle_snapshot_allocation_error(
    exc: IntegrityError,
    *,
    pipeline_id: uuid.UUID,
    attempt: int,
) -> None:
    """Decide the retry cycle's outcome for an IntegrityError.

    A non-collision integrity failure propagates unchanged. Exhaustion raises
    the terminal ``SnapshotVersionAllocationError``; otherwise the attempt is
    logged and the caller retries with a freshly read version.
    """
    if not _is_snapshot_version_conflict(exc):
        # Any other integrity failure (FK, RLS, pin constraints) is not an
        # allocation collision — never swallowed, never retried: it would fail
        # identically on every attempt.
        raise
    if attempt == SNAPSHOT_VERSION_ATTEMPTS:
        # Exhaustion is the terminal outcome of the retry cycle: log it
        # explicitly so a fully wedged allocation is visible by the failure
        # line alone, without relying on the propagated exception surviving
        # log filtering.
        _log.warning(
            "snapshot_version_allocation_exhausted pipeline_id=%s attempts=%s",
            pipeline_id,
            SNAPSHOT_VERSION_ATTEMPTS,
        )
        raise SnapshotVersionAllocationError(pipeline_id, SNAPSHOT_VERSION_ATTEMPTS) from exc
    _log.warning(
        "snapshot_version_conflict_retry pipeline_id=%s attempt=%s/%s",
        pipeline_id,
        attempt,
        SNAPSHOT_VERSION_ATTEMPTS,
    )


async def _allocate_snapshot(
    session: AsyncSession,
    source: _SnapshotSource,
    *,
    account_id: uuid.UUID | None,
    version_kind: str,
    created_kind: str,
    draft: bool,
    channel: str,
) -> PipelineSnapshot | None:
    """Bounded optimistic retry of the version read + insert (FAR-1287/1625)."""
    pipeline_id = source.pipeline.id
    for attempt in range(1, SNAPSHOT_VERSION_ATTEMPTS + 1):
        attempt_state = _SnapshotAttempt()
        try:
            async with session.begin_nested():
                # A ProgrammingError propagates so the SAVEPOINT ROLLS BACK
                # (swallowing it would let the block exit cleanly and RELEASE
                # the savepoint on an aborted transaction (25P02), masking the
                # original error); it is mapped to the historical ``None``
                # outside the block.
                return await _insert_snapshot_once(
                    session,
                    source,
                    attempt_state,
                    account_id=account_id,
                    version_kind=version_kind,
                    created_kind=created_kind,
                    draft=draft,
                    channel=channel,
                )
        except ProgrammingError:
            if attempt_state.version_read_completed:
                raise
            # Pre-existing contract: a missing/unreadable snapshot_version
            # column (migration not applied yet) reports "no snapshot".
            return None
        except IntegrityError as exc:
            _handle_snapshot_allocation_error(exc, pipeline_id=pipeline_id, attempt=attempt)
    # Unreachable by construction: the final attempt always returns or raises.
    raise SnapshotVersionAllocationError(pipeline_id, SNAPSHOT_VERSION_ATTEMPTS)


async def create_snapshot_from_live_graph(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    version_kind: str = "run",
    created_kind: str = "run",
    draft: bool = False,
    channel: str = "none",
) -> PipelineSnapshot | None:
    """Lock and copy the authoritative live graph into an immutable snapshot.

    The caller must already be inside a transaction with the organisation RLS
    context set. Uses a Postgres advisory lock (session-scoped) to serialise
    snapshot creation for a given pipeline, avoiding transaction-scoped FOR
    UPDATE so the caller's transaction is not blocked during graph loading.

    FAR-1287: the advisory lock lives on a DEDICATED connection opened from a
    dedicated NullPool lock engine (see :func:`_snapshot_lock_engine` and
    :func:`_dedicated_lock_engine`) and is released — unlock plus guaranteed
    disposal — on that same connection in the ``finally``. The caller's
    session/connection is never asked to acquire or release it, so a failure
    inside the copy (aborted caller transaction) can no longer leave the lock
    held by a pooled connection and wedge every later snapshot for that
    pipeline; and because the lock engine is not the caller's pool, concurrent
    snapshot creations never consume a second main-pool slot each.

    FAR-402 P6: the run-start callers (webhook/replay/trigger/manual/slack)
    keep the defaults and produce a ``version_kind='run'`` snapshot; live-edit
    saves go through ``create_snapshot_edit`` which passes ``version_kind='edit'``
    so the live-edit chain stays distinguishable from run-frozen snapshots.

    FAR-527: lock acquisition retries up to ``SNAPSHOT_LOCK_ATTEMPTS`` times,
    sleeping ``SNAPSHOT_LOCK_RETRY_SLEEP_SECONDS`` between attempts, so a
    near-simultaneous run-start (which holds the lock only for the fast graph
    copy) no longer fails the trigger outright. The whole acquisition is also
    bounded by ``_SNAPSHOT_LOCK_ACQUIRE_TIMEOUT_SECONDS``, so an unavailable
    lock source fails fast instead of stalling. Raises
    SnapshotLockNotAvailableError only after a bound is exhausted.

    FAR-1625 (version-allocation race): the graph-copy lock above is released
    before the caller's commit, so a SEPARATE transaction-scoped lock serialises
    the version read+insert — see :func:`_acquire_snapshot_allocation_lock`,
    which is the authoritative description of the lock resource and ordering.
    The graph-copy lock is released BEFORE that allocation phase so its wait
    never holds the session-scoped graph lock.

    Retry scope (the documented choice): the GRAPH COPY — pipeline + edges,
    composite expansion, agent materialisation, parameter bindings, reference
    models — runs exactly once, outside the savepoint. Inside it, the version
    read, the guardrail/policy-gate pin loads and the insert are re-run on a
    retry. Those pin loads are two cheap SELECTs that already sit between the
    version read and the insert, so keeping them inside the savepoint means a
    retry can never assemble a row from a read set that straddles a rollback —
    and the first attempt issues statements in exactly the order it did before
    the retry existed. ``_add_snapshot_schema_pins`` runs inside the same
    savepoint, so a rolled-back attempt expunges its pin rows with the snapshot
    row: a retry can never duplicate them.
    """
    key1, key2 = _pipeline_lock_keys(pipeline_id)
    lock_conn = await _acquire_snapshot_lock(session, pipeline_id=pipeline_id, key1=key1, key2=key2)
    graph_lock_released = False

    try:
        source = await _copy_live_graph_for_snapshot(session, pipeline_id)
        if source is None:
            return None

        # FAR-1743 / ADR 037 rev 2 (EXPERIMENTAL): resolve every sandbox_agent
        # node's model_class HERE — the per-run mint seam that already bakes
        # prompt/backend/guardrail pins — and bake `_resolved_model` /
        # `_model_origin` into the node metadata of every node that can
        # CONSUME the value (declares model_class or references `{{ model }}`;
        # a covered literal node gets no bake — the registry's intent is never
        # recorded as the model that ran), so every later render replays the
        # SNAPSHOT, never the live registry (deterministic replay). Fail closed
        # (D3) for a RUN snapshot: an unknown class or a
        # missing/unreadable/corrupt registry raises ModelClassResolutionError
        # BEFORE any snapshot row is inserted, so the run is refused
        # pre-dispatch — no sandbox, zero cost. An EDIT snapshot fails OPEN
        # (logged) so a broken registry can never lock authors out of graph
        # saves; any run that later consumes such an unbaked node still fails
        # closed at render (node_runner / runner_dispatch backstop).
        _resolve_model_classes_for_snapshot(source, version_kind=version_kind)

        # FAR-1625: release the graph-copy lock BEFORE the allocation phase, so
        # its wait never holds the session-scoped graph lock (see the helper).
        # The graph copy itself is done, so the lock has served its purpose.
        #
        # The flag is set BEFORE the call: ``_release_snapshot_lock``'s dispose
        # runs under ``asyncio.shield`` on every path (including cancellation),
        # so the lock is physically released even if the call itself raises —
        # marking it first keeps the ``finally`` from attempting a second
        # release on an already-disposed connection.
        graph_lock_released = True
        await _release_snapshot_lock(lock_conn, key1=key1, key2=key2)

        # FAR-1625: serialise the version read+insert (see the helper).
        await _acquire_snapshot_allocation_lock(session, pipeline_id=pipeline_id)

        # FAR-1287 Part 2: bounded OPTIMISTIC retry of the version allocation —
        # now a defensive backstop behind the FAR-1625 serialisation lock. The
        # graph copy above ran once; each attempt re-reads
        # ``max(snapshot_version)``, re-loads the two pin sets and inserts,
        # ALL inside a SAVEPOINT so a collision on
        # ``uq_pipeline_snapshot_version`` rolls back to the savepoint — the
        # caller's outer transaction stays usable and the attempt re-runs with a
        # freshly read version instead of surfacing IntegrityError at a caller.
        return await _allocate_snapshot(
            session,
            source,
            account_id=account_id,
            version_kind=version_kind,
            created_kind=created_kind,
            draft=draft,
            channel=channel,
        )
    finally:
        # Runs on every exit — success, `return None`, a ProgrammingError at the
        # version read, an IntegrityError at flush, or a cancellation — and the
        # unlock + disposal happen on the dedicated connection, never the
        # caller's (possibly aborted) session.
        #
        # FAR-1625: on the success path the graph-copy lock was already released
        # early (before the allocation phase); only a failure BEFORE that point
        # still reaches here holding it. Releasing twice would be a double
        # unlock + double dispose, hence the guard.
        if not graph_lock_released:
            await _release_snapshot_lock(lock_conn, key1=key1, key2=key2)


async def create_snapshot_edit(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    draft: bool = False,
    channel: str = "none",
) -> PipelineSnapshot | None:
    """Snapshot the live graph as a LIVE-EDIT version (FAR-402 P6).

    A live-edit save reuses the snapshot machinery but tags the row as
    ``version_kind='edit'`` / ``created_kind='edit'``, so the editor's save
    history (the live-edit chain) is distinguishable from run-frozen snapshots.
    Each save leaves the prior snapshot row immutable, so rollback remains a
    pointer swap to a prior snapshot (``rollback_to_snapshot``).
    """
    return await create_snapshot_from_live_graph(
        session,
        pipeline_id=pipeline_id,
        account_id=account_id,
        version_kind="edit",
        created_kind="edit",
        draft=draft,
        channel=channel,
    )
