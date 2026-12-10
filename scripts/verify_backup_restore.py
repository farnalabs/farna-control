#!/usr/bin/env python3
"""FAR-19 gate: prove the pg_dump backup + Alembic upgrade/downgrade path.

This script is the automated evidence behind ``docs/operations/backup.md``.
It runs the real ``farna-control backup`` / ``farna-control restore`` CLI against a real
Postgres and proves the whole self-hosted disaster-recovery loop:

  1. reset two scratch databases on the target server (refusing a server that
     is not provably scratch unless ``--allow-role-reset`` is passed)
  2. provision the runtime roles the migration chain requires
  3. ``alembic upgrade heads`` from scratch, then assert the DB is at head
  4. seed representative data (org, account, membership, pipeline,
     snapshot, run) through the ORM
  5. create the LangGraph checkpoint tables exactly as app startup does, then
     seed one row in each of ``checkpoints`` / ``checkpoint_blobs`` /
     ``checkpoint_writes`` (an empty table would make the JSON export and
     restore path vacuous)
  6. ``farna-control backup`` -> pg_dump + checkpoint JSON exports + manifest, then
     assert ALL six artefacts exist and ``database.sql`` is non-empty
  7. ``farna-control restore`` that backup into the second, empty database,
     pointed at the least-privilege application role via ``--app-db-url``
  8. assert the seeded rows AND the three seeded checkpoint rows survived the
     restore, then assert ``farna_control_app``'s runtime role posture directly
     (NOBYPASSRLS + the expected grants) as the restore's own posture step left
     it; the posture is deliberately broken before the restore, so the
     assertion can only pass if the restore actually re-applied it
  9. ``alembic downgrade -1`` on the restored DB, assert it moved OFF head and
     the seeded rows are still there
 10. ``alembic upgrade heads`` again, assert it is back at head with the seeded
     rows still intact
 11. restore a PRE-UPGRADE snapshot over a FORWARD-migrated schema: step the
     source back one revision and snapshot it there, so the dump's SCHEMA STATE
     is one revision behind the head this binary declares (an upgrade snapshots
     before it migrates), migrate it forward again, add the object shape a later
     release's migration adds (a table whose FK targets the existing
     ``organisations`` primary key) and change a seeded row, then restore the
     snapshot with ``--verify-target-schema``. Assert the replay succeeds, the
     database is back at the snapshot's revision, the seeded rows are back (the
     post-snapshot change is undone), the forward-drift object is gone, and the
     pre-restore safety dump was written. This is the documented compose
     recovery (FAR-2667/FAR-2763): a snapshot that cannot be restored onto the
     database it protects is not a recovery point.

Every step failure exits non-zero: no step is reported as having run unless
it ran, and the downgrade/upgrade steps assert the recorded revision actually
moved rather than trusting that the command was not skipped. The gate also
keeps a step LEDGER: each leg is recorded only after it COMPLETES, and the
final success line is printed only when every leg in ``_LEGS`` ran. A leg that
is skipped (a conditional branch, an early return, a future edit) fails the
gate naming what never ran - a gate that reports success while skipping its
verification is worse than a failure.

Usage
-----
Start a throwaway Postgres and run against it. Give the container a unique name
and let Docker assign the host port: a fixed name/port collides with any other
concurrent run, and a killed run leaves both held. This is the same
worktree-unique-port principle the local e2e harness applies::

    NAME=modulo-dr-gate-$(date +%Y%m%d-%H%M%S)
    docker run -d --rm --name "$NAME" \\
        -e POSTGRES_USER=farna_control_test -e POSTGRES_PASSWORD=farna_control_test \\
        -e POSTGRES_DB=farna_control_test -p 0:5432 postgres:16-alpine
    PORT=$(docker port "$NAME" 5432/tcp | tail -1 | sed 's/.*://')

    # Production-shaped split (see docs/operations/backup.md for the full,
    # runnable command): pass the privileged cluster/database administration
    # connection with --database-url, and point DATABASE_URL at the
    # least-privilege application role (Settings still requires the variable).
    # The script also derives that application role itself and passes it with
    # --app-db-url, so the posture leg does not depend on the ambient value.
    uv run --project backend python scripts/verify_backup_restore.py \\
        --database-url postgresql://farna_control_test:farna_control_test@localhost:$PORT/farna_control_test

Run it from the REPOSITORY ROOT — the script lives at ``scripts/`` and imports
the backend package from ``backend/``, so ``cd backend`` first is wrong, not
merely inconvenient.

Cluster-scoped roles
--------------------
This gate resets the runtime roles the migration chain requires
(``farna_control_app``, ``farna_control_migrate``, ``farna_control_breakglass``) with
``DROP ROLE`` / ``CREATE ROLE``. Roles are CLUSTER-scoped, not database-scoped:
pointed at a shared server this rotates the role passwords of every deployment
living on it. The gate therefore refuses to proceed unless the database URL's
host is a loopback/private scratch host AND its database name ends in a scratch
suffix (``_test``, ``_src``, ``_restored``, ...), or ``--allow-role-reset`` is
passed. Only ever point it at a dedicated throwaway server.

``--database-url`` is the privileged administration URL this gate uses for
cluster and database work (it defaults to ``$DATABASE_URL``); the APPLICATION
role the restore's posture step configures is passed explicitly with
``--app-db-url`` (it is ``_APP_ROLE`` on the same host, never the admin URL),
so the posture leg always exercises a production-shaped least-privilege role
even if ``$DATABASE_URL`` is unset or names the wrong role. ``DATABASE_URL``
itself must still be set (Settings requires it) and should name the application
role. ``pg_dump`` and ``psql`` (major version >= the server's) must be on
``PATH``: ``farna-control backup`` and ``farna-control restore`` shell out to
them.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import secrets
import shutil
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlparse, urlunparse

import psycopg
from alembic import command as alembic_command
from alembic.config import Config
from alembic.script import ScriptDirectory

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"

_SEED_PIPELINE_NAME = "Backup Gate Pipeline"
_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")

# FAR-2763: the forward-drift leg. The probe table and the post-snapshot marker
# stand in for what a LATER release's migration adds after a snapshot is taken.
_DRIFT_PROBE_TABLE = "pre_upgrade_drift_probe"
_POST_SNAPSHOT_PIPELINE_NAME = "Written After The Snapshot"
_SAFETY_DUMP_GLOB = "pre-restore-dump-*"

# Every artefact ``farna-control backup`` must produce. All six are asserted after the
# backup so a silently-missing export fails the gate instead of leaving an
# untested restore step behind.
_BACKUP_ARTEFACTS = (
    "database.sql",
    "backup-info.json",
    "checkpoints.json",
    "checkpoint_blobs.json",
    "checkpoint_writes.json",
    "credentials_references.json",
)

# The runtime app role whose posture the restore must leave correct.
_APP_ROLE = "farna_control_app"
# Password for the scratch app role (matches _ROLE_DDL below). Only ever set on
# a throwaway server the role guard has approved; not a real secret.
_APP_ROLE_PASSWORD = "apppass"

# Database-name suffixes that identify a provably scratch database. The role
# reset below is cluster-scoped, so a name alone is not proof — the guard pairs
# this with a loopback/private host requirement (and --allow-role-reset for
# everything else).
_SCRATCH_DB_SUFFIXES = ("_test", "_tests", "_src", "_restored", "_backup_src", "_scratch", "_gate")

# Migrations 0036/0037/0066/0067 SET ROLE farna_control_migrate and re-own tables to
# it, and the reconciliation chain grants EXECUTE to farna_control_app /
# farna_control_breakglass, so all three must exist before `alembic upgrade heads`.
# Mirrors backend/tests/integration/conftest.py.
_ROLE_DDL = (
    'DROP ROLE IF EXISTS "farna_control_migrate"',
    'DROP ROLE IF EXISTS "farna_control_breakglass"',
    'DROP ROLE IF EXISTS "farna_control_app"',
    "CREATE ROLE farna_control_migrate NOSUPERUSER NOLOGIN BYPASSRLS",
    "CREATE ROLE farna_control_breakglass LOGIN BYPASSRLS PASSWORD 'bgpass'",
    (f"CREATE ROLE farna_control_app NOSUPERUSER NOBYPASSRLS LOGIN PASSWORD '{_APP_ROLE_PASSWORD}'"),
)


def _fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def _plain_url(url: str) -> str:
    """Strip an async/psycopg driver prefix for psycopg / pg_dump / psql."""
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


def _sqlalchemy_url(url: str) -> str:
    """Same server, declared with the sync psycopg driver for the ORM."""
    plain = _plain_url(url)
    return "postgresql+psycopg://" + plain[len("postgresql://") :]


def _maintenance_url(url: str) -> str:
    """Point the URL at the ``postgres`` maintenance database."""
    return urlunparse(urlparse(url)._replace(path="/postgres"))


def _with_db(url: str, name: str) -> str:
    return urlunparse(urlparse(url)._replace(path=f"/{name}"))


def _db_name(url: str) -> str:
    """The database name exactly as written in the URL ("" when absent)."""
    return urlparse(url).path.lstrip("/").split("/")[0].split("?")[0]


def _base_db_name(url: str) -> str:
    return _db_name(url) or "farna_control_test"


def _url_role(url: str) -> str:
    """The role (URL username) of a Postgres URL, or "" when it has none."""
    return unquote(urlparse(url).username or "")


def _app_role_url(admin_url: str) -> str:
    """The least-privilege application role's URL on the same host as *admin_url*.

    The restore's posture step resolves the APPLICATION role from
    ``--app-db-url`` (else ``$DATABASE_URL``) - never from the admin connection
    it writes through, which is legitimately a different, privileged role. The
    gate passes this URL explicitly so the posture leg always exercises the
    production-shaped least-privilege role, even if the ambient ``DATABASE_URL``
    is unset or names the wrong role.
    """
    parsed = urlparse(admin_url)
    netloc = f"{_APP_ROLE}:{_APP_ROLE_PASSWORD}@{parsed.hostname or ''}"
    if parsed.port is not None:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


# -- Step ledger ------------------------------------------------------------
#
# Every leg the gate claims to verify, in execution order. The gate's final
# success line is printed only when every one of these recorded COMPLETION: a
# leg that is skipped (a conditional branch, an early return, a future edit)
# leaves the ledger short and fails the gate, naming the legs that never ran.
# A gate that reports success while skipping its verification is worse than a
# failure, so a skipped leg must be loud.
_LEGS: tuple[tuple[str, str], ...] = (
    ("databases", "Resetting the scratch source/restored databases"),
    ("roles", "Provisioning the runtime roles the migration chain requires"),
    ("upgrade", "alembic upgrade heads from scratch"),
    ("seed", "Seeding representative data through the ORM"),
    ("checkpoints", "Creating the LangGraph checkpoint tables (as app startup does)"),
    ("backup", "Running 'farna-control backup'"),
    ("restore", "Running 'farna-control restore' into the empty database"),
    ("integrity", "Asserting data integrity and the runtime role posture after restore"),
    ("downgrade", "alembic downgrade -1 on the restored database"),
    ("re-upgrade", "alembic upgrade heads again"),
    ("forward-drift", "Restoring a pre-upgrade snapshot over a FORWARD-migrated schema (FAR-2763)"),
)


class _GateLedger:
    """Records which legs actually COMPLETED, so an unexecuted leg cannot pass.

    Every leg runs inside :meth:`leg`; the key is recorded only after the body
    returns, so a leg that raises is never counted either. :meth:`assert_all_ran`
    fails the gate (non-zero) and names every leg that never completed, which is
    what stops a future conditional skip from reporting success.
    """

    def __init__(self, legs: tuple[tuple[str, str], ...] = _LEGS) -> None:
        self._titles = dict(legs)
        self._order = tuple(key for key, _ in legs)
        self._completed: list[str] = []

    def __len__(self) -> int:
        return len(self._order)

    @contextlib.contextmanager
    def leg(self, key: str) -> Iterator[None]:
        """Run one leg, marking it complete only if its body returns."""
        if key not in self._titles:
            _fail(f"unknown gate leg {key!r} - it is not in the gate's leg ledger")
        index = self._order.index(key) + 1
        print(f"[{index}/{len(self)}] {self._titles[key]}")
        # Completion is recorded in ``finally`` so the ledger write cannot be
        # skipped, but only when the body returned normally: a leg whose body
        # raises must NOT be counted as verified.
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            if succeeded:
                if key in self._completed:
                    _fail(f"gate leg {key!r} completed twice - the step ledger is corrupted")
                self._completed.append(key)
                print(f"[{index}/{len(self)}] PASSED: {self._titles[key]}")

    def assert_all_ran(self) -> None:
        """Fail unless every expected leg completed."""
        missing = [key for key in self._order if key not in self._completed]
        if not missing:
            print(f"\nAll {len(self)} gate legs executed and passed.")
            return
        names = ", ".join(f"{self._order.index(key) + 1}/{len(self)} {key!r} ({self._titles[key]})" for key in missing)
        _fail(
            f"only {len(self._completed)}/{len(self)} gate legs executed - verification was SKIPPED for: {names}. "
            "A leg that does not run must fail the gate, never be counted as verified."
        )


# -- Role-reset guard -------------------------------------------------------


def _is_scratch_host(host: str) -> bool:
    """True only for a loopback or private-range address.

    A hostname that is not an IP literal (``db``, a service name, a managed
    host) is NOT provably scratch — it could be a shared server — so it is
    refused and the operator must pass ``--allow-role-reset`` deliberately.
    """
    if host == "localhost":
        return True
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def _assert_role_reset_allowed(database_url: str, allow_role_reset: bool) -> None:
    """Refuse a cluster-wide role reset against a server that may be shared.

    The gate runs ``DROP ROLE`` / ``CREATE ROLE`` for ``farna_control_app``,
    ``farna_control_migrate`` and ``farna_control_breakglass`` with fixed passwords. Roles are
    CLUSTER-scoped: on a shared server that rotates the credentials of every
    deployment living there. The reset is only allowed when the target is
    provably scratch (loopback/private host AND a scratch database-name suffix)
    or when the operator explicitly opts in.
    """
    if allow_role_reset:
        print("      --allow-role-reset: cluster-scoped role reset explicitly permitted")
        return
    parsed = urlparse(database_url)
    host = parsed.hostname or ""
    name = _db_name(database_url)
    if _is_scratch_host(host) and name.endswith(_SCRATCH_DB_SUFFIXES):
        print(f"      role reset allowed: scratch target {host or '?'}/{name}")
        return
    _fail(
        "refusing to reset CLUSTER-scoped roles against a target that is not provably scratch. "
        f"Host {host or '<unset>'} must be loopback/private and database name "
        f"{name or '<unset>'} must end in one of {_SCRATCH_DB_SUFFIXES}. "
        "Roles belong to the whole Postgres server, so this script's DROP/CREATE ROLE statements "
        "would rotate the role passwords of every deployment on a shared server. "
        "Point the gate at a dedicated throwaway server, or pass --allow-role-reset to accept that."
    )


# -- Postgres admin helpers -------------------------------------------------


def _drop_database(maintenance: str, name: str) -> None:
    with psycopg.connect(maintenance, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _create_database(maintenance: str, name: str) -> None:
    with psycopg.connect(maintenance, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')


def _provision_roles(maintenance: str) -> None:
    with psycopg.connect(maintenance, autocommit=True) as conn:
        for statement in _ROLE_DDL:
            conn.execute(statement)


# -- Alembic helpers --------------------------------------------------------


def _alembic_config() -> Config:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "src" / "farna" / "db" / "migrations"))
    # Alembic's fileConfig() would disable loggers for the rest of the process.
    config.config_file_name = None
    return config


def _head_revision() -> str:
    head = ScriptDirectory.from_config(_alembic_config()).get_current_head()
    if not head:
        _fail("the migration chain has no head revision")
    return str(head)


def _parent_revision(head: str) -> str:
    revision = ScriptDirectory.from_config(_alembic_config()).get_revision(head)
    if revision is None or revision.down_revision is None:
        _fail(f"head revision {head} has no parent, so `-1` cannot be proven")
    parent = revision.down_revision
    if isinstance(parent, tuple):
        _fail(f"head revision {head} has multiple parents, so `-1` is ambiguous")
    return str(parent)


def _run_alembic(database_url: str, direction: str, revision: str) -> None:
    """Run ``alembic upgrade``/``downgrade`` against one database URL.

    ``env.py`` re-reads ``DATABASE_ADMIN_URL`` / ``DATABASE_URL`` on every
    run, so both are pinned here for the duration of the invocation.

    ``env.py`` also short-circuits an UPGRADE when the database is already at
    head (the boot fast-path). That skip is only valid for upgrades: a
    downgrade must always run. The direction is therefore marked explicitly
    on ``config.cmd_opts`` - a shape ``env.py`` documents as supported - and
    the caller asserts the recorded revision actually moved, so a skipped
    downgrade is a red gate rather than a silent pass.
    """
    keys = ("DATABASE_ADMIN_URL", "DATABASE_URL")
    previous = {key: os.environ.get(key) for key in keys}
    os.environ["DATABASE_ADMIN_URL"] = database_url
    os.environ["DATABASE_URL"] = database_url
    try:
        config = _alembic_config()
        if direction == "downgrade":
            config.cmd_opts = SimpleNamespace(command="downgrade")
        run = alembic_command.upgrade if direction == "upgrade" else alembic_command.downgrade
        run(config, revision)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _current_revision(database_url: str) -> str:
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        row = cur.fetchone()
    if row is None:
        _fail("alembic_version is empty")
    return str(row[0])


# -- LangGraph checkpoint tables (created by app startup, not migrations) ---


def _create_checkpoint_tables(database_url: str) -> None:
    from farna.core.pipeline_engine.modulo_saver import ModuloPostgresSaver

    with psycopg.connect(database_url, autocommit=True) as conn:
        for statement in ModuloPostgresSaver.MIGRATIONS:
            conn.execute(statement)
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name = ANY(%s)",
            (list(_CHECKPOINT_TABLES),),
        )
        found = {row[0] for row in cur.fetchall()}
    missing = set(_CHECKPOINT_TABLES) - found
    if missing:
        _fail(f"checkpoint tables were not created: {sorted(missing)}")


_CHECKPOINT_NAMESPACE = ""
_SEED_CHECKPOINT_ID = "ckpt-far-19-gate"
_SEED_TASK_ID = "task-far-19-gate"


def _seed_checkpoint_rows(database_url: str, expected: dict[str, uuid.UUID]) -> None:
    """Insert one row into each checkpoint table.

    Without a row the JSON exports are ``[]``, the restore helpers run only
    their ``TRUNCATE``, and every checkpoint assertion passes vacuously — the
    export/restore path would be untested while the gate stayed green.
    """
    thread_id = _thread_id(expected)
    org_id = str(expected["org"])
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO checkpoints "
            "(organisation_id, thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
            "VALUES (%s, %s, %s, %s, NULL, 'json', %s::jsonb, %s::jsonb)",
            (
                org_id,
                thread_id,
                _CHECKPOINT_NAMESPACE,
                _SEED_CHECKPOINT_ID,
                json.dumps({"gate": "far-19", "step": 1}),
                json.dumps({"source": "far-19-gate"}),
            ),
        )
        conn.execute(
            "INSERT INTO checkpoint_blobs "
            "(organisation_id, thread_id, checkpoint_ns, channel, version, type, blob) "
            "VALUES (%s, %s, %s, %s, %s, 'json', %s)",
            (
                org_id,
                thread_id,
                _CHECKPOINT_NAMESPACE,
                "messages",
                "1",
                json.dumps({"gate": "far-19", "blob": True}).encode(),
            ),
        )
        conn.execute(
            "INSERT INTO checkpoint_writes "
            "(organisation_id, thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'json', %s)",
            (
                org_id,
                thread_id,
                _CHECKPOINT_NAMESPACE,
                _SEED_CHECKPOINT_ID,
                _SEED_TASK_ID,
                0,
                "messages",
                json.dumps({"gate": "far-19", "write": True}).encode(),
            ),
        )
    print(f"      seeded one row in each of {', '.join(_CHECKPOINT_TABLES)}")


def _thread_id(expected: dict[str, uuid.UUID]) -> str:
    """The seeded run's LangGraph thread, used as the checkpoint thread."""
    return f"thread-{expected['run']}"


def _assert_checkpoint_rows(database_url: str, expected: dict[str, uuid.UUID], stage: str) -> None:
    """Assert the three seeded checkpoint rows survived with their values."""
    thread_id = _thread_id(expected)
    org_id = str(expected["org"])
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT checkpoint->>'gate', metadata->>'source' FROM checkpoints "
            "WHERE organisation_id = %s AND thread_id = %s AND checkpoint_id = %s",
            (org_id, thread_id, _SEED_CHECKPOINT_ID),
        )
        checkpoint = cur.fetchone()
        cur.execute(
            "SELECT type, convert_from(blob, 'UTF8') FROM checkpoint_blobs "
            "WHERE organisation_id = %s AND thread_id = %s AND channel = %s",
            (org_id, thread_id, "messages"),
        )
        blob = cur.fetchone()
        cur.execute(
            "SELECT idx, convert_from(blob, 'UTF8') FROM checkpoint_writes "
            "WHERE organisation_id = %s AND thread_id = %s AND task_id = %s",
            (org_id, thread_id, _SEED_TASK_ID),
        )
        write = cur.fetchone()

    expected_blob = json.dumps({"gate": "far-19", "blob": True})
    expected_write = json.dumps({"gate": "far-19", "write": True})

    if checkpoint is None:
        _fail(f"{stage}: seeded checkpoint row {_SEED_CHECKPOINT_ID} is missing")
    if checkpoint[0] != "far-19" or checkpoint[1] != "far-19-gate":
        _fail(f"{stage}: checkpoint values changed to {checkpoint!r}")
    if blob is None:
        _fail(f"{stage}: seeded checkpoint_blobs row is missing")
    if blob[0] != "json" or blob[1] != expected_blob:
        _fail(f"{stage}: checkpoint_blobs values changed to {blob!r}")
    if write is None:
        _fail(f"{stage}: seeded checkpoint_writes row is missing")
    if write[0] != 0 or write[1] != expected_write:
        _fail(f"{stage}: checkpoint_writes values changed to {write!r}")
    print(f"      {stage}: checkpoint rows intact")


# -- Representative data ----------------------------------------------------


def _seed_data(database_url: str) -> dict[str, uuid.UUID]:
    """Insert an org + account + membership + pipeline + snapshot + run.

    Goes through the ORM models so the seed tracks the schema instead of
    re-typing a column list that a later migration would silently invalidate.
    """
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership
    from farna.db.models.organisation import Organisation
    from farna.db.models.pipeline import Pipeline
    from farna.db.models.pipeline_snapshot import PipelineSnapshot
    from farna.db.models.run import Run
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    ids = {key: uuid.uuid4() for key in ("org", "account", "membership", "pipeline", "snapshot", "run")}
    engine = create_engine(_sqlalchemy_url(database_url))
    try:
        with Session(engine) as session:
            session.add(
                Organisation(
                    id=ids["org"],
                    name="Backup Gate Org",
                    slug=f"backup-gate-{ids['org'].hex[:8]}",
                    settings_json={},
                    otel_config_json={},
                )
            )
            session.add(
                Account(
                    id=ids["account"],
                    email=f"backup-gate-{ids['account'].hex[:8]}@example.com",
                    display_name="Backup Gate Admin",
                    password_hash="!",  # restore fixture sentinel — not a credential
                    auth_provider="local",
                    active=True,
                )
            )
            session.flush()
            session.add(
                OrgMembership(
                    id=ids["membership"],
                    organisation_id=ids["org"],
                    account_id=ids["account"],
                    role="admin",
                )
            )
            session.add(
                Pipeline(
                    id=ids["pipeline"],
                    organisation_id=ids["org"],
                    name=_SEED_PIPELINE_NAME,
                    account_id=ids["account"],
                    graph_nodes_json=[],
                    run_context_defaults={},
                )
            )
            session.flush()
            session.add(
                PipelineSnapshot(
                    id=ids["snapshot"],
                    pipeline_id=ids["pipeline"],
                    organisation_id=ids["org"],
                    snapshot_version=1,
                    graph_json={},
                    connector_bindings_json=[],
                    schema_pins_json=[],
                    prompt_pins_json=[],
                    model_backend_pins_json=[],
                    config_json={},
                    run_context_defaults={},
                )
            )
            session.flush()
            session.add(
                Run(
                    id=ids["run"],
                    organisation_id=ids["org"],
                    pipeline_id=ids["pipeline"],
                    snapshot_id=ids["snapshot"],
                    trigger_type="manual",
                    status="complete",
                    run_number=1,
                    input_hash=hashlib.sha256(b"far-19-gate").hexdigest(),
                    langgraph_thread_id=f"thread-{ids['run']}",
                )
            )
            session.commit()
    finally:
        engine.dispose()
    return ids


def _assert_integrity(database_url: str, expected: dict[str, uuid.UUID], stage: str) -> None:
    """Assert the seeded rows survived intact, naming the stage on failure."""
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT name, organisation_id FROM pipelines WHERE id = %s",
            (str(expected["pipeline"]),),
        )
        pipeline = cur.fetchone()
        cur.execute(
            "SELECT status, run_number, organisation_id FROM runs WHERE id = %s",
            (str(expected["run"]),),
        )
        run = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*) FROM pipeline_snapshots WHERE id = %s",
            (str(expected["snapshot"]),),
        )
        snapshots = int(cur.fetchone()[0])
        cur.execute(
            "SELECT COUNT(*) FROM org_memberships WHERE id = %s",
            (str(expected["membership"]),),
        )
        memberships = int(cur.fetchone()[0])

    org_id = str(expected["org"])
    if pipeline is None:
        _fail(f"{stage}: pipeline {expected['pipeline']} is missing")
    if pipeline[0] != _SEED_PIPELINE_NAME:
        _fail(f"{stage}: pipeline name changed to {pipeline[0]!r}")
    if str(pipeline[1]) != org_id:
        _fail(f"{stage}: pipeline organisation changed to {pipeline[1]}")
    if snapshots != 1:
        _fail(f"{stage}: snapshot row missing (count={snapshots})")
    if memberships != 1:
        _fail(f"{stage}: membership row missing (count={memberships})")
    if run is None:
        _fail(f"{stage}: run {expected['run']} is missing")
    if run[0] != "complete" or run[1] != 1:
        _fail(f"{stage}: run status/run_number changed to {run[0]!r}/{run[1]!r}")
    if str(run[2]) != org_id:
        _fail(f"{stage}: run organisation changed to {run[2]}")
    print(f"      {stage}: seeded rows intact")


# -- The real CLI -----------------------------------------------------------


def _ensure_settings_env() -> None:
    """Supply the settings ``get_settings()`` validates when the CLI runs.

    The gate only ever touches scratch databases it created itself, so a
    missing ``SECRET_KEY`` / ``FERNET_KEY`` is filled with a throwaway value
    for this process. A real value already in the environment is never
    overridden, and nothing is persisted.
    """
    from cryptography.fernet import Fernet

    if not os.environ.get("SECRET_KEY"):
        os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
        print("      SECRET_KEY unset: using a throwaway value for this run")
    if not os.environ.get("FERNET_KEY"):
        os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
        print("      FERNET_KEY unset: using a throwaway value for this run")


def _invoke_cli(argv: list[str]) -> None:
    """Run the in-product CLI in-process, with ``backend/`` as the CWD.

    The product resolves its migration tree through ``backend/alembic.ini``,
    whose ``script_location`` is a CWD-relative path. Invoked from the
    repository root (where this gate runs), that lookup fails and every archive
    records ``schema_versions: ["unknown"]`` — which the restore's
    ``--verify-target-schema`` correctly refuses, so step 11 could never reach
    the replay. The packaged deployment runs the CLI from the backend directory,
    and so must the gate.
    """
    from click.testing import CliRunner
    from farna.cli.backup import cli

    previous_cwd = Path.cwd()
    os.chdir(BACKEND_DIR)
    try:
        result = CliRunner().invoke(cli, argv, catch_exceptions=False)
    finally:
        os.chdir(previous_cwd)
    if result.exit_code != 0:
        _fail(f"`modulo {argv[0]}` exited {result.exit_code}\n{result.output}")


def _assert_backup_artefacts(backup_dir: Path) -> None:
    """Assert the backup wrote every artefact and that the dump is non-empty.

    Existence alone is not enough for ``database.sql``: a zero-byte dump would
    restore nothing while every later assertion still passed against an empty
    database. A missing JSON export is equally fatal — the restore would skip
    that table with a warning and the integrity checks would never look at it.
    """
    missing = [name for name in _BACKUP_ARTEFACTS if not (backup_dir / name).is_file()]
    if missing:
        _fail(f"backup wrote no {', '.join(missing)} in {backup_dir}")
    for name in _BACKUP_ARTEFACTS:
        print(f"      {name}: {(backup_dir / name).stat().st_size} bytes")
    dump_size = (backup_dir / "database.sql").stat().st_size
    if dump_size <= 0:
        _fail(f"backup produced an empty database.sql in {backup_dir}")


# -- Forward drift (FAR-2763) -------------------------------------------------


def _add_forward_drift_object(database_url: str) -> None:
    """Add the object shape a LATER release's migration would have added.

    The migration chain is shipped and frozen, so the gate cannot invent an
    N+k migration. The shape that broke the replay is precise, though: a table
    whose foreign key targets the pre-existing ``organisations`` primary key,
    created AFTER the snapshot. The dump's ``--clean`` preamble then cannot
    drop ``organisations_pkey`` ("other objects depend on it") and the replay
    aborts — the exact FAR-2763 failure, for any upgrade, not just one pair.
    """
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            f"CREATE TABLE public.{_DRIFT_PROBE_TABLE} "
            "(id uuid PRIMARY KEY, organisation_id uuid NOT NULL REFERENCES public.organisations(id))"
        )
    print(f"      added public.{_DRIFT_PROBE_TABLE} with an FK to organisations_pkey (forward drift)")


def _mark_post_snapshot_row(database_url: str) -> None:
    """Change a seeded row AFTER the snapshot: the restore must undo it."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        updated = conn.execute(
            "UPDATE pipelines SET name = %s",
            (_POST_SNAPSHOT_PIPELINE_NAME,),
        ).rowcount
    if updated != 1:
        _fail(f"the post-snapshot marker update touched {updated} rows, expected 1")
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM pipelines")
        names = [row[0] for row in cur.fetchall()]
    if names != [_POST_SNAPSHOT_PIPELINE_NAME]:
        _fail(f"the post-snapshot marker did not take effect (pipelines.name = {names!r})")
    print(f"      renamed the seeded pipeline to {_POST_SNAPSHOT_PIPELINE_NAME!r} after the snapshot")


def _assert_forward_drift_reverted(database_url: str) -> None:
    """The drift object must be GONE — the restore returns the snapshot's state."""
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (f"public.{_DRIFT_PROBE_TABLE}",))
        probe = cur.fetchone()[0]
    if probe is not None:
        _fail(f"after forward-drift restore: public.{_DRIFT_PROBE_TABLE} survived the replay — the target did not return to the snapshot's state")
    print(f"      forward-drift object public.{_DRIFT_PROBE_TABLE} is gone")


def _restore_pre_upgrade_snapshot(database_url: str, app_url: str, drift_snapshot: Path) -> None:
    """Replay the earlier-revision snapshot over the forward-migrated database."""
    _invoke_cli(
        [
            "restore",
            str(drift_snapshot),
            "--db-url",
            database_url,
            # The application role the restore's posture step configures.
            "--app-db-url",
            app_url,
            "--yes",
            # The compose recovery's own identity guard: the target is AHEAD of
            # the snapshot, which must take the documented rollback branch
            # rather than being refused.
            "--verify-target-schema",
            # Keep the pre-restore safety dump (it protects a restore that
            # wipes a live database) but put it in the scratch directory.
            "--safety-dump-dir",
            str(drift_snapshot),
        ]
    )


# -- Restore posture --------------------------------------------------------


def _break_app_role_posture(database_url: str) -> None:
    """Give ``farna_control_app`` BYPASSRLS *before* the restore.

    Roles are CLUSTER-scoped and are not in the dump, so replaying the dump
    cannot restore them; the restore's own posture step is what re-applies
    them. Breaking the posture first is what stops the post-restore assertion
    from being vacuous: it can only pass if that step actually resets
    ``rolbypassrls``, rather than observing a value the provisioning step
    happened to leave correct.
    """
    from psycopg import sql

    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(sql.SQL("ALTER ROLE {} BYPASSRLS").format(sql.Identifier(_APP_ROLE)))
    print(f"      broke {_APP_ROLE}'s posture (BYPASSRLS) before the restore, so the check below can bite")


def _assert_restore_posture(database_url: str) -> None:
    """Observe ``farna_control_app``'s role posture and grants directly after restore.

    This asserts the END STATE the restore itself left behind, with no manual
    re-run of the posture path in between: ``farna-control restore`` resolves its
    application role from ``$DATABASE_URL`` and runs ``_ensure_restore_posture``
    (fatal on failure). Because the posture is deliberately broken before the
    restore, this can only pass if the restore's own step actually re-applied it.

    Checking the end state independently is still worth doing: a
    ``--clean --no-owner --no-acl`` dump strips every table ACL, so the grants
    below are re-created by the posture path and are the real signal.
    """
    from farna.db.bootstrap_role import ACCOUNTS_WRITABLE_COLUMNS

    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = %s", (_APP_ROLE,))
        role = cur.fetchone()
        cur.execute("SELECT rolbypassrls FROM pg_roles WHERE rolname = 'farna_control_system'")
        system_role = cur.fetchone()
        cur.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (_APP_ROLE,))
        schema_usage = cur.fetchone()[0]
        cur.execute(
            "SELECT has_table_privilege(%s, 'public.pipelines', 'SELECT'), "
            "has_table_privilege(%s, 'public.pipelines', 'INSERT'), "
            "has_table_privilege(%s, 'public.pipelines', 'UPDATE'), "
            "has_table_privilege(%s, 'public.pipelines', 'DELETE')",
            (_APP_ROLE, _APP_ROLE, _APP_ROLE, _APP_ROLE),
        )
        table_privileges = cur.fetchone()
        cur.execute(
            "SELECT grantee FROM information_schema.role_table_grants "
            "WHERE table_schema = 'public' AND table_name = 'accounts' "
            "AND privilege_type = 'UPDATE' AND grantee IN (%s, 'PUBLIC')",
            (_APP_ROLE,),
        )
        table_level_updates = sorted(row[0] for row in cur.fetchall())
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'accounts'"
        )
        account_columns = {row[0] for row in cur.fetchall()}
        granted_updates: set[str] = set()
        for column in sorted(account_columns):
            cur.execute(
                "SELECT has_column_privilege(%s, 'public.accounts', %s, 'UPDATE')",
                (_APP_ROLE, column),
            )
            if cur.fetchone()[0]:
                granted_updates.add(column)
        cur.execute(
            "SELECT b.rolname FROM pg_auth_members m "
            "JOIN pg_roles a ON a.oid = m.member JOIN pg_roles b ON b.oid = m.roleid "
            "WHERE a.rolname = %s AND b.rolname IN ('farna_control_migrate', 'farna_control_breakglass')",
            (_APP_ROLE,),
        )
        memberships = sorted(row[0] for row in cur.fetchall())

    if role is None:
        _fail(f"after restore: runtime role {_APP_ROLE} does not exist")
    if role[0]:
        _fail(f"after restore: {_APP_ROLE} is a SUPERUSER")
    if role[1]:
        _fail(f"after restore: {_APP_ROLE} has BYPASSRLS - tenant isolation relies on RLS policies")
    if system_role is None or not system_role[0]:
        _fail("after restore: farna_control_system is missing or lacks BYPASSRLS - system crons would see zero rows")
    if not schema_usage:
        _fail(f"after restore: {_APP_ROLE} has no USAGE on schema public")
    if not all(table_privileges):
        _fail(
            f"after restore: {_APP_ROLE} is missing DML grants on public.pipelines "
            f"(SELECT/INSERT/UPDATE/DELETE = {table_privileges})"
        )
    if table_level_updates:
        _fail(f"after restore: accounts has a table-level UPDATE grant for {table_level_updates}")
    expected_updates = set(ACCOUNTS_WRITABLE_COLUMNS) & account_columns
    if granted_updates != expected_updates:
        _fail(
            "after restore: accounts UPDATE grant drift "
            f"(granted={sorted(granted_updates)} allow_list={sorted(expected_updates)})"
        )
    if memberships:
        _fail(f"after restore: {_APP_ROLE} is a member of {memberships}")
    print(f"      after restore: {_APP_ROLE} posture and grants intact")


# -- Gate -------------------------------------------------------------------


def _check_client_tools() -> None:
    # The client major must MATCH the server major (pg_dump refuses a server
    # newer than itself), so the install hint names the major as a placeholder
    # the operator fills from the target server rather than pinning 16.
    for tool in ("pg_dump", "psql"):
        if shutil.which(tool) is None:
            _fail(f"'{tool}' is not on PATH - install the Postgres client tools for the target server's major (postgresql-client-<major>)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify_backup_restore.py",
        description=(
            "Prove the farna-control backup/restore CLI and the Alembic upgrade/downgrade path against a real Postgres."
        ),
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", ""),
        help="base Postgres URL of the server to test against (default: $DATABASE_URL)",
    )
    parser.add_argument(
        "--keep-databases",
        action="store_true",
        help="leave the scratch databases and backup artefacts behind for inspection",
    )
    parser.add_argument(
        "--allow-role-reset",
        action="store_true",
        help=(
            "permit the CLUSTER-scoped DROP/CREATE ROLE reset on a server that is not provably scratch. "
            "Roles belong to the whole Postgres server, so this rotates the role passwords of every "
            "deployment on a shared server. Only use against a dedicated throwaway server."
        ),
    )
    args = parser.parse_args(argv)

    if not args.database_url:
        _fail("--database-url (or $DATABASE_URL) is required")
    _check_client_tools()

    database_url = _plain_url(args.database_url)
    # Before ANY connection: the gate resets cluster-scoped roles in step 2.
    _assert_role_reset_allowed(database_url, args.allow_role_reset)
    maintenance = _maintenance_url(database_url)
    base_name = _base_db_name(database_url)
    source_name = f"{base_name}_backup_src"
    restored_name = f"{base_name}_restored"
    source_url = _with_db(database_url, source_name)
    restored_url = _with_db(database_url, restored_name)
    head = _head_revision()
    parent = _parent_revision(head)

    # FAR-2799: the restore's posture leg must be pointed at the LEAST-PRIVILEGE
    # application role, never at the privileged admin connection the gate
    # writes through. Pass it explicitly rather than trusting the ambient
    # DATABASE_URL alone, and refuse a configuration that collapses the two
    # roles - that wiring is the defect this gate exists to catch (the posture
    # path then "configures" the superuser as the app role).
    app_url = _app_role_url(database_url)
    if _url_role(database_url) == _APP_ROLE:
        _fail(
            f"--database-url resolves to the application role {_APP_ROLE!r}; the gate needs a privileged admin connection "
            "there and a separate least-privilege application role for the restore's posture step."
        )

    print("=== FAR-19 backup / restore + upgrade gate ===")
    print(f"server: {database_url.split('@')[-1]}")
    print(f"admin role: {_url_role(database_url)} / application role: {_url_role(app_url)}")
    print(f"head revision: {head}\n")

    ledger = _GateLedger()

    with ledger.leg("databases"):
        print(f"      '{source_name}' / '{restored_name}'")
        _drop_database(maintenance, source_name)
        _drop_database(maintenance, restored_name)
        _create_database(maintenance, source_name)
        _create_database(maintenance, restored_name)

    with ledger.leg("roles"):
        _provision_roles(maintenance)

    with ledger.leg("upgrade"):
        print(f"      on '{source_name}'")
        _run_alembic(source_url, "upgrade", "heads")
        current = _current_revision(source_url)
        if current != head:
            _fail(f"upgrade heads left the database at {current}, expected {head}")
        print(f"      at head: {current}")

    with ledger.leg("seed"):
        expected = _seed_data(source_url)
    print(f"      pipeline {expected['pipeline']} / run {expected['run']}")

    with ledger.leg("checkpoints"):
        _create_checkpoint_tables(source_url)
        _seed_checkpoint_rows(source_url, expected)
        _assert_checkpoint_rows(source_url, expected, "after seeding")

    backup_dir = Path(tempfile.mkdtemp(prefix="modulo-dr-gate-"))
    with ledger.leg("backup"):
        print(f"      on '{source_name}'")
        _ensure_settings_env()
        _invoke_cli(["backup", "--db-url", source_url, "--output-dir", str(backup_dir)])
        _assert_backup_artefacts(backup_dir)

    with ledger.leg("restore"):
        print(f"      into empty database '{restored_name}'")
        # Roles are cluster-scoped and absent from the dump, so break
        # farna_control_app's posture here: the integrity leg's assertion must prove
        # the restore's own posture path repairs it.
        _break_app_role_posture(database_url)
        # The target is a scratch database created empty moments ago, so the
        # pre-restore safety dump protects nothing and would litter the checkout
        # with `pre-restore-dump-*` directories on every run.
        _invoke_cli(
            [
                "restore",
                str(backup_dir),
                "--db-url",
                restored_url,
                # The application role the restore's posture step configures.
                "--app-db-url",
                app_url,
                "--yes",
                "--no-safety-dump",
            ]
        )

    with ledger.leg("integrity"):
        _assert_integrity(restored_url, expected, "after restore")
        _assert_checkpoint_rows(restored_url, expected, "after restore")
        # The restore applies the posture itself, and its posture step fails the
        # restore outright on error. Assert the end state it left, with no
        # manual re-run in between, so a regression in that step is caught here
        # rather than masked.
        _assert_restore_posture(restored_url)

    with ledger.leg("downgrade"):
        print(f"      on the restored database (expect {parent})")
        _run_alembic(restored_url, "downgrade", "-1")
        downgraded = _current_revision(restored_url)
        if downgraded == head:
            _fail(f"downgrade -1 left the database at head ({head}) - the downgrade was skipped")
        if downgraded != parent:
            _fail(f"downgrade -1 landed on {downgraded}, expected {parent}")
        print(f"      now at: {downgraded}")
        _assert_integrity(restored_url, expected, "after downgrade")
        _assert_checkpoint_rows(restored_url, expected, "after downgrade")

    with ledger.leg("re-upgrade"):
        _run_alembic(restored_url, "upgrade", "heads")
        upgraded = _current_revision(restored_url)
        if upgraded != head:
            _fail(f"re-upgrade landed on {upgraded}, expected {head}")
        print(f"      now at: {upgraded}")
        _assert_integrity(restored_url, expected, "after downgrade/upgrade")
        _assert_checkpoint_rows(restored_url, expected, "after downgrade/upgrade")

    drift_snapshot = Path(tempfile.mkdtemp(prefix="farna-dr-gate-upgrade-"))
    try:
        with ledger.leg("forward-drift"):
            # An upgrade snapshots the database BEFORE it migrates, so the
            # snapshot must genuinely be behind the schema the restore replays
            # over: step back one revision, snapshot, then migrate forward again.
            _run_alembic(source_url, "downgrade", "-1")
            snapshot_revision = _current_revision(source_url)
            if snapshot_revision != parent:
                _fail(f"the pre-upgrade snapshot would be taken at {snapshot_revision}, expected {parent}")
            _invoke_cli(["backup", "--db-url", source_url, "--output-dir", str(drift_snapshot)])
            _assert_backup_artefacts(drift_snapshot)
            _run_alembic(source_url, "upgrade", "heads")
            if _current_revision(source_url) != head:
                _fail("the source database did not return to head before the forward-drift restore")
            _add_forward_drift_object(source_url)
            _mark_post_snapshot_row(source_url)

            _restore_pre_upgrade_snapshot(source_url, app_url, drift_snapshot)

            restored_to = _current_revision(source_url)
            if restored_to != parent:
                _fail(f"the forward-drift restore left the database at {restored_to}, expected the snapshot's {parent}")
            _assert_integrity(source_url, expected, "after forward-drift restore")
            _assert_checkpoint_rows(source_url, expected, "after forward-drift restore")
            _assert_forward_drift_reverted(source_url)
            if not list(drift_snapshot.glob(_SAFETY_DUMP_GLOB)):
                _fail("the forward-drift restore took no pre-restore safety dump of the database it overwrote")
            print("      pre-restore safety dump written; the snapshot replayed over the later schema")
    finally:
        shutil.rmtree(drift_snapshot, ignore_errors=True)

    # A leg that never ran must fail the gate, never be counted as verified.
    ledger.assert_all_ran()

    if not args.keep_databases:
        _drop_database(maintenance, source_name)
        _drop_database(maintenance, restored_name)
        shutil.rmtree(backup_dir, ignore_errors=True)
        print("\nScratch databases and backup artefacts removed.")
    else:
        print(f"\nKept for inspection: databases {source_name}, {restored_name}; backup artefacts in {backup_dir}.")

    print("\nGATE PASSED: pg_dump backup -> restore -> alembic downgrade -> upgrade round-trip verified,")
    print("plus the FAR-2763 pre-upgrade snapshot restored over a forward-migrated database.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
