"""FAR-3739: migration 0414 adds queue_priority and replaces the candidate index."""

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
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url

from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.lifecycle import REDISPATCHABLE_STATUSES
from farna.migration_gate import classify_file, classify_stop
from farna.vocab_compat import storage_status_sql_in_list
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0414_pipeline_run_queue_priority.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0414_pipeline_run_queue_priority", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_is_the_single_linear_head_and_passes_the_gate() -> None:
    migration = _load_migration()
    assert migration.revision == "0414_pipeline_run_queue_priority"
    assert migration.down_revision == "0413_workspaces"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_models_declare_the_columns_check_constraints_and_priority_index() -> None:
    for model, constraint_name, table_name in (
        (Pipeline, "ck_pipelines_queue_priority", "pipelines"),
        (Run, "ck_runs_queue_priority", "runs"),
    ):
        table = model.__table__
        assert table.name == table_name
        column = table.c["queue_priority"]
        assert column.nullable is False
        assert str(column.server_default.arg) == "5"
        constraints = {constraint.name: constraint for constraint in table.constraints}
        assert constraint_name in constraints
        assert "queue_priority BETWEEN 0 AND 9" in str(constraints[constraint_name].sqltext)

    index = next(index for index in Run.__table__.indexes if index.name == "ix_runs_reconcile_candidate_page")
    assert [column.name for column in index.columns] == ["organisation_id", "queue_priority", "created_at", "id"]
    predicate = index.dialect_options["postgresql"]["where"].text
    assert predicate == f"status IN ({storage_status_sql_in_list(REDISPATCHABLE_STATUSES)})"


def test_upgrade_creates_columns_validates_constraints_and_replaces_the_index(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    added: list[tuple[str, Any]] = []
    constraints: list[tuple[str, str, str, dict[str, Any]]] = []
    executed: list[str] = []
    dropped: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    monkeypatch.setattr(op, "add_column", lambda table, column: added.append((table, column)))
    monkeypatch.setattr(
        op,
        "create_check_constraint",
        lambda name, table, condition, **kwargs: constraints.append((name, table, condition, kwargs)),
    )
    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(op, "drop_index", lambda *args, **kwargs: dropped.append((args, kwargs)))
    migration.upgrade()

    assert [(table, column.name) for table, column in added] == [
        ("pipelines", "queue_priority"),
        ("runs", "queue_priority"),
    ]
    for _table, column in added:
        assert isinstance(column.type, sa.Integer)
        assert column.nullable is False
        assert str(column.server_default.arg) == "5"
    assert [(name, table, condition, kwargs) for name, table, condition, kwargs in constraints] == [
        ("ck_pipelines_queue_priority", "pipelines", "queue_priority BETWEEN 0 AND 9", {"postgresql_not_valid": True}),
        ("ck_runs_queue_priority", "runs", "queue_priority BETWEEN 0 AND 9", {"postgresql_not_valid": True}),
    ]
    assert "ALTER TABLE public.pipelines VALIDATE CONSTRAINT ck_pipelines_queue_priority" in executed
    assert "ALTER TABLE public.runs VALIDATE CONSTRAINT ck_runs_queue_priority" in executed
    assert dropped == [(("ix_runs_reconcile_candidate_page",), {"table_name": "runs"})]
    index_sql = next(sql for sql in executed if sql.startswith("CREATE INDEX"))
    assert index_sql == migration.CREATE_INDEX_SQL
    assert "ON public.runs (organisation_id, queue_priority, created_at, id)" in index_sql
    assert "WHERE status IN (" in index_sql


def test_downgrade_restores_the_three_column_index_and_drops_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    dropped_constraints: list[tuple[Any, ...]] = []
    dropped_columns: list[tuple[Any, ...]] = []
    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(op, "drop_constraint", lambda *args, **kwargs: dropped_constraints.append((args, kwargs)))
    monkeypatch.setattr(op, "drop_column", lambda *args, **kwargs: dropped_columns.append((args, kwargs)))
    migration.downgrade()
    assert "DROP INDEX IF EXISTS ix_runs_reconcile_candidate_page" in executed[0]
    assert migration.CREATE_PREVIOUS_INDEX_SQL in executed
    assert "organisation_id, created_at, id" in migration.CREATE_PREVIOUS_INDEX_SQL
    assert [args[0] for args, _kwargs in dropped_constraints] == [
        "ck_runs_queue_priority",
        "ck_pipelines_queue_priority",
    ]
    assert [args for args, _kwargs in dropped_columns] == [
        ("runs", "queue_priority"),
        ("pipelines", "queue_priority"),
    ]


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
    database = f"m0412_{uuid.uuid4().hex[:12]}"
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


def test_upgrade_applies_cleanly_at_head_0411_on_postgres(engine: sa.Engine) -> None:
    migration = _load_migration()
    predicate = migration.STATUS_PREDICATE_SQL
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE public.pipelines (id uuid PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE public.runs (id uuid PRIMARY KEY, organisation_id uuid NOT NULL, status varchar(50) NOT NULL, created_at timestamp with time zone NOT NULL)")
        conn.exec_driver_sql(f"CREATE INDEX ix_runs_reconcile_candidate_page ON public.runs (organisation_id, created_at, id) WHERE {predicate}")
        conn.exec_driver_sql("INSERT INTO public.pipelines (id) VALUES ('00000000-0000-0000-0000-000000000001')")
        conn.exec_driver_sql("INSERT INTO public.runs (id, organisation_id, status, created_at) VALUES ('00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000003', 'pending', now())")
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

        columns = {column["name"]: column for column in sa.inspect(conn).get_columns("pipelines")}
        assert columns["queue_priority"]["nullable"] is False
        assert str(columns["queue_priority"]["default"]) == "5"
        columns = {column["name"]: column for column in sa.inspect(conn).get_columns("runs")}
        assert columns["queue_priority"]["nullable"] is False
        values = conn.exec_driver_sql("SELECT queue_priority FROM public.pipelines").scalars().all()
        assert values == [5]
        values = conn.exec_driver_sql("SELECT queue_priority FROM public.runs").scalars().all()
        assert values == [5]

        constraint_defs = dict(conn.exec_driver_sql("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN ('ck_pipelines_queue_priority', 'ck_runs_queue_priority')").all())
        assert "queue_priority >= 0" in constraint_defs["ck_pipelines_queue_priority"]
        assert "queue_priority <= 9" in constraint_defs["ck_runs_queue_priority"]

        indexdef = conn.exec_driver_sql("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'ix_runs_reconcile_candidate_page'").scalar_one()
        assert "USING btree (organisation_id, queue_priority, created_at, id)" in indexdef
        assert "WHERE" in indexdef
        for status in REDISPATCHABLE_STATUSES:
            assert f"'{status}'" in indexdef

    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE public.pipelines SET queue_priority = 10")
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("UPDATE public.runs SET queue_priority = -1")


def test_compiled_candidate_page_uses_priority_first_order() -> None:
    from farna.core import cron_helpers as ch

    compiled = str(
        ch._reconcile_row_candidate_page(
            uuid.uuid4(),
            5,
            None,
            re_dispatch_predicate=sa.true(),
            capacity_admissible=sa.true(),
        ).compile(dialect=postgresql.dialect())
    )
    assert "ORDER BY runs.queue_priority, runs.created_at, runs.id" in compiled
