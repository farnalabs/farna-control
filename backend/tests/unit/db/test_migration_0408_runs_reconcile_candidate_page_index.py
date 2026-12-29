from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url

from farna.core import cron_helpers as ch
from farna.db.models.run import Run
from farna.lifecycle import REDISPATCHABLE_STATUSES
from farna.migration_gate import classify_file, classify_stop
from farna.vocab_compat import storage_status_sql_in_list
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0408_runs_reconcile_candidate_page_index.py"
_MIGRATION_0412_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0412_pipeline_run_queue_priority.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0408_runs_reconcile_candidate_page_index", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_migration_0412() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0412_pipeline_run_queue_priority", _MIGRATION_0412_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _model_index(name: str) -> Any:
    matches = [index for index in Run.__table__.indexes if index.name == name]
    assert len(matches) == 1
    return matches[0]


def test_revision_continues_the_current_head_and_passes_the_gate() -> None:
    migration = _load_migration()
    assert migration.revision == "0408_runs_reconcile_candidate_page_index"
    assert migration.down_revision == "0407_runs_family_child_owner_unresolved"
    assert assert_single_linear_head(script_directory()) == "0412_pipeline_run_queue_priority"
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_upgrade_creates_the_partial_candidate_page_index(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    migration.upgrade()
    assert len(executed) == 1
    expected_predicate = f"status IN ({storage_status_sql_in_list(REDISPATCHABLE_STATUSES)})"
    assert expected_predicate == migration.STATUS_PREDICATE_SQL
    sql = executed[0]
    assert sql == migration.CREATE_INDEX_SQL
    assert sql.startswith("CREATE INDEX IF NOT EXISTS ix_runs_reconcile_candidate_page ON public.runs (organisation_id, created_at, id) WHERE ")
    assert sql.endswith(f"WHERE {expected_predicate}")
    assert "CONCURRENTLY" not in sql
    for status in REDISPATCHABLE_STATUSES:
        assert f"'{status}'" in expected_predicate
    assert migration.__doc__


def test_downgrade_drops_the_index(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    dropped: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _record(*args: Any, **kwargs: Any) -> None:
        dropped.append((args, kwargs))

    monkeypatch.setattr(op, "drop_index", _record)
    migration.downgrade()
    assert len(dropped) == 1
    args, kwargs = dropped[0]
    assert args == (migration.INDEX_NAME,)
    assert kwargs == {"table_name": "runs"}


def test_model_declares_the_same_index_columns_and_predicate() -> None:
    migration = _load_migration()
    index = _model_index(migration.INDEX_NAME)
    # 0412 replaces the 0408 three-column index with the priority-aware
    # four-column shape; the partial predicate is unchanged.
    assert [column.name for column in index.columns] == ["organisation_id", "queue_priority", "created_at", "id"]
    expected_predicate = migration.STATUS_PREDICATE_SQL
    assert index.dialect_options["postgresql"]["where"].text == expected_predicate
    assert index.dialect_options["sqlite"]["where"].text == expected_predicate
    assert migration.CREATE_INDEX_SQL.endswith(f"WHERE {expected_predicate}")


def test_candidate_page_query_filters_on_the_indexed_status_vocabulary() -> None:
    migration = _load_migration()
    compiled = str(
        ch._reconcile_row_candidate_page(
            uuid.uuid4(),
            5,
            None,
            re_dispatch_predicate=Run.status == "pending",
            capacity_admissible=sa.true(),
        ).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert migration.STATUS_PREDICATE_SQL in compiled
    assert "runs.organisation_id" in compiled
    assert "ORDER BY runs.queue_priority, runs.created_at, runs.id" in compiled


_RUNS_DDL = """
CREATE TABLE public.runs (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    status varchar(50) NOT NULL,
    queue_priority integer NOT NULL DEFAULT 5,
    created_at timestamp with time zone NOT NULL
)
"""


def _sync_url(raw: str) -> str:
    return re.sub(r"^postgresql(\+[a-z0-9]+)?://", "postgresql+psycopg://", raw, flags=re.IGNORECASE)


def _docker_daemon_socket_present() -> bool:
    if os.environ.get("DOCKER_HOST"):
        return True
    candidates = [Path("/var/run/docker.sock"), Path("~/.docker/run/docker.sock").expanduser()]
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        candidates.append(Path(xdg_runtime) / "docker.sock")
    return any(path.exists() for path in candidates)


@pytest.fixture(scope="module")
def pg_url() -> Iterator[str]:
    if not _docker_daemon_socket_present():
        pytest.skip("testcontainers Postgres unavailable (no Docker daemon socket reachable)")
    container = None
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer("postgres:16-alpine")
        container.start()
    except Exception as exc:
        if container is not None:
            with contextlib.suppress(Exception):
                container.stop()
        pytest.skip(f"testcontainers Postgres unavailable: {exc}")
    try:
        yield _sync_url(container.get_connection_url())
    finally:
        container.stop()


@pytest.fixture
def engine(pg_url: str) -> Iterator[sa.Engine]:
    base_url = make_url(pg_url)
    admin = sa.create_engine(base_url, isolation_level="AUTOCOMMIT")
    database = f"m0408_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
    test_engine = sa.create_engine(base_url.set(database=database))
    try:
        yield test_engine
    finally:
        test_engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin.dispose()


def test_index_builds_on_postgres_with_the_model_predicate(engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    migration.upgrade()
    with engine.begin() as conn:
        conn.execute(sa.text(_RUNS_DDL))
        conn.execute(sa.text(executed[0]))
        row = conn.execute(
            sa.text("SELECT i.indisvalid, pg_get_expr(i.indpred, i.indrelid) AS predicate FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"),
            {"name": migration.INDEX_NAME},
        ).one()
        assert row.indisvalid is True
        predicate = row.predicate
        assert predicate is not None
        for status in REDISPATCHABLE_STATUSES:
            assert f"'{status}'" in predicate
        assert "'complete'" not in predicate
        indexdef = conn.execute(
            sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :name"),
            {"name": migration.INDEX_NAME},
        ).scalar_one()
        assert "USING btree (organisation_id, created_at, id)" in indexdef


def test_postgres_planner_uses_the_partial_index_for_the_candidate_page(
    engine: sa.Engine,
) -> None:
    migration = _load_migration_0412()
    org_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(sa.text(_RUNS_DDL))
        # The 0412 migration adds the columns/constraints and replaces the
        # 0408 index with the priority-aware one the candidate page orders by.
        conn.execute(sa.text(migration.CREATE_INDEX_SQL))
        conn.execute(
            sa.text("INSERT INTO public.runs (id, organisation_id, status, queue_priority, created_at) VALUES (:id, :org, :status, :priority, :created_at)"),
            [
                {
                    "id": uuid.uuid4(),
                    "org": org_id,
                    "status": status,
                    "priority": 5,
                    "created_at": f"2026-01-01T00:00:{index:02d}+00:00",
                }
                for index, status in enumerate(sorted(REDISPATCHABLE_STATUSES))
            ],
        )
        conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
        page = ch._reconcile_row_candidate_page(
            org_id,
            5,
            None,
            re_dispatch_predicate=sa.true(),
            capacity_admissible=sa.true(),
        )
        compiled = str(
            sa.select(page).compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        plan_rows = conn.exec_driver_sql("EXPLAIN " + compiled).all()
        plan = "\n".join(str(row[0]) for row in plan_rows)
        assert migration.INDEX_NAME in plan
