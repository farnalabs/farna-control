"""Architecture tests for the migration compatibility gate (FAR-3131).

The gate classifies only the migrations a pull request ADDS. These tests drive
the classifier directly against a static fixture pair under
``fixtures/migration_gate/`` so the discrimination is proven without touching
the real migration chain, a database or git:

* an additive pair passes;
* a pair that renames a column is rejected;
* a pair that drops a column is rejected;
* an unannotated ``op.execute`` is rejected;
* a data-only ``op.execute`` with trailing DDL is rejected;
* a ``CREATE OR REPLACE`` declared additive-sql is rejected;
* casted-literal server defaults pass.

The canonical command-line self-test lives in ``scripts/migration_gate.py``
(``--self-test``); this wrapper keeps the same contract inside the backend
architecture suite.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "migration_gate"
REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_gate():
    gate_path = REPO_ROOT / "scripts" / "migration_gate.py"
    spec = importlib.util.spec_from_file_location("migration_gate_under_test", gate_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {gate_path}")
    module = importlib.util.module_from_spec(spec)
    # Register before execution so dataclass introspection can resolve the module.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GATE = _load_gate()


def _added_violations(head_dir: str):
    """Classify files present in *head_dir* but not in the base fixture dir."""
    base_names = {path.name for path in (FIXTURES / "base").glob("*.py")}
    violations = []
    for path in sorted((FIXTURES / head_dir).glob("*.py")):
        if path.name in base_names:
            continue
        violations.extend(GATE.classify_file(path))
    return violations


def test_additive_pair_passes() -> None:
    violations = _added_violations("head_additive")
    assert not violations


def test_rename_is_rejected() -> None:
    operations = {violation.operation for violation in _added_violations("head_bad_rename")}
    assert "alter_column" in operations


def test_drop_is_rejected() -> None:
    operations = {violation.operation for violation in _added_violations("head_bad_drop")}
    assert "drop_column" in operations


def test_unannotated_execute_is_rejected() -> None:
    operations = {violation.operation for violation in _added_violations("head_unannotated")}
    assert "op.execute" in operations


def test_data_only_with_trailing_ddl_is_rejected() -> None:
    violations = _added_violations("head_bad_data_only_ddl")
    assert [violation.operation for violation in violations] == ["op.execute"]
    assert "DROP" in violations[0].detail


def test_create_or_replace_is_rejected() -> None:
    violations = _added_violations("head_bad_create_or_replace")
    assert [violation.operation for violation in violations] == ["op.execute"]
    assert "CREATE OR REPLACE" in violations[0].detail.upper()


def test_cast_literal_server_default_is_accepted() -> None:
    assert not _added_violations("head_cast_literal_default")


def test_rejected_violation_names_file_operation_and_remedy() -> None:
    violations = _added_violations("head_bad_rename")
    rendered = violations[0].render()
    assert "0351_rename.py" in rendered
    assert "alter_column" in rendered
    assert "remedy:" in rendered


def test_cli_self_test_discriminates() -> None:
    assert GATE.run_self_test() == 0
