"""Migration 0413 adds workspaces and pipeline workspace containment, expand-only (FAR-3678)."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import make_url

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0413_workspaces.py"
_PG_URL_ENV = "FARNA_0413_TEST_PG_URL"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0413_workspaces", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_is_the_single_linear_head_and_expand_only() -> None:
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert not classify_file(_MIGRATION_PATH)


def test_migration_seeds_default_workspace_and_backfills_in_batches() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "'Default', 'Default workspace', 'org'" in source
    assert "workspace_id IS NULL" in source
    assert "ck_pipelines_workspace_id_required" in source
    assert "rls_team_isolation" in source


def test_backfill_cursor_uses_the_max_returned_id_not_return_order() -> None:
    module = _load_migration()
    first = "00000000-0000-0000-0000-000000000002"
    second = "00000000-0000-0000-0000-000000000009"

    class _FakeResult:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _FakeBind:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._batches = [[(second,), (first,)], []]

        def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
            self.calls.append({"sql": str(statement), "params": dict(params)})
            return _FakeResult(self._batches.pop(0))

    bind = _FakeBind()
    changed = module._backfill_pipelines(bind)

    assert changed == 2
    assert bind.calls[1]["params"]["after_id"] == second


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
    env_url = os.environ.get(_PG_URL_ENV)
    if env_url:
        yield _sync_url(env_url)
        return
    if not _docker_daemon_socket_present():
        pytest.skip("testcontainers Postgres unavailable (no Docker daemon socket reachable)")
    try:
        from testcontainers.community.postgres import PostgresContainer
    except Exception as exc:
        pytest.skip(f"testcontainers Postgres unavailable (driver missing): {exc}")
    container = None
    try:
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


_PRE_0412_DDL = """
CREATE TABLE public.organisations (
    id uuid PRIMARY KEY
);
CREATE TABLE public.accounts (
    id uuid PRIMARY KEY
);
CREATE TABLE public.teams (
    id uuid PRIMARY KEY
);
CREATE TABLE public.team_memberships (
    account_id uuid,
    team_id uuid
);
CREATE TABLE public.pipelines (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL
)
"""


def test_upgrade_seeds_backfills_more_than_a_batch_and_reseeds_idempotently(engine: sa.Engine) -> None:
    module = _load_migration()
    org_a, org_b, org_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pipeline_count_a = module._BATCH_SIZE + 3
    pipeline_rows = [{"id": uuid.uuid4(), "org": org_a} for _ in range(pipeline_count_a)]
    pipeline_rows += [{"id": uuid.uuid4(), "org": org_b} for _ in range(2)]

    with engine.begin() as conn:
        conn.exec_driver_sql(_PRE_0412_DDL)
        conn.execute(
            sa.text("INSERT INTO organisations (id) VALUES (:a), (:b), (:c)"),
            {"a": org_a, "b": org_b, "c": org_c},
        )
        conn.execute(sa.text("INSERT INTO pipelines (id, organisation_id) VALUES (:id, :org)"), pipeline_rows)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

        default_rows = conn.execute(sa.text("SELECT id, organisation_id FROM workspaces WHERE lower(name) = 'default'")).all()
        assert len(default_rows) == 3
        defaults = {row.organisation_id: row.id for row in default_rows}
        assert set(defaults) == {org_a, org_b, org_c}
        assert conn.execute(sa.text("SELECT count(*) FROM pipelines WHERE workspace_id IS NULL")).scalar_one() == 0
        assignments = conn.execute(sa.text("SELECT id, organisation_id, workspace_id FROM pipelines")).all()
        assert len(assignments) == len(pipeline_rows)
        assert all(row.workspace_id == defaults[row.organisation_id] for row in assignments)

        validated = conn.execute(sa.text("SELECT convalidated FROM pg_constraint WHERE conname IN ('ck_pipelines_workspace_id_required', 'pipelines_workspace_id_fkey')")).all()
        assert len(validated) == 2
        assert all(row.convalidated is True for row in validated)
        rls = conn.execute(sa.text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'workspaces'")).one()
        assert (rls.relrowsecurity, rls.relforcerowsecurity) == (True, True)

        conn.execute(sa.text(module._SEED_DEFAULT_WORKSPACES_SQL))
        conn.execute(sa.text(module._SEED_DEFAULT_WORKSPACES_SQL))
        assert conn.execute(sa.text("SELECT count(*) FROM workspaces")).scalar_one() == 3
