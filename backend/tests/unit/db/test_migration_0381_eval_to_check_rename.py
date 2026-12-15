"""Focused coverage for migration 0381 (Eval->Check rename, ADR 075).

The Postgres-only DDL cannot run in the unit tier, but the parts that caused
review blocking findings are pure Python or observable through the recorded
statement stream and are pinned here:

* data backfills run before CHECK constraints are recreated, in both upgrade
  and downgrade (so ``ADD CONSTRAINT`` never validates an un-migrated row);
* constraint/index renaming is whole-token, leaving unrelated identifiers such
  as ``ck_policy_gates_evaluation_mode`` and
  ``ix_eval_results_org_evaluated_at`` intact, and downgrade leaves the
  pre-existing ``ix_suite_runs_active_check`` untouched;
* every raw ``conn.execute`` call carries a ``# migration-gate:`` class.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0381_eval_to_check_rename.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0381_eval_to_check_rename", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResult:
    def scalar(self) -> int:
        return 1


class _FakeConn:
    def __init__(self, events: list[tuple[str, str]]) -> None:
        self.events = events

    def execute(self, statement: Any, _params: Any = None) -> _FakeResult:
        self.events.append(("sql", str(statement)))
        return _FakeResult()


class _FakeOp:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def get_bind(self) -> _FakeConn:
        return self._conn


def _recording_migration(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, list[tuple[str, str]]]:
    module = _load_migration()
    events: list[tuple[str, str]] = []
    conn = _FakeConn(events)
    monkeypatch.setattr(module, "op", _FakeOp(conn))

    def record_check_value(_conn: Any, _table: str, constraint: str, _old: str, _new: str) -> None:
        events.append(("check_value", constraint))

    monkeypatch.setattr(module, "_replace_check_value", record_check_value)
    return module, events


def test_revision_and_down_revision_continue_the_single_head() -> None:
    module = _load_migration()

    assert module.revision == "0381_eval_to_check_rename"
    assert module.down_revision == "0380_pipeline_create_idempotency"
    assert ("evals", "checks") in module._TABLE_RENAMES
    assert ("checks", "eval_type", "check_type") in module._COLUMN_RENAMES


def test_upgrade_backfills_before_recreating_check_constraints(monkeypatch: pytest.MonkeyPatch) -> None:
    module, events = _recording_migration(monkeypatch)

    module.upgrade()

    check_positions = [index for index, event in enumerate(events) if event[0] == "check_value"]
    assert len(check_positions) == 4
    first_constraint_rewrite = check_positions[0]
    updates = [(index, sql) for index, (kind, sql) in enumerate(events) if kind == "sql" and sql.lstrip().upper().startswith("UPDATE")]
    assert updates
    assert all(index < first_constraint_rewrite for index, _sql in updates)

    backfills = "\n".join(sql for _index, sql in updates)
    assert "status='check_failed'" in backfills
    assert "primitive_type='check'" in backfills
    assert "producer_type='check'" in backfills
    assert "subject_type='check'" in backfills


def test_downgrade_backfills_before_recreating_check_constraints(monkeypatch: pytest.MonkeyPatch) -> None:
    module, events = _recording_migration(monkeypatch)

    module.downgrade()

    check_positions = [index for index, event in enumerate(events) if event[0] == "check_value"]
    assert len(check_positions) == 4
    first_constraint_rewrite = check_positions[0]
    updates = [(index, sql) for index, (kind, sql) in enumerate(events) if kind == "sql" and sql.lstrip().upper().startswith("UPDATE")]
    assert updates
    assert all(index < first_constraint_rewrite for index, _sql in updates)

    backfills = "\n".join(sql for _index, sql in updates)
    assert "status='eval_failed'" in backfills
    assert "primitive_type='eval'" in backfills
    assert "producer_type='eval'" in backfills
    assert "subject_type='eval'" in backfills


def test_upgrade_recreates_tenant_triggers_with_check_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    module, events = _recording_migration(monkeypatch)

    module.upgrade()

    sqls = "\n".join(sql for kind, sql in events if kind == "sql")
    assert "trg_check_results_check_id_tenant" in sqls
    assert "trg_check_results_run_id_tenant" in sqls
    assert "trg_system_map_nodes_check_id_tenant" in sqls
    assert "enforce_same_organisation(''checks'', ''check_id'')" in sqls
    assert "trg_eval_results_eval_id_tenant" in sqls


def test_downgrade_recreates_tenant_triggers_with_eval_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    module, events = _recording_migration(monkeypatch)

    module.downgrade()

    sqls = "\n".join(sql for kind, sql in events if kind == "sql")
    assert "trg_eval_results_eval_id_tenant" in sqls
    assert "trg_system_map_nodes_eval_id_tenant" in sqls
    assert "enforce_same_organisation(''evals'', ''eval_id'')" in sqls
    assert "trg_check_results_check_id_tenant" in sqls


def test_upgrade_token_renames_only_whole_entity_tokens() -> None:
    module = _load_migration()
    replacements = module._OBJECT_RENAMES_UPGRADE

    assert module._rename_object_name("ck_evals_type", replacements) == "ck_checks_type"
    assert module._rename_object_name("ck_eval_datasets_visibility", replacements) == "ck_check_datasets_visibility"
    assert module._rename_object_name("fk_eval_results_eval_org", replacements) == "fk_check_results_check_org"
    assert module._rename_object_name("ix_variant_groups_degraded_evals", replacements) == "ix_variant_groups_degraded_checks"
    # Unrelated identifiers that merely share a prefix must survive untouched.
    assert module._rename_object_name("ck_policy_gates_evaluation_mode", replacements) == "ck_policy_gates_evaluation_mode"
    assert module._rename_object_name("ix_eval_results_org_evaluated_at", replacements) == "ix_check_results_org_evaluated_at"
    assert module._rename_object_name("ix_suite_runs_active_check", replacements) == "ix_suite_runs_active_check"


def test_downgrade_token_rename_reverses_without_touching_preexisting_check_index() -> None:
    module = _load_migration()
    replacements = module._OBJECT_RENAMES_DOWNGRADE
    exclude = module._PRE_EXISTING_CHECK_NAMES

    assert module._rename_object_name("ix_check_results_org_evaluated_at", replacements, exclude=exclude) == "ix_eval_results_org_evaluated_at"
    assert module._rename_object_name("uq_checks_id_organisation_id", replacements, exclude=exclude) == "uq_evals_id_organisation_id"
    assert module._rename_object_name("ix_suite_runs_active_check", replacements, exclude=exclude) == "ix_suite_runs_active_check"
    assert "ix_suite_runs_active_check" in exclude


def test_rename_sql_uses_token_boundaries_and_downgrade_excludes_active_check(monkeypatch: pytest.MonkeyPatch) -> None:
    module, events = _recording_migration(monkeypatch)

    module.downgrade()

    rename_sqls = [sql for kind, sql in events if kind == "sql" and "regexp_replace(nn" in sql]
    assert len(rename_sqls) == 2
    for sql in rename_sqls:
        assert "(^|_)checks(?=_|$)" in sql
        assert "(^|_)check(?=_|$)" in sql
        assert "regexp_replace(nn" in sql
        assert "ix_suite_runs_active_check" in sql


def test_every_raw_execute_call_has_a_migration_gate_class() -> None:
    lines = _MIGRATION_PATH.read_text(encoding="utf-8").splitlines()
    execute_lines = [index for index, line in enumerate(lines) if "conn.execute(" in line]
    assert execute_lines
    for index in execute_lines:
        classified = "migration-gate:" in lines[index]
        probe = index - 1
        while not classified and probe >= 0 and lines[probe].strip().startswith("#"):
            classified = "migration-gate:" in lines[probe]
            probe -= 1
        assert classified, f"unclassified raw SQL at line {index + 1}: {lines[index].strip()}"


def test_downgrade_restores_check_json_keys_to_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    params_seen: list[dict[str, str]] = []

    class _ParamConn:
        def execute(self, statement: Any, params: Any = None) -> _FakeResult:
            if params:
                params_seen.append(params)
            return _FakeResult()

    class _ParamOp:
        def get_bind(self) -> _ParamConn:
            return _ParamConn()

    monkeypatch.setattr(module, "op", _ParamOp())

    module.downgrade()

    pairs = {(entry["old"], entry["new"]) for entry in params_seen if "old" in entry and "new" in entry}
    expected_keys = ("check_definitions", "check_condition", "check_name", "check_before_interrupt")
    for key in expected_keys:
        old_key = f'"{key}"'
        new_key = f'"{key.replace("check", "eval", 1)}"'
        assert (old_key, new_key) in pairs
    assert all(old != new for old, new in pairs)
