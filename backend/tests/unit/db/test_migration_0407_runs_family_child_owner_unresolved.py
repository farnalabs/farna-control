"""0407 - legacy-unowned marker on the three runs-family child tables (ADR 070 Phase 1B).

Unit-level proof (no database):

* the revision continues the single linear migration head;
* the migration passes the expand-only classifier;
* ``upgrade`` adds one nullable, default-less column to each of the three child
  tables and marks legacy rows only in bounded, keyset-paginated batches;
* ``downgrade`` drops the three columns.

The real-Postgres backfill execution (seed a legacy run, a team-owned run and an
org-level run, upgrade, assert only the legacy run's children are marked) lives
in ``tests/integration/db/test_runs_family_owner_team.py``
(``test_0407_marks_children_of_legacy_runs_only``).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import op

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0407_runs_family_child_owner_unresolved.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0407_runs_family_child_owner_unresolved", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()

    assert module.revision == "0407_runs_family_child_owner_unresolved"
    assert module.down_revision == "0406_break_glass_function_ownership"
    head = assert_single_linear_head(script_directory())
    assert head == "0420_definition_workspace_scope"
    assert head == "0420_definition_workspace_scope"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_adds_a_nullable_column_to_each_child_table() -> None:
    module = _load_migration()
    assert module.CHILD_TABLES == ("run_attempts", "run_node_outputs", "run_evidence")

    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    upgrade_body = source.split("def upgrade() -> None:", 1)[1].split("def downgrade() -> None:", 1)[0]
    assert 'sa.Column("owner_unresolved", sa.Boolean(), nullable=True)' in upgrade_body
    assert "server_default" not in upgrade_body
    assert "op.drop_" not in upgrade_body
    assert "op.alter_column(" not in upgrade_body


def test_backfill_sql_is_bounded_legacy_only_and_resumable() -> None:
    module = _load_migration()
    sql = module._BACKFILL_SQL_TEMPLATE

    assert "r.owner_unresolved IS TRUE" in sql
    assert "r.owner_team_id IS NULL" in sql
    assert "r.id > CAST(:after_id AS uuid)" in sql
    assert "ORDER BY r.id" in sql
    assert "LIMIT CAST(:batch AS integer)" in sql
    assert "c.owner_unresolved IS NULL" in sql
    assert "SET owner_unresolved = TRUE" in sql
    assert "WHERE c.run_id = r.id" in sql


def test_downgrade_drops_the_three_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(op, "drop_column", lambda table, name: dropped.append((table, name)))

    module.downgrade()

    assert dropped == [
        ("run_evidence", "owner_unresolved"),
        ("run_node_outputs", "owner_unresolved"),
        ("run_attempts", "owner_unresolved"),
    ]


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _FakeBind:
    """Scripted bind: each execute call returns the next scripted batch."""

    def __init__(self, batches: list[list[tuple[Any, ...]]]) -> None:
        self._batches = batches
        self.calls: list[dict[str, Any]] = []

    def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        self.calls.append({"sql": str(statement), "params": dict(params)})
        return _FakeResult(self._batches.pop(0))


def test_backfill_table_iterates_bounded_batches_until_empty() -> None:
    module = _load_migration()
    bind = _FakeBind(
        [
            [("00000000-0000-0000-0000-0000000000aa",), ("00000000-0000-0000-0000-0000000000bb",)],
            [("00000000-0000-0000-0000-0000000000cc",)],
            [],
        ]
    )

    marked = module._backfill_table(bind, "run_attempts")  # type: ignore[arg-type]  # fake bind stands in for sa.Connection

    assert marked == 3
    assert [call["params"]["after_id"] for call in bind.calls] == [
        module._MIN_UUID,
        "00000000-0000-0000-0000-0000000000bb",
        "00000000-0000-0000-0000-0000000000cc",
    ]
    assert all(call["params"]["batch"] == module._BATCH_SIZE for call in bind.calls)
    assert all("public.run_attempts" in call["sql"] for call in bind.calls)


def test_upgrade_adds_columns_and_backfills_each_child_table(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    added: list[tuple[str, str, bool | None]] = []
    monkeypatch.setattr(op, "add_column", lambda table, column: added.append((table, column.name, column.nullable)))
    bind = _FakeBind([[], [], []])
    monkeypatch.setattr(op, "get_bind", lambda: bind)

    module.upgrade()

    assert added == [
        ("run_attempts", "owner_unresolved", True),
        ("run_node_outputs", "owner_unresolved", True),
        ("run_evidence", "owner_unresolved", True),
    ]
    assert len(bind.calls) == 3
    for table, call in zip(module.CHILD_TABLES, bind.calls, strict=True):
        assert f"public.{table}" in call["sql"]
