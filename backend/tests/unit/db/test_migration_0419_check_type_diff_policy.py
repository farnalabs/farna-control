"""Migration 0419 widens ``ck_checks_type`` to admit ``diff_policy``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from farna.db.models.check import CHECK_TYPE_VALUES
from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0419_check_type_diff_policy.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0419_check_type_diff_policy", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()
    assert module.revision == "0419_check_type_diff_policy"
    assert module.down_revision == "0418_guardrail_evasion_measurements"
    assert assert_single_linear_head(script_directory()) == "0419_check_type_diff_policy"
    assert not classify_file(_MIGRATION_PATH)


def test_widened_vocabulary_matches_the_model_constant() -> None:
    module = _load_migration()
    for value in CHECK_TYPE_VALUES:
        assert f"'{value}'" in module.WIDENED_TYPE_CHECK
    assert "'diff_policy'" in module.WIDENED_TYPE_CHECK
    assert "'diff_policy'" not in module.PREVIOUS_TYPE_CHECK


def test_widened_predicate_accepts_diff_policy_and_rejects_unknown() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TABLE checks_probe (check_type TEXT NOT NULL, CONSTRAINT ck_probe CHECK ({module.WIDENED_TYPE_CHECK}))")
        conn.exec_driver_sql("INSERT INTO checks_probe (check_type) VALUES (?)", ("diff_policy",))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO checks_probe (check_type) VALUES (?)", ("bogus",))
    engine.dispose()
