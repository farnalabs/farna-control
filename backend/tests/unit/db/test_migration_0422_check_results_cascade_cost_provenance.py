"""Migration 0422 adds check-results cascade and cost provenance columns."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0422_check_results_cascade_cost_provenance.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0422_check_results_cascade_cost_provenance", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_is_the_single_linear_head_and_expand_only() -> None:
    assert assert_single_linear_head(script_directory()) == "0422_check_results_cascade_cost_provenance"
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_and_downgrade_touch_the_expected_columns_and_constraint(monkeypatch) -> None:
    module = _load_migration()
    assert module.revision == "0422_check_results_cascade_cost_provenance"
    assert module.down_revision == "0421_definition_workspace_scope"

    calls: list[tuple[str, dict[str, object]]] = []

    def _record(name: str):
        def _inner(*args: object, **kwargs: object) -> None:
            calls.append((name, {"args": args, **kwargs}))

        return _inner

    monkeypatch.setattr(
        module,
        "op",
        SimpleNamespace(
            add_column=_record("add_column"),
            create_check_constraint=_record("create_check_constraint"),
            drop_constraint=_record("drop_constraint"),
            drop_column=_record("drop_column"),
            execute=_record("execute"),
        ),
    )

    module.upgrade()
    added = [call[1]["args"][1].name for call in calls if call[0] == "add_column"]
    assert added == ["question_set_hash", "escalated", "cost_basis", "estimated_cost_usd"]
    constraint = next(call[1] for call in calls if call[0] == "create_check_constraint")
    assert constraint["args"] == (
        "ck_check_results_cost_basis",
        "check_results",
        "cost_basis IS NULL OR cost_basis IN ('vendor_reported', 'provider_reported', 'unpriced')",
    )
    assert constraint["postgresql_not_valid"] is True
    assert ("execute", {"args": ("ALTER TABLE public.check_results VALIDATE CONSTRAINT ck_check_results_cost_basis",)}) in calls

    calls.clear()
    module.downgrade()
    assert [call[0] for call in calls] == ["drop_constraint", "drop_column", "drop_column", "drop_column", "drop_column"]
