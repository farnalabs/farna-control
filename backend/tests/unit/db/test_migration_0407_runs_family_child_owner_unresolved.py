"""0407 - owner_unresolved on the three flipping child tables (ADR 070 Phase 1B PR1).

DB-free unit tests pin the migration's contract:

* it is a single-head continuation of ``0406_break_glass_function_ownership``;
* it adds one nullable boolean ``owner_unresolved`` column with no server default
  to ``run_attempts``, ``run_evidence`` and ``run_node_outputs`` (the additive,
  no-rewrite shape the expand-only migration gate accepts), and the downgrade
  drops exactly those columns;
* the backfill selects only legacy-unowned parent runs (never a run whose parent
  has a team), keyset-paginates on ``runs.id`` in bounded batches, and updates
  each child by ``run_id`` with ``owner_unresolved IS NULL`` so a second run is a
  no-op;
* the Postgres-only backfill is skipped on a non-Postgres bind.

The real-Postgres execution (full Alembic chain, seeded legacy/team/org-level
parents, idempotent re-run) is
``tests/integration/db/test_runs_family_child_owner_unresolved.py``.
"""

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
    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def all(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeBind:
    """A Connection stand-in that replays queued select batches."""

    def __init__(self, batches: list[list[tuple[Any, ...]]], *, dialect_name: str = "postgresql", rowcount: int = 1) -> None:
        self.dialect = _FakeDialect(dialect_name)
        self._batches = list(batches)
        self._rowcount = rowcount
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        text = getattr(statement, "text", str(statement))
        self.calls.append((text, dict(params or {})))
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
    # The Postgres-only backfill is skipped on a non-Postgres bind.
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


def test_backfill_sql_selects_legacy_parents_and_updates_by_run_id() -> None:
    module = _load_migration()
    assert module.CHILD_TABLES == ("run_attempts", "run_evidence", "run_node_outputs")
    assert module._MIN_UUID == "00000000-0000-0000-0000-000000000000"

    select_sql = module._LEGACY_RUN_BATCH_SQL.text
    assert "id > CAST(:after_id AS uuid)" in select_sql
    # Only legacy-unowned runs whose parent has no team are selected; a run whose
    # parent has a team is never touched.
    assert "owner_team_id IS NULL" in select_sql
    assert "owner_unresolved IS TRUE" in select_sql
    assert "ORDER BY id" in select_sql
    assert "LIMIT CAST(:batch AS integer)" in select_sql

    for table, statement in module._MARK_CHILD_STATEMENTS:
        sql = statement.text
        assert f"UPDATE public.{table}" in sql
        assert "SET owner_unresolved = TRUE" in sql
        assert "run_id = ANY(string_to_array(:run_ids, ',')::uuid[])" in sql
        # Idempotent and resumable: only NULL rows are stamped, so a second run
        # matches nothing.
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
    # Three child tables per batch, two non-empty batches.
    assert len(update_calls) == 6
    assert [params["run_ids"] for text, params in update_calls if "run_attempts" in text] == [
        f"{first[0]},{first[1]}",
        str(second[0]),
    ]
    assert counts == dict.fromkeys(module.CHILD_TABLES, 2)
