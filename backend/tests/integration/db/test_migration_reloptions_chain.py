"""Regression guard: the full migration chain keeps the per-table autovacuum
reloptions on ``runs``, ``checkpoints`` and ``checkpoint_writes`` (FAR-1444).

FAR-1445 owns live-drift detection (an out-of-band reloption changed on a
running database). This module is the complementary chain-level guard: it
proves that a database built from this repo ends up with the expected tuning,
and that the assertion discriminates when the tuning is removed or overridden.

The tuning has two owners, and a real boot runs both in order:

* ``runs`` is tuned by the Alembic baseline migration
  (``0350_baseline_schema``'s ``CREATE TABLE public.runs ... WITH (...)``);
* ``checkpoints`` and ``checkpoint_writes`` are runtime-created and tuned by
  ``ModuloPostgresSaver.setup()`` (``CHECKPOINT_AUTOVACUUM_TUNING``), which
  runs in the application lifespan AFTER ``alembic upgrade heads``.

Neither owner names any other table, so the three tables above are the whole
expected set; the tests also assert that no other public table carries an
``autovacuum_*`` reloption.

Every test builds its own throwaway database on the session Postgres 16
testcontainer (mirroring ``test_entrypoint_fresh_database.py``) so it never
depends on schema state other tests share. The negative controls copy the
shipped migration tree to ``tmp_path`` before mutating the copy, leaving the
shipped migrations byte-identical.
"""

from __future__ import annotations

import asyncio
import selectors
import shutil
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

from farna.core.pipeline_engine.modulo_saver import ModuloPostgresSaver

pytestmark = [pytest.mark.integration]

BACKEND_ROOT = Path(__file__).resolve().parents[3]  # backend/
MIGRATIONS_DIR = BACKEND_ROOT / "src" / "farna" / "db" / "migrations"

#: The exact reloption set the full chain must leave on each tuned table.
#:
#: ``runs`` comes from ``0350_baseline_schema`` (autovacuum enabled plus the
#: tighter 0.05/0.02 gates). ``checkpoints`` / ``checkpoint_writes`` come from
#: ``ModuloPostgresSaver.setup()`` (0.02/0.01 gates plus the 10000 cost limit
#: against the default 2 ms delay). ``autovacuum_vacuum_cost_delay`` is
#: deliberately absent: it already defaults to 2 ms, and a per-table pin would
#: silently override an operator who raised the delay globally to protect
#: their own I/O budget. No other table is named by either tuning source.
_EXPECTED_RELOPTIONS: dict[str, dict[str, str]] = {
    "runs": {
        "autovacuum_enabled": "true",
        "autovacuum_vacuum_scale_factor": "0.05",
        "autovacuum_analyze_scale_factor": "0.02",
    },
    "checkpoints": {
        "autovacuum_vacuum_scale_factor": "0.02",
        "autovacuum_analyze_scale_factor": "0.01",
        "autovacuum_vacuum_cost_limit": "10000",
    },
    "checkpoint_writes": {
        "autovacuum_vacuum_scale_factor": "0.02",
        "autovacuum_analyze_scale_factor": "0.01",
        "autovacuum_vacuum_cost_limit": "10000",
    },
}

#: Exact clause the baseline migration places after ``CREATE TABLE public.runs``.
_RUNS_WITH_CLAUSE = "\nWITH (autovacuum_enabled='true', autovacuum_vacuum_scale_factor='0.05', autovacuum_analyze_scale_factor='0.02');"

_OVERRIDE_REVISION = "9999_far1444_override_runs_reloptions"

_OVERRIDE_MIGRATION_TEMPLATE = '''"""Negative-control revision: overrides the runs tuning on top of the real chain."""

from alembic import op

revision = "9999_far1444_override_runs_reloptions"
down_revision = "__DOWN_REVISION__"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        'ALTER TABLE public."runs" SET ('
        "autovacuum_enabled = false, "
        "autovacuum_vacuum_scale_factor = 0.2, "
        "autovacuum_analyze_scale_factor = 0.1)"
    )


def downgrade() -> None:
    pass
'''

_FERNET_KEY = Fernet.generate_key().decode()

_saver_loop: asyncio.AbstractEventLoop | None = None


@dataclass(frozen=True)
class _Database:
    """One throwaway database on the shared Postgres 16 testcontainer."""

    name: str
    #: Plain ``postgresql://`` URL for psycopg assertions and the saver connection string.
    sync_url: str
    #: The asyncpg URL handed to alembic (the app's DATABASE_URL shape).
    migration_url: str


def _run_saver(coro: Any) -> Any:
    """Run a psycopg-backed saver coroutine on a dedicated SelectorEventLoop."""
    global _saver_loop
    if _saver_loop is None or _saver_loop.is_closed():
        _saver_loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        threading.Thread(target=_saver_loop.run_forever, name="far1444-saver-loop", daemon=True).start()
    future = asyncio.run_coroutine_threadsafe(coro, _saver_loop)
    return future.result(timeout=180)


def _alembic_config(script_location: Path) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(script_location))
    config.config_file_name = None
    return config


def _head_revision(script_location: Path = MIGRATIONS_DIR) -> str:
    head = ScriptDirectory.from_config(_alembic_config(script_location)).get_current_head()
    assert head is not None, "the migration chain has no head revision"
    return head


@contextmanager
def _throwaway_database(postgres: PostgresContainer, suffix: str) -> Iterator[_Database]:
    """Create an empty private database and drop it again, whatever happens."""
    admin_url = postgres.get_connection_url(driver=None)
    name = f"far1444_{suffix}_{uuid.uuid4().hex[:10]}"
    base = make_url(admin_url).set(database=name)
    database = _Database(
        name=name,
        sync_url=base.render_as_string(hide_password=False),
        migration_url=base.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False),
    )
    try:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{name}"')
        yield database
    finally:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _upgrade(database: _Database, *, script_location: Path = MIGRATIONS_DIR) -> None:
    """Run the real alembic chain to head against the throwaway database."""
    config = _alembic_config(script_location)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("DATABASE_URL", database.migration_url)
        monkeypatch.setenv("DATABASE_ADMIN_URL", database.migration_url)
        command.upgrade(config, "heads")


def _current_revision(sync_url: str) -> str:
    with psycopg.connect(sync_url) as connection:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None, "alembic_version has no row after the chain ran"
    return str(row[0])


def _run_saver_setup(sync_url: str) -> None:
    """Run the REAL boot-time checkpointer setup (the fresh-install path)."""

    async def _setup() -> None:
        async with ModuloPostgresSaver.from_conn_string(
            sync_url,
            organisation_id=uuid.uuid4(),
            fernet_key=_FERNET_KEY,
        ) as saver:
            await saver.setup()

    _run_saver(_setup())


def _reloptions(sync_url: str, table: str) -> dict[str, str]:
    """``pg_class.reloptions`` for ``public.<table>`` as ``{key: value}``."""
    with psycopg.connect(sync_url) as connection:
        row = connection.execute(
            "SELECT reloptions FROM pg_class WHERE oid = to_regclass(%s)",
            (f"public.{table}",),
        ).fetchone()
    assert row is not None, f"public.{table} does not exist"
    options = row[0]
    if options is None:
        return {}
    parsed: dict[str, str] = {}
    for entry in options:
        key, separator, value = entry.partition("=")
        if separator:
            parsed[key] = value
    return parsed


def _assert_table_reloptions(sync_url: str, table: str) -> None:
    """``table`` must carry exactly the expected reloption set and values."""
    expected = _EXPECTED_RELOPTIONS[table]
    actual = _reloptions(sync_url, table)
    assert set(actual) == set(expected), f"{table} reloption keys drifted: expected {sorted(expected)!r}, got {sorted(actual)!r}"
    for key, want in expected.items():
        assert actual[key] == want, f"{table}.{key}: expected {want!r}, got {actual[key]!r} (all reloptions: {actual!r})"


def _tuned_tables(sync_url: str) -> set[str]:
    """Public tables currently carrying any ``autovacuum_*`` reloption."""
    with psycopg.connect(sync_url) as connection:
        rows = connection.execute("SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.reloptions IS NOT NULL").fetchall()
    tuned: set[str] = set()
    for relname, options in rows:
        if any(entry.split("=", 1)[0].startswith("autovacuum_") for entry in options):
            tuned.add(str(relname))
    return tuned


def _copy_migrations(tmp_path: Path) -> Path:
    """A disposable copy of the shipped migration tree for negative controls."""
    destination = tmp_path / "migrations"
    shutil.copytree(
        MIGRATIONS_DIR,
        destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return destination


def _strip_runs_tuning(script_location: Path) -> None:
    """Remove the baseline migration's ``runs`` tuning clause from the copy."""
    baseline = script_location / "versions" / "0350_baseline_schema.py"
    source = baseline.read_text(encoding="utf-8")
    assert source.count(_RUNS_WITH_CLAUSE) == 1, f"expected exactly one runs tuning clause in {baseline}"
    baseline.write_text(source.replace(_RUNS_WITH_CLAUSE, ";"), encoding="utf-8")
    assert _RUNS_WITH_CLAUSE not in baseline.read_text(encoding="utf-8")


def _add_runs_override_migration(script_location: Path) -> None:
    """Append a future migration on top of head that overrides the runs tuning."""
    head = _head_revision(script_location)
    override = script_location / "versions" / f"{_OVERRIDE_REVISION}.py"
    content = _OVERRIDE_MIGRATION_TEMPLATE.replace("__DOWN_REVISION__", head)
    override.write_text(content, encoding="utf-8")


def test_full_chain_lands_expected_reloptions(postgres_container: PostgresContainer) -> None:
    """A fresh database built by the full chain + boot setup carries the expected reloptions."""
    with _throwaway_database(postgres_container, "chain") as database:
        _upgrade(database)
        assert _current_revision(database.sync_url) == _head_revision()

        # `runs` is migration-owned: the chain alone must land its tuning, and
        # the chain names no other table.
        _assert_table_reloptions(database.sync_url, "runs")
        assert _tuned_tables(database.sync_url) == {"runs"}

        # The checkpoint tables are runtime-created; the real setup() is the
        # fresh-install path that lands their tuning.
        _run_saver_setup(database.sync_url)
        for table in _EXPECTED_RELOPTIONS:
            _assert_table_reloptions(database.sync_url, table)
        assert _tuned_tables(database.sync_url) == set(_EXPECTED_RELOPTIONS)


def test_chain_with_runs_tuning_removed_fails_the_guard(
    postgres_container: PostgresContainer,
    tmp_path: Path,
) -> None:
    """Negative control: removing the runs tuning clause from the chain fails the assertion."""
    script_location = _copy_migrations(tmp_path)
    _strip_runs_tuning(script_location)

    with _throwaway_database(postgres_container, "removed") as database:
        _upgrade(database, script_location=script_location)
        _run_saver_setup(database.sync_url)

        # Control: the runtime-owned tuning still lands, so the failure is
        # specifically the removed migration clause.
        for table in ("checkpoints", "checkpoint_writes"):
            _assert_table_reloptions(database.sync_url, table)

        with pytest.raises(AssertionError, match=r"runs reloption keys drifted"):
            _assert_table_reloptions(database.sync_url, "runs")


def test_future_migration_overriding_runs_tuning_fails_the_guard(
    postgres_container: PostgresContainer,
    tmp_path: Path,
) -> None:
    """Negative control: a migration that overrides the runs tuning fails the assertion."""
    script_location = _copy_migrations(tmp_path)
    _add_runs_override_migration(script_location)

    with _throwaway_database(postgres_container, "override") as database:
        _upgrade(database, script_location=script_location)
        _run_saver_setup(database.sync_url)

        assert _current_revision(database.sync_url) == _OVERRIDE_REVISION
        assert _reloptions(database.sync_url, "runs").get("autovacuum_enabled") == "false"

        # Control: the runtime-owned tuning still lands, so the failure is
        # specifically the overridden runs tuning.
        for table in ("checkpoints", "checkpoint_writes"):
            _assert_table_reloptions(database.sync_url, table)

        with pytest.raises(AssertionError, match=r"runs\.autovacuum_enabled"):
            _assert_table_reloptions(database.sync_url, "runs")
