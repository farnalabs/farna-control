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
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import make_url

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0409_work_item_refs_reported_backfill.py"
_PG_URL_ENV = "FARNA_0409_TEST_PG_URL"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0409_work_item_refs_reported_backfill", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()

    assert module.revision == "0409_work_item_refs_reported_backfill"
    assert module.down_revision == "0408_runs_reconcile_candidate_page_index"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_batch_sql_is_keyset_paginated_and_containment_prefiltered() -> None:
    module = _load_migration()

    runs_sql = module._RUNS_BATCH_SQL
    assert "jsonb_array_length(work_item_refs) > 0" in runs_sql
    assert "work_item_refs @> CAST(:reported_entry AS jsonb)" in runs_sql
    assert "id > CAST(:after_id AS uuid)" in runs_sql
    assert "ORDER BY id" in runs_sql
    assert "LIMIT CAST(:batch AS integer)" in runs_sql
    assert "jsonb_array_elements(r.work_item_refs) WITH ORDINALITY" in runs_sql
    journeys_sql = module._JOURNEYS_BATCH_SQL
    assert "provenance = :legacy_source" in journeys_sql
    assert "first_seen_source = :legacy_source" in journeys_sql
    assert "latest_provenance = :legacy_source" in journeys_sql
    assert "id > CAST(:after_id AS uuid)" in journeys_sql
    assert "LIMIT CAST(:batch AS integer)" in journeys_sql


def test_rewrite_batches_advances_cursor_until_empty() -> None:
    module = _load_migration()

    class _FakeResult:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _FakeBind:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._batches = [
                [("00000000-0000-0000-0000-000000000001",), ("00000000-0000-0000-0000-000000000002",)],
                [("00000000-0000-0000-0000-000000000003",)],
                [],
            ]

        def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
            self.calls.append({"sql": str(statement), "params": dict(params)})
            return _FakeResult(self._batches.pop(0))

    bind = _FakeBind()
    changed = module._rewrite_batches(bind, module._RUNS_BATCH_STATEMENT, {"batch": 500, "legacy_source": "reported"})

    assert changed == 3
    assert [call["params"]["after_id"] for call in bind.calls] == [
        module._MIN_UUID,
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0000-000000000003",
    ]


def test_upgrade_skips_non_postgres_and_runs_on_empty_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    fake_sqlite = type("_S", (), {"dialect": type("_D", (), {"name": "sqlite"})()})()
    monkeypatch.setattr(module.op, "get_bind", lambda: fake_sqlite)
    module.upgrade()

    executed: list[dict[str, Any]] = []

    class _FakeResult:
        def all(self) -> list[tuple[Any, ...]]:
            return []

    class _FakeBind:
        dialect = type("_D", (), {"name": "postgresql"})()

        def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
            executed.append({"sql": str(statement), "params": dict(params)})
            return _FakeResult()

    monkeypatch.setattr(module.op, "get_bind", lambda: _FakeBind())
    module.upgrade()
    assert len(executed) == 2
    assert "public.runs" in executed[0]["sql"]
    assert "public.journeys" in executed[1]["sql"]


def test_downgrade_is_a_safe_noop_without_database() -> None:
    module = _load_migration()
    assert module.downgrade() is None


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
        pytest.skip(f"testcontainers Postgres unavailable (no Docker): {exc}")
    try:
        yield _sync_url(container.get_connection_url())
    finally:
        container.stop()


@pytest.fixture
def engine(pg_url: str) -> Iterator[sa.Engine]:
    base_url = make_url(pg_url)
    admin = sa.create_engine(base_url, isolation_level="AUTOCOMMIT")
    database = f"m0409_{uuid.uuid4().hex[:12]}"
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


_DDL = """
CREATE TABLE public.runs (
    id uuid PRIMARY KEY,
    work_item_refs jsonb
);
CREATE INDEX ix_runs_work_item_refs_gin ON public.runs USING gin (work_item_refs) WHERE (jsonb_array_length(work_item_refs) > 0);
CREATE TABLE public.journeys (
    id uuid PRIMARY KEY,
    provenance varchar(30) NOT NULL DEFAULT 'derived',
    first_seen_source varchar(30),
    latest_provenance varchar(30)
);
"""

_ROW_RUN_MIXED = "00000000-0000-0000-0000-0000000000a1"
_ROW_RUN_CLEAN = "00000000-0000-0000-0000-0000000000b2"
_ROW_RUN_NULL = "00000000-0000-0000-0000-0000000000c3"
_ROW_RUN_NESTED = "00000000-0000-0000-0000-0000000000d4"
_ROW_JOURNEY_LEGACY = "00000000-0000-0000-0000-0000000000e5"
_ROW_JOURNEY_PARTIAL = "00000000-0000-0000-0000-0000000000f6"
_ROW_JOURNEY_CLEAN = "00000000-0000-0000-0000-000000000107"


def _seed(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        for statement in _DDL.split(";"):
            if statement.strip():
                conn.exec_driver_sql(statement)
        run_rows: tuple[tuple[str, str | None], ...] = (
            (
                _ROW_RUN_MIXED,
                '[{"kind": "linear", "ref": "FAR-1", "source": "reported", "status": "done"}, {"kind": "linear", "ref": "FAR-2", "source": "caller"}]',
            ),
            (_ROW_RUN_CLEAN, '[{"kind": "github_pr", "ref": "a/b#5", "source": "derived"}]'),
            (_ROW_RUN_NULL, None),
            (_ROW_RUN_NESTED, '[{"kind": "github_pr", "ref": "a/b#9", "source": "agent", "meta": {"source": "reported"}}]'),
        )
        for row_id, refs in run_rows:
            conn.execute(
                sa.text("INSERT INTO public.runs (id, work_item_refs) VALUES (CAST(:id AS uuid), CAST(:refs AS jsonb))"),
                {"id": row_id, "refs": refs},
            )
        journey_rows: tuple[tuple[str, str, str | None, str | None], ...] = (
            (_ROW_JOURNEY_LEGACY, "reported", "reported", "reported"),
            (_ROW_JOURNEY_PARTIAL, "derived", "reported", None),
            (_ROW_JOURNEY_CLEAN, "caller", "derived", "agent"),
        )
        for row_id, provenance, first_seen, latest in journey_rows:
            conn.execute(
                sa.text("INSERT INTO public.journeys (id, provenance, first_seen_source, latest_provenance) VALUES (CAST(:id AS uuid), :provenance, :first_seen, :latest)"),
                {"id": row_id, "provenance": provenance, "first_seen": first_seen, "latest": latest},
            )


def _run_upgrade(engine: sa.Engine, module: ModuleType) -> None:
    with engine.begin() as bind, patch.object(op, "get_bind", return_value=bind):
        module.upgrade()


def _run_refs(conn: sa.Connection, row_id: str) -> Any:
    return conn.execute(
        sa.text("SELECT work_item_refs FROM public.runs WHERE id = CAST(:id AS uuid)"),
        {"id": row_id},
    ).scalar_one()


def _journey(conn: sa.Connection, row_id: str) -> tuple[str, str | None, str | None]:
    row = conn.execute(
        sa.text("SELECT provenance, first_seen_source, latest_provenance FROM public.journeys WHERE id = CAST(:id AS uuid)"),
        {"id": row_id},
    ).one()
    return (row[0], row[1], row[2])


def test_upgrade_rewrites_reported_entries_and_journey_provenance(engine: sa.Engine, capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_migration()
    _seed(engine)

    _run_upgrade(engine, module)

    with engine.connect() as conn:
        mixed = _run_refs(conn, _ROW_RUN_MIXED)
        clean = _run_refs(conn, _ROW_RUN_CLEAN)
        null_refs = _run_refs(conn, _ROW_RUN_NULL)
        nested = _run_refs(conn, _ROW_RUN_NESTED)
        legacy = _journey(conn, _ROW_JOURNEY_LEGACY)
        partial = _journey(conn, _ROW_JOURNEY_PARTIAL)
        clean_journey = _journey(conn, _ROW_JOURNEY_CLEAN)

    assert mixed == [
        {"kind": "linear", "ref": "FAR-1", "source": "agent", "status": "done"},
        {"kind": "linear", "ref": "FAR-2", "source": "caller"},
    ]
    assert clean == [{"kind": "github_pr", "ref": "a/b#5", "source": "derived"}]
    assert null_refs is None
    assert nested == [{"kind": "github_pr", "ref": "a/b#9", "source": "agent", "meta": {"source": "reported"}}]
    assert legacy == ("agent", "agent", "agent")
    assert partial == ("derived", "agent", None)
    assert clean_journey == ("caller", "derived", "agent")
    captured = capsys.readouterr()
    assert "rewrote 1 run(s) and 2 journey row(s)" in captured.out


def test_upgrade_is_idempotent(engine: sa.Engine) -> None:
    module = _load_migration()
    _seed(engine)

    _run_upgrade(engine, module)
    with engine.connect() as conn:
        first_runs = {row_id: _run_refs(conn, row_id) for row_id in (_ROW_RUN_MIXED, _ROW_RUN_CLEAN, _ROW_RUN_NULL, _ROW_RUN_NESTED)}
        first_journeys = {row_id: _journey(conn, row_id) for row_id in (_ROW_JOURNEY_LEGACY, _ROW_JOURNEY_PARTIAL, _ROW_JOURNEY_CLEAN)}

    _run_upgrade(engine, module)
    with engine.connect() as conn:
        second_runs = {row_id: _run_refs(conn, row_id) for row_id in (_ROW_RUN_MIXED, _ROW_RUN_CLEAN, _ROW_RUN_NULL, _ROW_RUN_NESTED)}
        second_journeys = {row_id: _journey(conn, row_id) for row_id in (_ROW_JOURNEY_LEGACY, _ROW_JOURNEY_PARTIAL, _ROW_JOURNEY_CLEAN)}

    assert second_runs == first_runs
    assert second_journeys == first_journeys


def test_downgrade_is_a_safe_noop(engine: sa.Engine) -> None:
    module = _load_migration()
    _seed(engine)
    _run_upgrade(engine, module)

    with engine.connect() as conn:
        before = _run_refs(conn, _ROW_RUN_MIXED)

    module.downgrade()

    with engine.connect() as conn:
        after = _run_refs(conn, _ROW_RUN_MIXED)

    assert after == before
