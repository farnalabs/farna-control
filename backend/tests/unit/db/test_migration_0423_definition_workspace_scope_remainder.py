"""Migration 0423 scopes the remaining definition items and folders to workspaces, expand-only (FAR-3808)."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import make_url

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0423_definition_workspace_scope_remainder.py"
_PG_URL_ENV = "FARNA_0423_TEST_PG_URL"
_PRODUCTION_FORCE_RLS_TABLES = (
    "workspaces",
    "agents",
    "system_maps",
    "snippet_folders",
    "snippets",
    "check_suites",
    "check_datasets",
)
_TABLES = (
    "agents",
    "model_backends",
    "connector_instances",
    "environment_profiles",
    "schemas",
    "check_suites",
    "check_datasets",
    "snippets",
    "lifecycle_maps",
    "system_maps",
    "pipeline_folders",
    "schema_folders",
    "snippet_folders",
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0423_definition_workspace_scope_remainder", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_is_the_single_linear_head_and_expand_only() -> None:
    assert assert_single_linear_head(script_directory()) == "0423_definition_workspace_scope_remainder"
    assert not classify_file(_MIGRATION_PATH)


def test_migration_adds_workspace_and_visibility_columns_and_verifies() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    module = _load_migration()
    assert module.revision == "0423_definition_workspace_scope_remainder"
    assert module.down_revision == "0422_pipeline_edge_loop_fields"
    assert module._WORKSPACE_TABLES == _TABLES
    assert module._FOLDER_TABLES == ("pipeline_folders", "schema_folders", "snippet_folders")
    assert module._NEW_VISIBILITY_TABLES == ("agents", "schemas", "snippets")
    assert module._FORCE_RLS_TABLES == _PRODUCTION_FORCE_RLS_TABLES
    assert module._FORCE_RLS_TABLES == (
        "workspaces",
        "agents",
        "system_maps",
        "snippet_folders",
        "snippets",
        "check_suites",
        "check_datasets",
    )
    assert "'Default', 'Default workspace', 'org'" in source
    assert "workspace_id IS NULL" in source
    assert "ck_{table}_workspace_id_required" in source
    assert "ck_{table}_team_owner" in source
    assert "uq_snippet_folders_live_name ON public.snippet_folders (organisation_id, workspace_id" in source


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
    changed = module._backfill_table(bind, "agents")

    assert changed == 2
    assert bind.calls[1]["params"]["after_id"] == second


def test_backfill_rejects_an_unknown_table_name() -> None:
    module = _load_migration()

    with pytest.raises(ValueError, match="unknown backfill table"):
        module._backfill_table(object(), "not_a_table")


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value


class _VerifyBind:
    def __init__(
        self,
        *,
        missing: int = 0,
        after: int = 2,
        missing_orgs: int = 0,
        force_rls_tables: str | None = None,
    ) -> None:
        self.missing = missing
        self.after = after
        self.missing_orgs = missing_orgs
        self.force_rls_tables = force_rls_tables

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _ScalarResult:
        sql = str(statement)
        if "relforcerowsecurity" in sql:
            return _ScalarResult(self.force_rls_tables)
        if "workspace_id IS NULL" in sql:
            return _ScalarResult(self.missing)
        if "FROM public.organisations" in sql:
            return _ScalarResult(self.missing_orgs)
        return _ScalarResult(self.after)


def test_verify_fails_on_missing_workspace_count_change_or_missing_default() -> None:
    module = _load_migration()
    before = dict.fromkeys(module._WORKSPACE_TABLES, 2)

    module._verify(_VerifyBind(), before)

    with pytest.raises(RuntimeError, match="without a workspace"):
        module._verify(_VerifyBind(missing=1), before)
    with pytest.raises(RuntimeError, match="row count changed"):
        module._verify(_VerifyBind(after=3), before)
    with pytest.raises(RuntimeError, match="without a Default workspace"):
        module._verify(_VerifyBind(missing_orgs=1), before)
    with pytest.raises(RuntimeError, match="without a Default workspace"):
        module._verify(_VerifyBind(missing=1, missing_orgs=1), before)


def test_verify_fails_when_force_rls_is_still_enabled() -> None:
    module = _load_migration()
    before = dict.fromkeys(module._WORKSPACE_TABLES, 2)

    with pytest.raises(RuntimeError, match="FORCE ROW LEVEL SECURITY is still enabled on snippets"):
        module._verify(_VerifyBind(force_rls_tables="snippets"), before)


class _PrivBind:
    def __init__(self, *, dialect: str = "postgresql", results: list[list[tuple[Any, ...]]] | None = None) -> None:
        self.dialect = SimpleNamespace(name=dialect)
        self.engine = object()
        self._results = list(results or [])

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> SimpleNamespace:
        rows = self._results.pop(0) if self._results else []
        return SimpleNamespace(all=lambda: rows, one=lambda: rows[0])


def test_assert_migration_privileges_skips_non_postgres_and_bind_without_engine() -> None:
    module = _load_migration()

    class _StubBind:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
            raise AssertionError("stub bind should not execute SQL")

    module._assert_migration_privileges(_PrivBind(dialect="sqlite"))
    module._assert_migration_privileges(_StubBind())


def test_assert_migration_privileges_accepts_superuser_and_fails_closed_without_role_row() -> None:
    module = _load_migration()
    module._assert_migration_privileges(_PrivBind(results=[[("admin", True)]]))
    with pytest.raises(RuntimeError, match="no pg_roles row found"):
        module._assert_migration_privileges(_PrivBind(results=[[]]))


def test_assert_migration_privileges_accepts_direct_owner() -> None:
    module = _load_migration()
    table_count = len((*module._WORKSPACE_TABLES, "workspaces"))
    bind = _PrivBind(results=[[("admin", False)], *([("admin",)] for _ in range(table_count)), [(True, True)]])
    module._assert_migration_privileges(bind)
    assert not bind._results


def test_assert_migration_privileges_rejects_missing_unknown_and_other_owners() -> None:
    module = _load_migration()
    table_count = len((*module._WORKSPACE_TABLES, "workspaces"))
    missing = _PrivBind(results=[[("admin", False)], [], *([("admin",)] for _ in range(table_count - 1))])
    with pytest.raises(RuntimeError, match=r"does not own public\.agents \(table missing\)"):
        module._assert_migration_privileges(missing)
    unknown = _PrivBind(results=[[("admin", False)], [(None,)], *([("admin",)] for _ in range(table_count - 1))])
    with pytest.raises(RuntimeError, match=r"public\.agents \(owner <unknown>\)"):
        module._assert_migration_privileges(unknown)
    other = _PrivBind(results=[[("admin", False)], [("migrate_role",)], *([("admin",)] for _ in range(table_count - 1))])
    with pytest.raises(RuntimeError, match="owner migrate_role") as exc_info:
        module._assert_migration_privileges(other)
    assert "superuser" in str(exc_info.value)


def test_assert_migration_privileges_rejects_missing_privileges() -> None:
    module = _load_migration()
    table_count = len((*module._WORKSPACE_TABLES, "workspaces"))
    owners = [[("admin",)] for _ in range(table_count)]

    no_select = _PrivBind(results=[[("admin", False)], *owners, [(False, True)]])
    with pytest.raises(RuntimeError, match=r"SELECT on public\.organisations"):
        module._assert_migration_privileges(no_select)

    no_references = _PrivBind(results=[[("admin", False)], *owners, [(True, False)]])
    with pytest.raises(RuntimeError, match=r"REFERENCES on public\.teams"):
        module._assert_migration_privileges(no_references)


def _sync_url(raw: str) -> str:
    return re.sub(r"^postgresql(\+[a-z0-9]+)?://", "postgresql+psycopg://", raw, flags=re.IGNORECASE)


class _FakeOp:
    def get_bind(self) -> object:
        return object()

    def execute(self, sql: object) -> None:
        return None


def _stub_upgrade_collaborators(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> tuple[list[bool], dict[str, object]]:
    calls: list[bool] = []
    state: dict[str, object] = {}

    def _set_force_rls(force: bool) -> None:
        calls.append(force)

    def _verify(bind: object, before: dict[str, int]) -> None:
        if state.get("fail"):
            raise RuntimeError("verify failed")

    monkeypatch.setattr(module, "op", _FakeOp())
    monkeypatch.setattr(module, "_assert_migration_privileges", lambda bind: None)
    monkeypatch.setattr(module, "_set_force_rls", _set_force_rls)
    monkeypatch.setattr(module, "_table_counts", lambda bind: dict.fromkeys(module._WORKSPACE_TABLES, 0))
    monkeypatch.setattr(module, "_add_visibility_columns", lambda: None)
    monkeypatch.setattr(module, "_add_workspace_columns", lambda bind: None)
    monkeypatch.setattr(module, "_add_workspace_checks", lambda: None)
    monkeypatch.setattr(module, "_verify", _verify)
    return calls, state


def test_upgrade_restores_force_rls_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    calls, _ = _stub_upgrade_collaborators(monkeypatch, module)

    module.upgrade()

    assert calls == [False, True]


def test_upgrade_does_not_restore_force_rls_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    calls, state = _stub_upgrade_collaborators(monkeypatch, module)
    state["fail"] = True

    with pytest.raises(RuntimeError, match="verify failed"):
        module.upgrade()

    assert calls == [False]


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
    database = f"m0422_{uuid.uuid4().hex[:12]}"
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


_PRE_0422_DDL = """
CREATE TABLE public.organisations (
    id uuid PRIMARY KEY
);
CREATE TABLE public.teams (
    id uuid PRIMARY KEY
);
CREATE TABLE public.workspaces (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL,
    description varchar(2000),
    visibility varchar(10) NOT NULL DEFAULT 'org',
    deleted_at timestamptz,
    created_at timestamptz DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE public.agents (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.model_backends (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.connector_instances (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.environment_profiles (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.schemas (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.check_suites (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.check_datasets (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.snippets (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.lifecycle_maps (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.system_maps (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.pipeline_folders (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.schema_folders (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL
);
CREATE TABLE public.snippet_folders (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL,
    parent_id uuid,
    deleted_at timestamptz
);
CREATE UNIQUE INDEX uq_snippet_folders_live_name ON public.snippet_folders (organisation_id, coalesce(parent_id, '00000000-0000-0000-0000-000000000000'), lower(name)) WHERE deleted_at IS NULL
"""


def _insert_row(conn: sa.Connection, table: str, row_id: uuid.UUID, org_id: uuid.UUID) -> None:
    conn.execute(
        sa.text(f"INSERT INTO {table} (id, organisation_id, name) VALUES (:id, :org, :name)"),  # noqa: S608  # nosec B608 - identifiers come from the test table list
        {"id": row_id, "org": org_id, "name": f"row-{row_id.hex[:6]}"},
    )


def test_upgrade_backfills_all_definition_rows_and_constraints(engine: sa.Engine) -> None:
    module = _load_migration()
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    rows: dict[str, list[tuple[uuid.UUID, uuid.UUID]]] = {
        "agents": [(uuid.uuid4(), org_a), (uuid.uuid4(), org_a)],
        "model_backends": [(uuid.uuid4(), org_a)],
        "connector_instances": [(uuid.uuid4(), org_b)],
        "environment_profiles": [(uuid.uuid4(), org_a)],
        "schemas": [(uuid.uuid4(), org_b), (uuid.uuid4(), org_a)],
        "check_suites": [(uuid.uuid4(), org_a), (uuid.uuid4(), org_b)],
        "check_datasets": [(uuid.uuid4(), org_b)],
        "snippets": [(uuid.uuid4(), org_a), (uuid.uuid4(), org_a)],
        "lifecycle_maps": [(uuid.uuid4(), org_b)],
        "system_maps": [(uuid.uuid4(), org_a)],
        "pipeline_folders": [(uuid.uuid4(), org_a), (uuid.uuid4(), org_b)],
        "schema_folders": [(uuid.uuid4(), org_b)],
        "snippet_folders": [(uuid.uuid4(), org_a), (uuid.uuid4(), org_a)],
    }
    with engine.begin() as conn:
        conn.exec_driver_sql(_PRE_0422_DDL)
        migrate_owner = f"m0422_owner_{uuid.uuid4().hex[:10]}"
        conn.exec_driver_sql(f'CREATE ROLE "{migrate_owner}" NOSUPERUSER NOLOGIN BYPASSRLS')
        for table in _PRODUCTION_FORCE_RLS_TABLES:
            conn.exec_driver_sql(f'ALTER TABLE public.{table} OWNER TO "{migrate_owner}"')
            conn.exec_driver_sql(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
            conn.exec_driver_sql(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
            conn.exec_driver_sql(f"CREATE POLICY rls_team_isolation ON public.{table} FOR ALL USING (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid) WITH CHECK (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid)")
        conn.execute(sa.text("INSERT INTO organisations (id) VALUES (:a), (:b)"), {"a": org_a, "b": org_b})
        for table, entries in rows.items():
            for row_id, org_id in entries:
                _insert_row(conn, table, row_id, org_id)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        force_flags = conn.execute(sa.text("SELECT relname, relforcerowsecurity FROM pg_class WHERE relname = ANY(:names)"), {"names": list(_PRODUCTION_FORCE_RLS_TABLES)}).all()
        assert all(row.relforcerowsecurity is True for row in force_flags)

        defaults = {row.organisation_id: row.id for row in conn.execute(sa.text("SELECT id, organisation_id FROM workspaces WHERE lower(name) = 'default'")).all()}
        assert set(defaults) == {org_a, org_b}
        for table, entries in rows.items():
            assignments = conn.execute(sa.text(f"SELECT id, organisation_id, workspace_id FROM {table}")).all()  # noqa: S608  # nosec B608 - identifiers come from the test table list
            assert len(assignments) == len(entries)
            assert all(row.workspace_id == defaults[row.organisation_id] for row in assignments)
        for table in module._NEW_VISIBILITY_TABLES:
            visibility_values = conn.execute(sa.text(f"SELECT DISTINCT visibility FROM {table}")).scalars().all()  # noqa: S608  # nosec B608 - identifiers come from the test table list
            assert visibility_values == ["org"]
            owned = conn.execute(sa.text(f"SELECT count(*) FROM {table} WHERE owner_team_id IS NOT NULL")).scalar_one()  # noqa: S608  # nosec B608 - identifiers come from the test table list
            assert owned == 0
        checked = conn.execute(sa.text("SELECT conname, convalidated FROM pg_constraint WHERE conname LIKE 'ck_%_workspace_id_required' OR conname LIKE '%_workspace_id_fkey' ORDER BY conname")).all()
        required_names = {f"ck_{table}_workspace_id_required" for table in module._WORKSPACE_TABLES}
        assert len([row for row in checked if row.conname in required_names]) == 13
        assert all(row.convalidated is True for row in checked if row.conname in required_names)
        fk_names = {f"{table}_workspace_id_fkey" for table in module._WORKSPACE_TABLES} | {f"{table}_owner_team_id_fkey" for table in module._NEW_VISIBILITY_TABLES}
        fks = conn.execute(sa.text("SELECT conname, convalidated, confdeltype FROM pg_constraint WHERE conname = ANY(:names)"), {"names": list(fk_names)}).all()
        assert {row.conname for row in fks} == fk_names
        assert all(row.convalidated is True for row in fks)
        assert {row.confdeltype for row in fks} == {"r"}
        folder_indexdef = conn.execute(sa.text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_snippet_folders_live_name'")).scalar_one()
        assert "workspace_id" in folder_indexdef
        assert "deleted_at IS NULL" in folder_indexdef
        second_workspace = uuid.uuid4()
        conn.execute(
            sa.text("INSERT INTO workspaces (id, organisation_id, name, visibility) VALUES (:id, :org, 'Second', 'org')"),
            {"id": second_workspace, "org": org_a},
        )
        for workspace_id, name in ((defaults[org_a], "Reports"), (second_workspace, "Reports")):
            conn.execute(
                sa.text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :org, :ws, :name)"),
                {"id": uuid.uuid4(), "org": org_a, "ws": workspace_id, "name": name},
            )
        sp = conn.begin_nested()
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :org, :ws, :name)"),
                {"id": uuid.uuid4(), "org": org_a, "ws": defaults[org_a], "name": "reports"},
            )
        sp.rollback()

    with engine.begin() as conn:
        for table, entries in rows.items():
            row_id = entries[0][0]
            sp = conn.begin_nested()
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(sa.text(f"UPDATE {table} SET workspace_id = NULL WHERE id = :id"), {"id": row_id})  # noqa: S608  # nosec B608 - identifiers come from the test table list
            sp.rollback()
        for table, entries in rows.items():
            if table not in module._NEW_VISIBILITY_TABLES:
                continue
            row_id = entries[0][0]
            sp = conn.begin_nested()
            with pytest.raises(sa.exc.IntegrityError):
                conn.execute(sa.text(f"UPDATE {table} SET visibility = 'team' WHERE id = :id"), {"id": row_id})  # noqa: S608  # nosec B608 - identifiers come from the test table list
            sp.rollback()


def test_upgrade_works_under_non_bypass_owner_role(pg_url: str) -> None:
    module = _load_migration()
    base_url = make_url(pg_url)
    admin = sa.create_engine(base_url, isolation_level="AUTOCOMMIT")
    database = f"m0422_owner_{uuid.uuid4().hex[:12]}"
    role = f"m0422_owner_{uuid.uuid4().hex[:10]}"
    test_engine: sa.Engine | None = None
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
    try:
        test_engine = sa.create_engine(base_url.set(database=database))
        org_id = uuid.uuid4()
        row_id = uuid.uuid4()
        with test_engine.begin() as conn:
            conn.exec_driver_sql(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role}"')
            conn.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
            conn.exec_driver_sql(_PRE_0422_DDL)
            conn.execute(sa.text("INSERT INTO organisations (id) VALUES (:a)"), {"a": org_id})
            for table in module._WORKSPACE_TABLES:
                _insert_row(conn, table, row_id if table == "agents" else uuid.uuid4(), org_id)
            for table in _PRODUCTION_FORCE_RLS_TABLES:
                conn.exec_driver_sql(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
                conn.exec_driver_sql(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
                conn.exec_driver_sql(f"CREATE POLICY rls_team_isolation ON public.{table} FOR ALL USING (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid) WITH CHECK (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid)")
            with Operations.context(MigrationContext.configure(conn)):
                module.upgrade()
        assert test_engine is not None
        with test_engine.connect() as conn:
            assignment = conn.execute(sa.text("SELECT workspace_id FROM agents WHERE id = :id"), {"id": row_id}).scalar_one()
            assert assignment is not None
            assert conn.execute(sa.text("SELECT count(*) FROM workspaces WHERE lower(name) = 'default'")).scalar_one() == 1
            force = conn.execute(sa.text("SELECT relname, relforcerowsecurity FROM pg_class WHERE relname = ANY(:names)"), {"names": list(_PRODUCTION_FORCE_RLS_TABLES)}).all()
            assert {row.relname for row in force} == set(_PRODUCTION_FORCE_RLS_TABLES)
            assert all(row.relforcerowsecurity is True for row in force)
    finally:
        if test_engine is not None:
            test_engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            conn.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')
        admin.dispose()


def test_upgrade_rejects_non_superuser_owner_split_with_clear_precondition(pg_url: str) -> None:
    module = _load_migration()
    base_url = make_url(pg_url)
    admin = sa.create_engine(base_url, isolation_level="AUTOCOMMIT")
    database = f"m0422_split_{uuid.uuid4().hex[:12]}"
    owner_role = f"m0422_app_{uuid.uuid4().hex[:10]}"
    split_role = f"m0422_migrate_{uuid.uuid4().hex[:10]}"
    owner_engine: sa.Engine | None = None
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE ROLE \"{owner_role}\" LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'pw'")
        conn.exec_driver_sql(f'CREATE ROLE "{split_role}" NOSUPERUSER NOLOGIN BYPASSRLS')
        conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
    try:
        setup_engine = sa.create_engine(base_url.set(database=database))
        with setup_engine.begin() as conn:
            conn.exec_driver_sql(_PRE_0422_DDL)
            conn.exec_driver_sql(f'GRANT USAGE ON SCHEMA public TO "{owner_role}"')
            for table in ("agents", "schemas"):
                conn.exec_driver_sql(f'ALTER TABLE public.{table} OWNER TO "{owner_role}"')
            for table in _PRODUCTION_FORCE_RLS_TABLES:
                conn.exec_driver_sql(f'ALTER TABLE public.{table} OWNER TO "{split_role}"')
                conn.exec_driver_sql(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
                conn.exec_driver_sql(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
                conn.exec_driver_sql(f"CREATE POLICY rls_team_isolation ON public.{table} FOR ALL USING (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid) WITH CHECK (organisation_id = NULLIF(current_setting('app.organisation_id', true), '')::uuid)")
        setup_engine.dispose()

        owner_engine = sa.create_engine(base_url.set(username=owner_role, password="pw", database=database))
        with (
            owner_engine.begin() as conn,
            Operations.context(MigrationContext.configure(conn)),
            pytest.raises(RuntimeError, match="requires the migration connection to be a superuser") as exc_info,
        ):
            module.upgrade()
        message = str(exc_info.value)
        assert owner_role in message
        assert split_role in message
        assert "public.workspaces" in message
    finally:
        if owner_engine is not None:
            owner_engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
            conn.exec_driver_sql(f'DROP ROLE IF EXISTS "{owner_role}"')
            conn.exec_driver_sql(f'DROP ROLE IF EXISTS "{split_role}"')
        admin.dispose()
