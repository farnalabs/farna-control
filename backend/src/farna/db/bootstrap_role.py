"""Bootstraps the runtime DB roles with DML-only permissions.

Connects as the migration/owner user (DATABASE_ADMIN_URL, superuser) to
(re)create the roles, then grants DML on existing and future tables/sequences,
plus USAGE on the public schema. "Future" covers both creators: objects the
owner (the migration role) creates, and objects the APP role creates at runtime
(the LangGraph checkpointer tables are created inside the backend lifespan) —
see the ``ALTER DEFAULT PRIVILEGES ... FOR ROLE`` block in ``_apply_role_ddl``.
Safe to run multiple times — checks pg_roles before creating. Passwords are
reconciled from each role's URL when that URL is configured (ALTER ... PASSWORD
with the URL's password — the same value every run, so re-running never changes
a working credential); when the URL is NOT configured the existing role's
password is left untouched (FAR-1519: a warm-boot re-run must never reset a
working password), and a role that does not exist yet is created with a random
placeholder that a later URL-configured boot reconciles.

Deliverable (A) of the break-glass admin recovery plan adds:
  * ``farna_control_breakglass`` (LOGIN, BYPASSRLS) — the dedicated operator role used
    by the break-glass CLI (dedicated credential from
    FARNA_CONTROL_BREAK_GLASS_DATABASE_URL; a placeholder password is used when the URL
    is not configured yet, replaced on a later boot once (B) ships the URL).
  * ``farna_control_migrate`` (NOSUPERUSER, NOLOGIN, BYPASSRLS) — owner of the four
    transferred tables (accounts, org_memberships, token_families,
    org_api_keys) and of the ``deactivate_break_glass`` SECURITY DEFINER so the
    function's cross-org reads/writes work under FORCE RLS.
  * The ``accounts`` UPDATE ALLOW-LIST re-apply (REVOKE table-level UPDATE +
    GRANT the explicit writable columns) — guarded by to_regclass so the
    before-alembic boot run cannot fail on a not-yet-existing table/column.
  * ``farna_control_breakglass`` grants per plan §0(c) — SELECT on the read surfaces
    (org_memberships, token_families, org_api_keys, organisations, and
    alembic_version for migration-state triage), SELECT+INSERT on
    accounts/org_memberships, SELECT+INSERT on audit_events,
    SELECT+INSERT/UPDATE on audit_chain_heads, sequence USAGE. The three
    break-glass column UPDATE grants are deliverable (B) and are NOT applied
    here. ``farna_control_app`` is NEVER granted membership in either role.
  * Deliverable (B): after the grants are re-applied, the allow-list and role
    posture are ASSERTED (fatal): no table-level UPDATE grant on accounts for
    farna_control_app OR PUBLIC, UPDATE-grant set-equality with the allow-list, the
    three break-glass columns not writable by farna_control_app, ``rolsuper = false``
    for the app role, ``rolbypassrls = false`` for the app role (tenant
    isolation relies on RLS policies — BYPASSRLS is only for cross-org system
    roles), and no membership in the privileged roles.

Concurrency (FAR-1200): on a multi-replica deployment every replica runs this
bootstrap on first boot, and two concurrent runs updating the same system
catalog tuples (pg_authid / ACL entries) collide with
``asyncpg InternalServerError: tuple concurrently updated``. The bootstrap
therefore (1) serialises on a session-scoped advisory lock
(``pg_try_advisory_lock`` + bounded polling, the codebase convention — fail
open with a warning when the budget is exhausted, never worse than the
pre-lock behaviour) and (2) retries the (idempotent) DDL body a bounded number
of times on that specific error, which also covers a rolling deploy where an
old, unlocked replica races a new one.
"""

import asyncio
import logging
import os
import re
import secrets
import sys
from urllib.parse import unquote, urlparse, urlunparse

import asyncpg  # asyncpg does not publish a py.typed marker

from farna.db.url_utils import LEGACY_OWNER_ROLE, OWNER_ROLE, SYSTEM_ROLE

_log = logging.getLogger(__name__)

REQUIRED_VARS = ["DATABASE_ADMIN_URL", "DATABASE_URL"]

_BREAK_GLASS_ROLE = "farna_control_breakglass"
_MIGRATE_ROLE = "farna_control_migrate"
# The canonical names live in the leaf URL-contract module so the launcher, the
# bootstrap and the doctor can never disagree about which role is the system
# role / the owner (FAR-2570).
_SYSTEM_ROLE = SYSTEM_ROLE

# The tables the LangGraph checkpointer creates at runtime, as the app role.
# Listed here because the db layer cannot import the saver in core; a unit test
# pins this list to the saver's CREATE TABLE statements.
_CHECKPOINTER_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")

# Runtime roles from earlier deployments that may still own the checkpointer
# tables. Ownership repair is deliberately limited to these three names plus
# the current admin connection role; no arbitrary owner is ever transferred.
#   * "app_" + the legacy owner role: production was found with the
#     checkpointer tables owned by this role. Boot as
#     farna_control_app then failed on the saver's ``ALTER TABLE
#     checkpoint_blobs ALTER COLUMN blob DROP NOT NULL`` with
#     InsufficientPrivilege until ownership was repaired.
#   * the legacy owner role + "_app": the pre-rebrand runtime role referenced
#     by the repo's migration environment and legacy repair tooling.
#   * "staging_" + the legacy owner role: the provider-created legacy login
#     role on staging (symmetric with "app_" + the legacy owner role on
#     production), under which staging's checkpointer tables were found owned.
#     The saver's startup migrations failed as farna_control_app with an
#     ``InsufficientPrivilege`` (schema version 3 vs image 10) until ownership
#     was repaired.
_LEGACY_RUNTIME_OWNERS = (
    f"app_{LEGACY_OWNER_ROLE}",
    f"{LEGACY_OWNER_ROLE}_app",
    f"staging_{LEGACY_OWNER_ROLE}",
)

# FAR-1200: serialise concurrent first-boot bootstraps (multi-replica deploys).
# Dedicated (int4, int4) advisory-lock key — distinct from the migration lock
# (72001, 1) in api.main / db.migrations.env and the integration-fixture lock
# (72002, 1). ``pg_try_advisory_lock`` + bounded polling is the codebase
# convention: a bare blocking ``pg_advisory_lock`` under a client timeout races
# server-side acquisition against the client.
_BOOTSTRAP_LOCK_KEY = (72003, 1)
_BOOTSTRAP_LOCK_POLL_ATTEMPTS = 60
_BOOTSTRAP_LOCK_POLL_INTERVAL = 1.0

# Bounded retry for the observed ``tuple concurrently updated`` collision. The
# DDL body is idempotent, so re-running it after a lost race is safe.
_BOOTSTRAP_MAX_ATTEMPTS = 3
_BOOTSTRAP_RETRY_BACKOFF_SECONDS = 0.5

# The single-sourced allow-list constant for writable accounts columns.
# Every future column added to accounts must be allow-listed here or be
# read-only (schema-evolution contract — ADR-047/018 amendment).
ACCOUNTS_WRITABLE_COLUMNS = (
    "email",
    "display_name",
    "password_hash",
    "active",
    "auth_provider",
    "sso_subject",
    "sso_provider_key",
    "preferences",
    "last_login",
    "is_system_admin",
    "must_change_password",
    "updated_at",
)


def _parse_role(url: str) -> str:
    """Extract the username from a database URL."""
    return urlparse(url).username or ""


def _parse_password(url: str) -> str:
    """Extract the password from a database URL, URL-unescaped."""
    parsed = urlparse(url)
    return unquote(parsed.password) if parsed.password else ""


# Role names come from parsed database URLs (attacker-influenceable via env
# config), so every identifier interpolated into CREATE/ALTER ROLE DDL must be
# a plain lowercase Postgres identifier — no quotes, semicolons, or spaces.
_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Guard a Postgres role identifier before f-string DDL interpolation.

    Raises ``ValueError`` when the role name contains characters that could
    break out of the double-quoted identifier or terminate the statement.
    """
    if not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid role identifier: {name!r}")
    return name


def _escape_pg_string_literal(value: str) -> str:
    """Escape a value for interpolation into a Postgres single-quoted literal.

    Postgres literals do NOT self-escape a raw ``'`` — an unescaped quote
    terminates the literal mid-statement, and asyncpg ``execute()`` runs
    multi-statement SQL on this superuser connection, so a password parsed
    from a URL-decoded DB URL (``_parse_password``) could terminate the
    PASSWORD literal and inject arbitrary role DDL.
    """
    return value.replace("'", "''")


def _role_attributes(*, login: bool, bypassrls: bool) -> str:
    """Build the LOGIN/NOSUPERUSER/BYPASSRLS clause shared by CREATE/ALTER ROLE.

    Every attribute that the posture assertion checks is stated EXPLICITLY.
    ``ALTER ROLE ... WITH`` only sets the attributes it lists, so a role that
    already carries a privileged attribute would keep it forever and fail the
    boot-time posture assertion on every release:

    * ``NOBYPASSRLS`` when ``bypassrls`` is False — observed on prod 2026-09-03
      where ``farna_control_app`` had ``rolbypassrls = true``.
    * ``NOSUPERUSER`` for every LOGIN role — a role provisioned as a superuser
      (e.g. by an ``initdb -U`` bootstrap role that the app was wrongly wired
      to, FAR-2570) can otherwise never be demoted by this bootstrap, so the
      posture assertion would fail on every boot with no repair path.

    BYPASSRLS is only ever granted to the cross-org roles
    (``farna_control_system``, ``farna_control_breakglass`` and the NOLOGIN
    table-owner role ``farna_control_migrate``); the application role is
    NOBYPASSRLS because tenant isolation relies on RLS policies.
    """
    if login and bypassrls:
        return "LOGIN NOSUPERUSER BYPASSRLS"
    if login:
        return "LOGIN NOSUPERUSER NOBYPASSRLS"
    if bypassrls:
        return "NOSUPERUSER NOLOGIN BYPASSRLS"
    return "NOSUPERUSER NOLOGIN NOBYPASSRLS"


async def _create_role(conn: asyncpg.Connection, name: str, *, login: bool, password: str, bypassrls: bool) -> None:
    _validate_identifier(name)
    attrs = _role_attributes(login=login, bypassrls=bypassrls)
    if login:
        # nosemgrep: raw-sql-fstring (id validated; password escaped via _escape_pg_string_literal)
        await conn.execute(f"CREATE ROLE \"{name}\" {attrs} PASSWORD '{_escape_pg_string_literal(password)}'")
    else:
        # nosemgrep: raw-sql-fstring (identifiers validated via _validate_identifier / module constants)
        await conn.execute(f'CREATE ROLE "{name}" {attrs}')
    _log.info("Created role: %s (bypassrls=%s)", name, bypassrls)


async def _alter_role(conn: asyncpg.Connection, name: str, *, login: bool, password: str | None, bypassrls: bool) -> None:
    """Bring an existing role's attributes (and password, when given) to spec.

    ``password=None`` means no password is configured for this role (its URL
    is unset): the attribute clause is applied WITHOUT a PASSWORD clause so an
    existing, working credential is never reset by a re-run (FAR-1519).
    """
    _validate_identifier(name)
    attrs = _role_attributes(login=login, bypassrls=bypassrls)
    if login and password is not None:
        # nosemgrep: raw-sql-fstring (id validated; password escaped via _escape_pg_string_literal)
        await conn.execute(f"ALTER ROLE \"{name}\" WITH {attrs} PASSWORD '{_escape_pg_string_literal(password)}'")
    else:
        # nosemgrep: raw-sql-fstring (identifiers validated via _validate_identifier / module constants)
        await conn.execute(f'ALTER ROLE "{name}" WITH {attrs}')
    _log.info("Updated role: %s (bypassrls=%s)", name, bypassrls)


async def _create_or_update_role(conn: asyncpg.Connection, name: str, *, login: bool, password: str | None, bypassrls: bool = True) -> None:
    """Idempotently create/update a role, optionally applying LOGIN/BYPASSRLS.

    ``farna_control_app`` must NEVER have BYPASSRLS — RLS policies enforce tenant
    isolation. Only ``farna_control_breakglass`` and ``farna_control_migrate`` (cross-org
    system roles) receive BYPASSRLS.

    ``password=None`` means the role's URL is not configured (FAR-1519): an
    EXISTING role keeps its current password (only the attributes are
    re-asserted) so a re-run never resets a working credential; a MISSING role
    is created with a random placeholder password that a later boot — once the
    URL is configured — reconciles to the URL's value.
    """
    # Fail closed before the existence probe (FAR-915/FAR-918 merge): the
    # callers below interpolate *name* into role DDL, and ``_create_role`` /
    # ``_alter_role`` also validate, but rejecting here keeps a hostile name
    # from ever reaching the database session.
    _validate_identifier(name)
    exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name)
    if exists:
        await _alter_role(conn, name, login=login, password=password, bypassrls=bypassrls)
    else:
        await _create_role(conn, name, login=login, password=password or secrets.token_urlsafe(24), bypassrls=bypassrls)


async def _table_exists(conn: asyncpg.Connection, table: str) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}"))


async def _existing_columns(conn: asyncpg.Connection, table: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = $1",
        table,
    )
    return {row["column_name"] for row in rows}


async def _apply_accounts_allow_list(conn: asyncpg.Connection, app_user: str) -> None:
    """Re-apply the accounts UPDATE allow-list for farna_control_app.

    Guards on to_regclass + information_schema so the before-alembic boot run
    never fails on a not-yet-existing table/column. The break-glass columns are
    deliberately NOT writable by farna_control_app (deliverable (A) posture: only
    direct-DB / SECURITY DEFINER writes can create a break-glass row).
    """
    _validate_identifier(app_user)
    if not await _table_exists(conn, "accounts"):
        return
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'REVOKE UPDATE ON public.accounts FROM "{app_user}"')
    await conn.execute("REVOKE UPDATE ON public.accounts FROM PUBLIC")

    cols = await _existing_columns(conn, "accounts")
    grant_cols = [c for c in ACCOUNTS_WRITABLE_COLUMNS if c in cols]
    if grant_cols:
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT UPDATE ({", ".join(grant_cols)}) ON public.accounts TO "{app_user}"')
        _log.info("Applied accounts UPDATE allow-list for %s: %s", app_user, ", ".join(grant_cols))


async def _return_checkpointer_tables_to_app_role(conn: asyncpg.Connection, app_user: str) -> None:
    """Give the runtime-created checkpointer tables back to the app role.

    The app role creates and therefore owns these tables, and the saver's
    ``setup()`` runs ``ALTER TABLE`` / ``CREATE INDEX`` on them at every boot.
    PostgreSQL allows those statements only to the table owner, and the runtime
    app role is a non-superuser, so it must own the tables for its startup DDL
    to succeed. Otherwise ``setup()`` fails with ``must be owner of table
    checkpoint_blobs`` (or ``InsufficientPrivilege``) and no later schema
    change to them is ever applied.

    Two ownership states are repaired:
      * a restore replays a ``--no-owner`` dump over the admin connection,
        leaving the tables owned by THIS connection's role;
      * earlier deployments left them owned by a recognised legacy runtime
        owner (see ``_LEGACY_RUNTIME_OWNERS``).

    Only the four known checkpointer tables are considered, and only when the
    owner is the current admin connection role or a recognised legacy runtime
    owner. Tables already owned by ``app_user`` are never altered, and any
    other owner (and every unrelated table) is left untouched.
    """
    _validate_identifier(app_user)
    rows = await conn.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY($1::text[]) AND tableowner <> $2 AND (tableowner = current_user OR tableowner::text = ANY($3::text[]))",
        list(_CHECKPOINTER_TABLES),
        app_user,
        list(_LEGACY_RUNTIME_OWNERS),
    )
    for row in rows:
        table = row["tablename"]
        _validate_identifier(table)
        # nosemgrep: raw-sql-fstring (table and role names validated via _validate_identifier)
        await conn.execute(f'ALTER TABLE public."{table}" OWNER TO "{app_user}"')
        _log.info("Returned ownership of %s to %s", table, app_user)


async def _grant_break_glass(conn: asyncpg.Connection, bg_user: str) -> None:
    """Grant farna_control_breakglass the read/write surfaces it needs (plan §0(c), (A)).

    ``alembic_version`` is part of the read surfaces: break-glass recovery
    triage must be able to read the migration state (permission denied there
    blocked a live break-glass diagnostic on prod, 2026-09-03).
    """
    _validate_identifier(bg_user)
    select_tables = ("org_memberships", "token_families", "org_api_keys", "organisations", "alembic_version")
    existing_select = [t for t in select_tables if await _table_exists(conn, t)]
    if existing_select:
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT SELECT ON {", ".join(f"public.{t}" for t in existing_select)} TO "{bg_user}"')

    for table in ("accounts", "org_memberships"):
        if await _table_exists(conn, table):
            # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
            await conn.execute(f'GRANT SELECT, INSERT ON public.{table} TO "{bg_user}"')

    if await _table_exists(conn, "audit_events"):
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT SELECT, INSERT ON public.audit_events TO "{bg_user}"')
    if await _table_exists(conn, "audit_chain_heads"):
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT SELECT, INSERT, UPDATE ON public.audit_chain_heads TO "{bg_user}"')

    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{bg_user}"')


async def _grant_function_execute(conn: asyncpg.Connection, app_user: str, bg_user: str) -> None:
    """Idempotently re-apply the SECURITY DEFINER EXECUTE grants."""
    _validate_identifier(app_user)
    _validate_identifier(bg_user)
    func_oid = await conn.fetchval("SELECT to_regprocedure('public.deactivate_break_glass(uuid, uuid, boolean)') IS NOT NULL")
    if func_oid:
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT EXECUTE ON FUNCTION public.deactivate_break_glass(uuid, uuid, boolean) TO "{app_user}", "{bg_user}"')


async def _break_glass_column_violations(conn: asyncpg.Connection, app_user: str, cols: set[str]) -> list[str]:
    """Return a violation for every break-glass column the app role can UPDATE.

    The three break-glass columns are deliberately NOT writable by the
    application role: only direct-DB / SECURITY DEFINER writes can create or
    clear a break-glass row. Extracted from ``_find_allow_list_violations`` so
    that function's cognitive complexity stays within the allowed budget.
    """
    violations: list[str] = []
    for col in ("is_break_glass", "break_glass_expires_at", "break_glass_deactivated_at"):
        if col not in cols:
            continue
        ok = await conn.fetchval("SELECT has_column_privilege($1, 'public.accounts', $2, 'UPDATE')", app_user, col)
        if ok:
            violations.append(f"{app_user} can UPDATE break-glass column {col}")
    return violations


async def _find_allow_list_violations(conn: asyncpg.Connection, app_user: str) -> list[str]:
    """Return a list of allow-list / role-posture violations, or [] when clean.

    Deliverable (B) assertions (plan §0(e)) — the allow-list boundary and role
    posture must survive every boot:
    * no table-level UPDATE grant on ``accounts`` for ``farna_control_app`` OR PUBLIC
      (``information_schema.role_table_grants`` is table-level only by
      construction — no ``column_name`` predicate);
    * the set of ``accounts`` columns the app role can UPDATE equals the
      allow-listed writable columns (inverted schema-evolution set-equality),
      and the three break-glass columns are NOT writable by it;
    * the app role is not the cluster OWNER/migrate role (FAR-2570: an app
      wired to the ``initdb -U`` role runs as a superuser and bypasses RLS);
    * ``rolsuper = false`` for the app role;
    * ``rolbypassrls = false`` for the app role (tenant isolation relies on
      RLS policies — BYPASSRLS is only for cross-org system roles);
    * ``farna_control_app`` is not a member of ``farna_control_breakglass`` / ``farna_control_migrate``.

    Runs only when the ``accounts`` table exists — the before-alembic boot run
    on a fresh DB has no tables yet (skip rather than false-pass).
    """
    if not await _table_exists(conn, "accounts"):
        return []

    violations: list[str] = []

    rows = await conn.fetch(
        "SELECT grantee FROM information_schema.role_table_grants WHERE table_schema = 'public' AND table_name = 'accounts' AND privilege_type = 'UPDATE' AND grantee IN ($1, 'PUBLIC')",
        app_user,
    )
    if rows:
        violations.append("accounts has a table-level UPDATE grant for: " + ", ".join(sorted(r["grantee"] for r in rows)))

    cols = await _existing_columns(conn, "accounts")
    writable = set(ACCOUNTS_WRITABLE_COLUMNS) & cols
    granted: set[str] = set()
    for col in cols:
        ok = await conn.fetchval("SELECT has_column_privilege($1, 'public.accounts', $2, 'UPDATE')", app_user, col)
        if ok:
            granted.add(col)
    if granted != writable:
        violations.append(f"{app_user} accounts UPDATE grant drift: granted={sorted(granted)} allow_list={sorted(writable)}")

    violations.extend(await _break_glass_column_violations(conn, app_user, cols))

    # The application must never connect as the cluster owner: initdb makes its
    # ``-U`` role a superuser, so owning the schema and running the app with
    # one role silently bypasses RLS. This is the exact FAR-2570 regression,
    # and it is checked explicitly so the message names the cause instead of
    # only reporting the downstream "is a superuser" symptom. Compare against
    # the database OWNER too, not just the canonical name: a pre-FAR-2570
    # cluster was initialised with ``-U modulo``, and an owner role under any
    # other name must still get the actionable owner message.
    db_owner = await conn.fetchval("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")
    if app_user == OWNER_ROLE or (db_owner is not None and app_user == db_owner):
        violations.append(f"app role {app_user} is the cluster OWNER/migrate role — the application must connect as its dedicated least-privilege app role (the bundled install uses farna_control_app: NOSUPERUSER, NOBYPASSRLS); see DATABASE_ADMIN_URL for the owner connection")

    if await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = $1", app_user):
        violations.append(f"app role {app_user} is a superuser")

    if await conn.fetchval("SELECT rolbypassrls FROM pg_roles WHERE rolname = $1", app_user):
        violations.append(f"app role {app_user} has BYPASSRLS — tenant isolation relies on RLS policies")

    member_rows = await conn.fetch(
        "SELECT b.rolname FROM pg_auth_members m JOIN pg_roles a ON a.oid = m.member JOIN pg_roles b ON b.oid = m.roleid WHERE a.rolname = $1 AND b.rolname IN ($2, $3)",
        app_user,
        _MIGRATE_ROLE,
        _BREAK_GLASS_ROLE,
    )
    if member_rows:
        violations.append(f"app role {app_user} is a member of: {', '.join(sorted(r['rolname'] for r in member_rows))}")

    # farna_control_system must have BYPASSRLS — it is the dedicated cross-org system
    # cron role. If BYPASSRLS was stripped, system crons silently return zero rows.
    if not await conn.fetchval("SELECT rolbypassrls FROM pg_roles WHERE rolname = $1", _SYSTEM_ROLE):
        violations.append(f"farna_control_system role {_SYSTEM_ROLE} does not have BYPASSRLS — system crons need cross-org data access")

    return violations


async def _assert_role_posture(conn: asyncpg.Connection, app_user: str) -> None:
    """Fatal when the allow-list / role-posture assertions find a violation.

    The message is deliberately ACTIONABLE: a posture failure is a security
    regression (a privileged app role bypasses tenant isolation), not a
    transient blip, so the operator must be told which role is wrong and how
    to repair it rather than only that an assertion failed. ``farna-control doctor``
    reports the same violation list through the same predicate.
    """
    violations = await _find_allow_list_violations(conn, app_user)
    if violations:
        raise RuntimeError(
            "Break-glass role posture assertion FAILED:\n  " + "\n  ".join(violations) + "\nRemediation: DATABASE_URL must name the least-privilege application role"
            " (for the bundled install, farna_control_app: NOSUPERUSER, NOBYPASSRLS) and DATABASE_ADMIN_URL the cluster"
            " owner/migration role (farna_control). The bootstrap re-applies the accounts UPDATE"
            " allow-list on every boot; restart the app with both URLs provisioned, then run"
            " `farna-control doctor` to confirm the posture."
        )


def _asyncpg_admin_connect(admin_url: str) -> tuple[str, bool | str]:
    """Build the asyncpg DSN + ssl arg from the SQLAlchemy admin URL.

    asyncpg.connect() rejects SQLAlchemy-only query params (e.g. ``sslmode``)
    in the DSN, but stripping the query string wholesale drops TLS
    requirements — extract ``sslmode`` and hand it to connect() via ``ssl``.
    """
    dsn = admin_url.replace("postgresql+asyncpg://", "postgres://")
    parts = urlparse(dsn)
    ssl: bool | str = False
    if parts.query:
        for item in parts.query.split("&"):
            key, _, value = item.partition("=")
            if key == "sslmode" and value in {"require", "verify-ca", "verify-full"}:
                ssl = value
    return urlunparse((parts.scheme, parts.netloc, parts.path, "", "", "")), ssl


async def _acquire_bootstrap_lock(conn: asyncpg.Connection) -> bool:
    """Poll ``pg_try_advisory_lock`` until acquired or the budget runs out.

    FAR-1200: serialises concurrent multi-replica bootstraps on this admin
    connection for the whole DDL run. Returns False (fail open) when the
    budget is exhausted — the caller then proceeds unlocked, which is never
    worse than the pre-lock behaviour, and the concurrent-update retry still
    applies.
    """
    k1, k2 = _BOOTSTRAP_LOCK_KEY
    for _ in range(_BOOTSTRAP_LOCK_POLL_ATTEMPTS):
        if await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", k1, k2):
            return True
        await asyncio.sleep(_BOOTSTRAP_LOCK_POLL_INTERVAL)
    return False


def _is_concurrent_update_error(exc: BaseException) -> bool:
    """True for the FAR-1200 first-boot race error.

    Two replicas updating the same system-catalog tuple at once surface as
    ``asyncpg InternalServerError: tuple concurrently updated``.
    """
    return isinstance(exc, asyncpg.PostgresError) and "tuple concurrently updated" in str(exc)


async def _apply_role_ddl(
    conn: asyncpg.Connection,
    *,
    app_user: str,
    app_pass: str,
    bg_user: str,
    bg_pass: str | None,
    sys_user: str,
    sys_pass: str | None,
) -> None:
    """Idempotent role/grant/posture body of the bootstrap.

    Safe to re-run after a lost concurrent-update race (FAR-1200): every
    statement is create-or-update / re-grant / re-assert.
    """
    # Idempotent role creation — skips if already exists.
    # farna_control_app must NEVER have BYPASSRLS — RLS policies enforce tenant
    # isolation. farna_control_system (cross-org system cron role) gets BYPASSRLS.
    await _create_or_update_role(conn, app_user, login=True, password=app_pass, bypassrls=False)

    await _create_or_update_role(conn, _MIGRATE_ROLE, login=False, password=None, bypassrls=True)
    await _create_or_update_role(conn, bg_user, login=True, password=bg_pass, bypassrls=True)
    # farna_control_system: dedicated LOGIN BYPASSRLS role for cross-org system cron
    # jobs (analytics_facts_maintenance, journey_reconcile, retention_cleanup,
    # dispatcher_reconcile). Only system crons use this role; farna_control_app is
    # NOBYPASSRLS for tenant isolation.
    await _create_or_update_role(conn, sys_user, login=True, password=sys_pass, bypassrls=True)

    # Role grants for schema/DDL ownership (merged from the break-glass
    # 0036 deliverable + the cost 0065 MIGRATE-role deploy-wiring):
    #   - GRANT CREATE ON SCHEMA public: the migration chain (0036
    #     break-glass) transfers ownership of accounts/org_memberships/
    #     token_families/org_api_keys to farna_control_migrate via ALTER TABLE
    #     ... OWNER TO, which requires CREATE on the owning schema; and
    #     farna_control_migrate creates the RLS-confinement tables (e.g.
    #     cost_components, migration 0066) via SET ROLE farna_control_migrate
    #     from the superuser DATABASE_ADMIN_URL. PG15+ does not grant
    #     CREATE to PUBLIC by default, so the explicit grants are
    #     required (hit on the reset staging DB, 2026-08-04).
    #   - GRANT REFERENCES ON organisations: a new table's org FK
    #     references it; guarded by to_regclass because the pre-alembic
    #     bootstrap runs on a fresh DB where organisations does not
    #     exist yet (migration 0066 re-applies both grants itself,
    #     right before SET ROLE).
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT CREATE ON SCHEMA public TO "{_MIGRATE_ROLE}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT CREATE ON SCHEMA public TO "{app_user}"')
    if await _table_exists(conn, "organisations"):
        # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
        await conn.execute(f'GRANT REFERENCES ON TABLE public.organisations TO "{_MIGRATE_ROLE}"')

    # Grant DML on existing tables.
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{app_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{bg_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{sys_user}"')
    # farna_control_migrate owns the SECURITY DEFINER ``lookup_api_key_org``
    # function (0036 transfers ownership) used by API-key auth. The
    # function executes as farna_control_migrate, so it needs USAGE on schema
    # public to resolve org_api_keys. Without it, every API-key request
    # fails with ``UndefinedTableError: relation "org_api_keys" does not
    # exist`` on DBs that revoke the PUBLIC default schema USAGE.
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{_MIGRATE_ROLE}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{app_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "{app_user}"')
    # farna_control_system: DML on all tables for cross-org system crons.
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{sys_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{sys_user}"')
    # Grant DML on future tables.
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{app_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "{app_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{sys_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO "{sys_user}"')

    # ── FAR-2828: the same defaults, scoped to the APP ROLE as the CREATOR ──
    #
    # ``ALTER DEFAULT PRIVILEGES`` without ``FOR ROLE`` applies only to objects
    # created by the role that ISSUES it — here the ``DATABASE_ADMIN_URL``
    # owner/admin connection. Every Alembic-created table is created by that
    # role, so the four statements above cover the whole migrated schema. They
    # do NOT cover a table the APPLICATION creates at runtime, because those are
    # created by the app role holding ``DATABASE_URL``.
    #
    # The LangGraph checkpointer tables are the live example: ``checkpoints``,
    # ``checkpoint_blobs``, ``checkpoint_writes`` and ``checkpoint_migrations``
    # are created by the checkpointer saver's ``setup()`` inside the backend
    # lifespan (the saver module under ``core/pipeline_engine``, initialised
    # from ``api.main``), i.e. AFTER this bootstrap ran on a fresh install. So
    # on a brand-new database nothing granted them: the app role owned them (and
    # therefore worked), every other role was denied, and ``saq-system`` logged
    # ``permission denied for table checkpoints`` every 5 minutes from the
    # stale-run-recovery sweep — whose zero-progress arm reads ``checkpoints`` —
    # until the next restart (and never at all on a container that never restarts).
    #
    # Scoping the defaults to the app role is the place that cannot rot:
    #   * a fresh install is covered on the boot that CREATES the table, with no
    #     restart needed (the default is applied at CREATE TABLE time);
    #   * any FUTURE runtime-created table inherits the same grants, so this
    #     class of bug cannot reappear under another table name;
    #   * an install whose runtime tables already exist is repaired by the
    #     ``GRANT ... ON ALL TABLES`` above on its next boot.
    # Both paths land on exactly the same privilege set — the one every other
    # table in the schema already carries for the cross-org system role.
    #
    # The verb set is that existing house template, not a narrower checkpoint-
    # specific one: the system role's actual consumers here are SELECT (the
    # recovery sweep), SELECT+UPDATE (Fernet rotation re-encrypts all three
    # tables) and SELECT+DELETE (run retention / org deletion purge them), so a
    # narrower "SELECT only" default would silently break rotation and
    # retention for the next runtime table too. Nothing is granted to PUBLIC and
    # nothing is granted to ``farna_control_breakglass`` (it never reads a
    # checkpoint table).
    #
    # Issuing ``FOR ROLE`` requires the bootstrap connection to be a member of
    # the app role or a superuser — which is the documented ``DATABASE_ADMIN_URL``
    # contract ("the migration/owner user, superuser"); the role DDL earlier in
    # this body already requires the same class of privilege.
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES FOR ROLE "{app_user}" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{sys_user}"')
    # nosemgrep: raw-sql-fstring (role names validated via _validate_identifier / module constants)
    await conn.execute(f'ALTER DEFAULT PRIVILEGES FOR ROLE "{app_user}" IN SCHEMA public GRANT USAGE ON SEQUENCES TO "{sys_user}"')

    # A restored database leaves the checkpointer tables owned by the admin
    # role; older deployments may have left them owned by a legacy runtime role.
    await _return_checkpointer_tables_to_app_role(conn, app_user)

    # Re-apply the accounts UPDATE allow-list (active from deliverable A).
    await _apply_accounts_allow_list(conn, app_user)

    # farna_control_breakglass surface grants (A) + function EXECUTE re-apply.
    await _grant_break_glass(conn, bg_user)
    await _grant_function_execute(conn, app_user, bg_user)

    # Deliverable (B): the allow-list + role-posture assertions (fatal).
    await _assert_role_posture(conn, app_user)

    _log.info("Granted DML permissions to: %s", app_user)


async def _apply_role_ddl_with_retry(
    conn: asyncpg.Connection,
    *,
    app_user: str,
    app_pass: str,
    bg_user: str,
    bg_pass: str | None,
    sys_user: str,
    sys_pass: str | None,
) -> None:
    """Apply the idempotent DDL body, retrying the FAR-1200 concurrent race.

    Two replicas updating the same system-catalog tuple at once surface as
    ``asyncpg InternalServerError: tuple concurrently updated``. The body is
    idempotent, so the collision is retried a bounded number of times with a
    short backoff. A non-concurrent error raises immediately; exhausting the
    budget re-raises the last collision so a persistent fault still fails the
    bootstrap loudly rather than being swallowed.
    """
    # Pre-seeded so the re-raise after the loop is total for the type checker;
    # it is always overwritten before the loop can exhaust (a successful attempt
    # returns, a non-concurrent error raises immediately).
    last_exc: asyncpg.PostgresError = asyncpg.InternalServerError("bootstrap retry budget exhausted")
    for attempt in range(1, _BOOTSTRAP_MAX_ATTEMPTS + 1):
        try:
            await _apply_role_ddl(
                conn,
                app_user=app_user,
                app_pass=app_pass,
                bg_user=bg_user,
                bg_pass=bg_pass,
                sys_user=sys_user,
                sys_pass=sys_pass,
            )
            return
        except asyncpg.PostgresError as exc:
            if not _is_concurrent_update_error(exc):
                raise
            last_exc = exc
            if attempt < _BOOTSTRAP_MAX_ATTEMPTS:
                backoff = _BOOTSTRAP_RETRY_BACKOFF_SECONDS * attempt
                _log.warning(
                    "Concurrent bootstrap update (attempt %d/%d), retrying in %.1fs: %s",
                    attempt,
                    _BOOTSTRAP_MAX_ATTEMPTS,
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)
    # Budget exhausted: every attempt lost the race — surface the last collision.
    raise last_exc


async def _bootstrap(admin_url: str, app_url: str) -> None:
    admin_conn_str, admin_ssl = _asyncpg_admin_connect(admin_url)
    app_user = _parse_role(app_url)
    app_pass = _parse_password(app_url)

    bg_url = os.environ.get("FARNA_CONTROL_BREAK_GLASS_DATABASE_URL", "")
    bg_user = _parse_role(bg_url) or _BREAK_GLASS_ROLE
    # None = URL unconfigured (or passwordless): an existing role KEEPS its
    # password; a missing role gets a random placeholder below. Reconciling a
    # working credential to a fresh random value on every boot is exactly the
    # drift FAR-1519 fixes — only a configured URL may set a password.
    bg_pass = _parse_password(bg_url) or None

    # The entrypoint contract passes the promoted system URL under the legacy
    # launcher name. Do not read the canonical settings alias here: it may be
    # present from a previous process/configuration layer even when this boot
    # has no explicit system URL, which would reset an existing role password.
    sys_url = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL", "")
    sys_user = _parse_role(sys_url) or _SYSTEM_ROLE
    sys_pass = _parse_password(sys_url) or None

    # Fail CLOSED: every role name parsed from env-config URLs is validated
    # BEFORE any session is opened or DDL is built — the GRANT/ROLE DDL below
    # interpolates these names, so a hostile value aborts before it can
    # interpolate (nosemgrep annotations on those statements depend on this).
    for parsed_role in (app_user, bg_user, sys_user):
        _validate_identifier(parsed_role)

    conn = await asyncpg.connect(admin_conn_str, ssl=admin_ssl)
    try:
        # FAR-1200: serialise concurrent first-boot bootstraps across replicas.
        lock_acquired = await _acquire_bootstrap_lock(conn)
        if not lock_acquired:
            _log.warning(
                "Bootstrap advisory lock not acquired within %ss — proceeding unlocked (concurrent-update retry still applies)",
                _BOOTSTRAP_LOCK_POLL_ATTEMPTS * _BOOTSTRAP_LOCK_POLL_INTERVAL,
            )
        try:
            await _apply_role_ddl_with_retry(
                conn,
                app_user=app_user,
                app_pass=app_pass,
                bg_user=bg_user,
                bg_pass=bg_pass,
                sys_user=sys_user,
                sys_pass=sys_pass,
            )
        finally:
            if lock_acquired:
                k1, k2 = _BOOTSTRAP_LOCK_KEY
                await conn.execute("SELECT pg_advisory_unlock($1, $2)", k1, k2)
    finally:
        await conn.close()


async def bootstrap_roles(admin_url: str, app_url: str) -> None:
    """Public async entry used by the lifespan migration path (before + after alembic)."""
    await _bootstrap(admin_url, app_url)


def main() -> None:
    missing = [v for v in REQUIRED_VARS if v not in os.environ]
    if missing:
        _log.error("Missing required env vars: %s", ", ".join(missing))
        sys.exit(1)

    admin_url = os.environ["DATABASE_ADMIN_URL"]
    app_url = os.environ["DATABASE_URL"]

    app_role = _parse_role(app_url)
    _log.info("Bootstrapping role: %s", app_role)
    _log.info("Admin URL host: %s", admin_url.split("@")[1].split(":")[0] if "@" in admin_url else "?")

    try:
        asyncio.run(_bootstrap(admin_url, app_url))
        _log.info("Role bootstrap complete")
    except Exception as exc:
        _log.exception("Role bootstrap failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
