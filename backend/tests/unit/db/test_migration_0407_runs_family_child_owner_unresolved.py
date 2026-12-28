from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import op

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0407_runs_family_child_owner_unresolved.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0407_runs_family_child_owner_unresolved", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeDialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0, scalar_value: Any = None) -> None:
        self._rows = rows
        self.rowcount = rowcount
        self._scalar_value = scalar_value

    def all(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def scalar(self) -> Any:
        return self._scalar_value


class _FakeConnectionHandle:
    def __init__(self, engine: _FakeEngine) -> None:
        self._engine = engine

    def execution_options(self, **kwargs: Any) -> _FakeConnectionHandle:
        self._engine.isolation_levels.append(kwargs.get("isolation_level"))
        return self

    def __enter__(self) -> _FakeBind:
        return self._engine.connection

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeEngine:
    def __init__(self, connection: _FakeBind) -> None:
        self.connection = connection
        self.connects = 0
        self.isolation_levels: list[Any] = []

    def connect(self) -> _FakeConnectionHandle:
        self.connects += 1
        return _FakeConnectionHandle(self)


class _FakeBind:
    def __init__(
        self,
        batches: list[list[tuple[Any, ...]]],
        *,
        dialect_name: str = "postgresql",
        rowcount: int = 1,
        engine: _FakeEngine | None = None,
        to_regclass: str | None = "public.run_attempts",
    ) -> None:
        self.dialect = _FakeDialect(dialect_name)
        self._batches = list(batches)
        self._rowcount = rowcount
        self._to_regclass = to_regclass
        self.engine = engine
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        text = getattr(statement, "text", str(statement))
        self.calls.append((text, dict(params or {})))
        if "to_regclass" in text:
            return _FakeResult([], scalar_value=self._to_regclass)
        if "FROM public.runs" in text:
            return _FakeResult(self._batches.pop(0) if self._batches else [])
        return _FakeResult([], rowcount=self._rowcount)


def test_revision_continues_the_current_single_head() -> None:
    module = _load_migration()
    assert module.revision == "0407_runs_family_child_owner_unresolved"
    assert module.down_revision == "0406_break_glass_function_ownership"


def test_upgrade_adds_nullable_boolean_columns_and_downgrade_drops_them(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    added: list[tuple[str, str, bool | None, Any]] = []
    dropped: list[tuple[str, str]] = []

    def _add_column(table: str, column: sa.Column[Any]) -> None:
        added.append((table, column.name, column.nullable, column.server_default))

    monkeypatch.setattr(op, "add_column", _add_column)
    monkeypatch.setattr(op, "drop_column", lambda table, name: dropped.append((table, name)))
    bind = _FakeBind([], dialect_name="sqlite")
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert {(table, column) for table, column, _nullable, _default in added} == {(table, "owner_unresolved") for table in module.CHILD_TABLES}
    assert {nullable for _table, _column, nullable, _default in added} == {True}
    assert {default for _table, _column, _nullable, default in added} == {None}
    assert not bind.calls

    module.downgrade()
    assert set(dropped) == {(table, "owner_unresolved") for table in module.CHILD_TABLES}


def test_upgrade_runs_backfill_on_postgresql_and_reports_counts(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_migration()
    added: list[str] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append(table))
    run_id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
    bind = _FakeBind([[(run_id,)], []], dialect_name="postgresql", rowcount=1)
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert set(added) == set(module.CHILD_TABLES)
    assert any("FROM public.runs" in text for text, _params in bind.calls)
    assert any("UPDATE public.run_attempts" in text for text, _params in bind.calls)
    out = capsys.readouterr().out
    assert "0407_runs_family_child_owner_unresolved" in out
    assert "3 child row(s)" in out


def test_upgrade_uses_autocommit_side_connection_when_tables_are_visible(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_migration()
    added: list[str] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append(table))
    run_id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
    side = _FakeBind([[(run_id,)], []], rowcount=1)
    engine = _FakeEngine(side)
    bind = _FakeBind([], engine=engine)
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert not added
    assert engine.connects == 1
    assert engine.isolation_levels == ["AUTOCOMMIT"]
    for table in module.CHILD_TABLES:
        expected = f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS owner_unresolved boolean"
        assert any(text == expected for text, _params in side.calls)
    assert any("UPDATE public.run_attempts" in text for text, _params in side.calls)
    assert not bind.calls
    out = capsys.readouterr().out
    assert "3 child row(s)" in out


def test_upgrade_falls_back_to_bind_when_side_connection_cannot_see_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    added: list[str] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append(table))
    run_id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
    side = _FakeBind([], to_regclass=None)
    engine = _FakeEngine(side)
    bind = _FakeBind([[(run_id,)], []], rowcount=1, engine=engine)
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert set(added) == set(module.CHILD_TABLES)
    assert [text for text, _params in side.calls] == ["SELECT to_regclass('public.run_attempts')"]
    assert any("FROM public.runs" in text for text, _params in bind.calls)
    assert any("UPDATE public.run_attempts" in text for text, _params in bind.calls)


def test_upgrade_rehearsal_uses_migration_connection_without_side(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    monkeypatch.setenv("ALEMBIC_REHEARSAL", "1")
    added: list[str] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append(table))
    run_id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
    side = _FakeBind([], rowcount=1)
    engine = _FakeEngine(side)
    bind = _FakeBind([[(run_id,)], []], rowcount=1, engine=engine)
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert set(added) == set(module.CHILD_TABLES)
    assert engine.connects == 0
    assert not side.calls
    assert any("FROM public.runs" in text for text, _params in bind.calls)
    assert any("UPDATE public.run_attempts" in text for text, _params in bind.calls)


def test_backfill_sql_selects_legacy_parents_and_updates_by_run_id() -> None:
    module = _load_migration()
    assert module.CHILD_TABLES == ("run_attempts", "run_evidence", "run_node_outputs")
    assert module._MIN_UUID == "00000000-0000-0000-0000-000000000000"

    select_sql = module._LEGACY_RUN_BATCH_SQL.text
    assert "id > CAST(:after_id AS uuid)" in select_sql
    assert "owner_team_id IS NULL" in select_sql
    assert "owner_unresolved IS TRUE" in select_sql
    assert "ORDER BY id" in select_sql
    assert "LIMIT CAST(:batch AS integer)" in select_sql

    for table, statement in module._MARK_CHILD_STATEMENTS:
        sql = statement.text
        assert f"UPDATE public.{table}" in sql
        assert "SET owner_unresolved = TRUE" in sql
        assert "run_id = ANY(string_to_array(:run_ids, ',')::uuid[])" in sql
        assert "owner_unresolved IS NULL" in sql


def test_backfill_walks_bounded_batches_with_forward_keyset_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    monkeypatch.setattr(module, "_BATCH_SIZE", 2)
    first = [uuid.UUID("00000000-0000-0000-0000-0000000000a1"), uuid.UUID("00000000-0000-0000-0000-0000000000b2")]
    second = [uuid.UUID("00000000-0000-0000-0000-0000000000c3")]
    bind = _FakeBind([[(row,) for row in first], [(row,) for row in second], []], rowcount=1)

    counts = module._backfill_legacy_children(bind)

    select_calls = [(text, params) for text, params in bind.calls if "FROM public.runs" in text]
    assert [params["after_id"] for _text, params in select_calls] == [
        module._MIN_UUID,
        str(first[-1]),
        str(second[-1]),
    ]
    assert {params["batch"] for _text, params in select_calls} == {2}

    update_calls = [(text, params) for text, params in bind.calls if "UPDATE public." in text]
    assert len(update_calls) == 6
    assert [params["run_ids"] for text, params in update_calls if "run_attempts" in text] == [
        f"{first[0]},{first[1]}",
        str(second[0]),
    ]
    assert counts == dict.fromkeys(module.CHILD_TABLES, 2)
