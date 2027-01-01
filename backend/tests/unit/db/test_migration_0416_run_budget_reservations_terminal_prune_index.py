from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic import op

from farna.db.models.budget_reservation import RunBudgetReservation
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0416_run_budget_reservations_terminal_prune_index.py"
_EXPECTED_REVISION = "0416_run_budget_reservations_terminal_prune_index"
_EXPECTED_DOWN_REVISION = "0415_directory_checks"
_EXPECTED_PREDICATE = "state IN ('settled', 'released')"
_EXPECTED_EXPRESSION = "COALESCE(settled_at, created_at)"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0416_run_budget_reservations_terminal_prune_index", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _model_index(name: str) -> Any:
    matches = [index for index in RunBudgetReservation.__table__.indexes if index.name == name]
    assert len(matches) == 1
    return matches[0]


def test_revision_continues_the_current_head_and_passes_the_gate() -> None:
    migration = _load_migration()
    assert migration.revision == _EXPECTED_REVISION
    assert migration.down_revision == _EXPECTED_DOWN_REVISION
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_upgrade_creates_the_partial_terminal_prune_index(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    migration.upgrade()
    assert len(executed) == 1
    sql = executed[0]
    assert sql == migration.CREATE_INDEX_SQL
    assert sql.startswith("CREATE INDEX IF NOT EXISTS ix_run_budget_reservations_terminal_prune ON public.run_budget_reservations (COALESCE(settled_at, created_at)) WHERE ")
    assert sql.endswith(f"WHERE {_EXPECTED_PREDICATE}")
    assert "CONCURRENTLY" not in sql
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
    assert kwargs == {"table_name": "run_budget_reservations"}


def test_model_declares_the_same_index_expression_and_predicate() -> None:
    migration = _load_migration()
    index = _model_index(migration.INDEX_NAME)
    assert not list(index.columns)
    assert [expression.text for expression in index.expressions] == [_EXPECTED_EXPRESSION]
    assert index.dialect_options["postgresql"]["where"].text == _EXPECTED_PREDICATE
    assert index.dialect_options["sqlite"]["where"].text == _EXPECTED_PREDICATE
    assert migration.CREATE_INDEX_SQL.endswith(f"WHERE {_EXPECTED_PREDICATE}")
