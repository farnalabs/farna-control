"""ADR 070 Phase 1B PR1 - owner_unresolved child backfill on real Postgres.

Proves, against a real database and the REAL Alembic chain:

* 0407 adds a nullable boolean ``owner_unresolved`` to ``run_attempts``,
  ``run_node_outputs`` and ``run_evidence``;
* the backfill marks only children of legacy-unowned parent runs
  (``runs.owner_unresolved = TRUE``): children of a run whose parent has a team
  are untouched, and children of a proven org-level run stay NULL;
* a second backfill run changes nothing (idempotent);
* the downgrade drops the three columns.

The fixture applies the chain to ``0406_break_glass_function_ownership`` (the
state a real install is in immediately before this change), seeds legacy,
team-owned and org-level parent runs plus children of each, then upgrades to
0407.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from testcontainers.community.postgres import PostgresContainer

pytestmark = [pytest.mark.integration]

BACKEND_ROOT = Path(__file__).parents[3]
_PRE_CHANGE = "0406_break_glass_function_ownership"
_HEAD = "0407_runs_family_child_owner_unresolved"
_CHILD_TABLES = ("run_attempts", "run_evidence", "run_node_outputs")
_MIGRATION_PATH = BACKEND_ROOT / "src" / "farna" / "db" / "migrations" / "versions" / "0407_runs_family_child_owner_unresolved.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0407_runs_family_child_owner_unresolved", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alembic_config(db_url: str) -> Config:
    config = Config(BACKEND_ROOT / "alembic.ini")
    config.set_main_option("sqlalchemy.url", db_url)
    config.set_main_option("script_location", str(BACKEND_ROOT / "src" / "farna" / "db" / "migrations"))
    config.config_file_name = None
    return config


def _sync_url(asyncpg_url: str) -> str:
    from farna.db.migrations import env as migration_env

    return migration_env._to_sync_url(asyncpg_url)


def _with_credentials(database_url: str, user: str, password: str) -> str:
    prefix, _, rest = database_url.partition("://")
    host_part, _, db = rest.partition("/")
    host = host_part.split("@")[-1]
    return f"{prefix}://{quote(user)}:{quote(password)}@{host}/{db}"


@pytest.fixture
def pre_change_db(monkeypatch: pytest.MonkeyPatch):
    """A real Postgres migrated to 0405. Yields the superuser sync URL and config."""
    pg = PostgresContainer("postgres:16-alpine")
    pg.start()
    raw = pg.get_connection_url().replace("postgresql://", "postgresql+asyncpg://", 1).replace("psycopg2", "asyncpg")

    engine = sa.create_engine(_sync_url(raw))
    with engine.connect() as conn:
        conn.execute(sa.text('DROP ROLE IF EXISTS "farna_control_migrate"'))
        conn.execute(sa.text('DROP ROLE IF EXISTS "farna_control_breakglass"'))
        conn.execute(sa.text('DROP ROLE IF EXISTS "farna_control_app"'))
        conn.execute(sa.text("CREATE ROLE farna_control_migrate NOSUPERUSER NOLOGIN BYPASSRLS"))
        conn.execute(sa.text("CREATE ROLE farna_control_breakglass LOGIN BYPASSRLS PASSWORD 'bgpass'"))
        conn.execute(sa.text("CREATE ROLE farna_control_app NOSUPERUSER NOBYPASSRLS LOGIN PASSWORD 'apppass'"))
        conn.commit()
    engine.dispose()

    app_url = _with_credentials(raw, "farna_control_app", "apppass")
    bg_url = _with_credentials(raw, "farna_control_breakglass", "bgpass")
    config = _alembic_config(raw)
    with monkeypatch.context() as m:
        m.setenv("DATABASE_URL", raw)
        m.setenv("DATABASE_ADMIN_URL", raw)
        m.setenv("FARNA_CONTROL_BREAK_GLASS_DATABASE_URL", bg_url)
        from farna.db.bootstrap_role import bootstrap_roles

        asyncio.run(bootstrap_roles(raw, app_url))
        command.upgrade(config, _PRE_CHANGE)
        yield _sync_url(raw), config
    pg.stop()


def _column_names(engine: sa.Engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {
            row[0]
            for row in conn.execute(
                sa.text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"),
                {"t": table},
            )
        }


_MARKER_SQL = {
    "run_attempts": sa.text("SELECT owner_unresolved FROM public.run_attempts WHERE run_id = :run"),
    "run_evidence": sa.text("SELECT owner_unresolved FROM public.run_evidence WHERE run_id = :run"),
    "run_node_outputs": sa.text("SELECT owner_unresolved FROM public.run_node_outputs WHERE run_id = :run"),
}


def _markers(engine: sa.Engine, table: str, run_id: uuid.UUID) -> set[object]:
    with engine.connect() as conn:
        rows = conn.execute(_MARKER_SQL[table], {"run": run_id}).fetchall()
    return {row[0] for row in rows}


class Seed:
    def __init__(self) -> None:
        self.org = uuid.uuid4()
        self.account = uuid.uuid4()
        self.team = uuid.uuid4()
        self.pipeline = uuid.uuid4()
        self.snapshot = uuid.uuid4()
        self.legacy_run = uuid.uuid4()
        self.team_run = uuid.uuid4()
        self.org_level_run = uuid.uuid4()


def _seed(engine: sa.Engine) -> Seed:
    seed = Seed()
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, 'Owner Org', 'owner-org', '{}'::jsonb)"), {"id": seed.org})
        conn.execute(sa.text("INSERT INTO accounts (id, email, display_name) VALUES (:id, 'owner@example.com', 'Owner')"), {"id": seed.account})
        conn.execute(
            sa.text("INSERT INTO teams (id, name, account_id, organisation_id, notification_endpoints, settings) VALUES (:id, 'Team A', :acct, :org, '[]'::jsonb, '{}'::jsonb)"),
            {"id": seed.team, "acct": seed.account, "org": seed.org},
        )
        conn.execute(
            sa.text("INSERT INTO pipelines (id, name, account_id, organisation_id, owner_team_id, visibility) VALUES (:id, 'owner-pipeline', :acct, :org, :team, 'org')"),
            {"id": seed.pipeline, "acct": seed.account, "org": seed.org, "team": seed.team},
        )
        conn.execute(
            sa.text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, snapshot_version, organisation_id, graph_json, "
                "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                "run_context_defaults) VALUES "
                "(:id, :pid, 1, :org, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb)"
            ),
            {"id": seed.snapshot, "pid": seed.pipeline, "org": seed.org},
        )

        def add_run(run_id: uuid.UUID, number: int, owner_team_id: uuid.UUID | None, owner_unresolved: bool | None) -> None:
            conn.execute(
                sa.text("INSERT INTO runs (id, pipeline_id, snapshot_id, trigger_type, status, run_number, input_hash, langgraph_thread_id, organisation_id, owner_team_id, owner_unresolved) VALUES (:id, :pid, :sid, 'manual', 'complete', :number, :hash, :thread, :org, :owner, :unresolved)"),
                {
                    "id": run_id,
                    "pid": seed.pipeline,
                    "sid": seed.snapshot,
                    "number": number,
                    "hash": "0" * 64,
                    "thread": f"thread-{run_id}",
                    "org": seed.org,
                    "owner": owner_team_id,
                    "unresolved": owner_unresolved,
                },
            )

        add_run(seed.legacy_run, 1, None, True)
        add_run(seed.team_run, 2, seed.team, None)
        add_run(seed.org_level_run, 3, None, None)

        for run_id in (seed.legacy_run, seed.team_run, seed.org_level_run):
            conn.execute(
                sa.text("INSERT INTO run_attempts (id, organisation_id, run_id, attempt_index) VALUES (:id, :org, :run, 0)"),
                {"id": uuid.uuid4(), "org": seed.org, "run": run_id},
            )
            conn.execute(
                sa.text("INSERT INTO run_node_outputs (run_id, node_id, attempt_key, organisation_id) VALUES (:run, 'node-1', '__final__', :org)"),
                {"run": run_id, "org": seed.org},
            )
            conn.execute(
                sa.text("INSERT INTO run_evidence (run_id, node_id, organisation_id, evidence_state) VALUES (:run, :node, :org, 'has_work')"),
                {"run": run_id, "node": uuid.uuid4(), "org": seed.org},
            )
    return seed


def test_0407_backfills_legacy_children_and_downgrades_cleanly(pre_change_db) -> None:
    sync_url, config = pre_change_db
    engine = sa.create_engine(sync_url)
    try:
        seed = _seed(engine)
        for table in _CHILD_TABLES:
            assert "owner_unresolved" not in _column_names(engine, table), table

        command.upgrade(config, _HEAD)
        engine.dispose()
        engine = sa.create_engine(sync_url)

        for table in _CHILD_TABLES:
            assert "owner_unresolved" in _column_names(engine, table), table
            # Legacy parent's child is marked TRUE.
            assert _markers(engine, table, seed.legacy_run) == {True}, table
            # A parent run with a team is never touched, and a proven org-level
            # run's child stays NULL.
            assert _markers(engine, table, seed.team_run) == {None}, table
            assert _markers(engine, table, seed.org_level_run) == {None}, table

        # The backfill is idempotent: a second run changes nothing and reports 0.
        module = _load_migration()
        with engine.begin() as bind:
            counts = module._backfill_legacy_children(bind)
        assert counts == dict.fromkeys(_CHILD_TABLES, 0)
        for table in _CHILD_TABLES:
            assert _markers(engine, table, seed.legacy_run) == {True}, table

        command.downgrade(config, _PRE_CHANGE)
        engine.dispose()
        engine = sa.create_engine(sync_url)
        for table in _CHILD_TABLES:
            assert "owner_unresolved" not in _column_names(engine, table), table
    finally:
        engine.dispose()
