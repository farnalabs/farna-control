"""Focused unit coverage for migration 0386 (Eval -> Check R1 expand-only).

The Postgres DDL cannot run in the unit tier. These tests exercise the
migration module against the migration gate's recording stand-in and assert the
properties the R1 compatibility migration must guarantee:

* it passes the expand-only migration classifier and registers no upgrade stop;
* it adds the seven new tables, the new referencing columns (all nullable), and
  never renames/drops/alters a legacy table, column, constraint or trigger;
* it backfills new rows and columns idempotently and installs bidirectional
  row-mirror, column-pair, JSON-key, evidence-vocabulary and tenant triggers;
* it creates RLS policies / grants / owners for the new tables;
* downgrade removes only R1-added objects and leaves legacy objects untouched.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from farna.migration_gate import classify_file, classify_stop
from farna.migration_gate.classifier import _find_contraction, _run_upgrade

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0386_eval_to_check_rename.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0386_eval_to_check_rename", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade_ops() -> tuple[ModuleType, list[Any]]:
    module = _load_migration()
    _revision, ops = _run_upgrade(_MIGRATION_PATH)
    return module, ops


def _upgrade_sql(ops: list[Any]) -> str:
    return "\n".join(str(op.args[0]) for op in ops if op.name == "execute")


def _create_table_columns(ops: list[Any], table: str) -> set[str]:
    for op in ops:
        if op.name == "create_table" and op.args[0] == table:
            return {column.name for column in op.args[1:] if hasattr(column, "name")}
    raise AssertionError(f"missing create_table for {table}")


class _DowngradeOp:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.dropped_tables: list[str] = []
        self.dropped_columns: list[tuple[str, str]] = []

    def execute(self, sql: str) -> None:
        self.sql.append(sql)

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.dropped_columns.append((table_name, column_name))

    def drop_table(self, table_name: str) -> None:
        self.dropped_tables.append(table_name)


def test_revision_and_down_revision_continue_the_single_head() -> None:
    module = _load_migration()

    assert module.revision == "0386_eval_to_check_rename"
    assert module.down_revision == "0385_run_binding_snapshots"
    assert ("evals", "checks") in module._TABLE_RENAMES
    assert ("checks", "eval_suite_id", "check_suite_id") in module._COLUMN_RENAMES


def test_upgrade_is_expand_only_for_the_migration_gate() -> None:
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_upgrade_creates_the_seven_new_check_tables_and_no_rename_or_drop() -> None:
    module, ops = _upgrade_ops()
    operation_names = {op.name for op in ops}

    assert operation_names <= {"create_table", "create_index", "add_column", "execute"}
    created = {op.args[0] for op in ops if op.name == "create_table"}
    assert created == set(module._NEW_TABLES)
    assert created == {
        "checks",
        "check_suites",
        "check_datasets",
        "check_cases",
        "check_results",
        "check_backfill_violations",
        "check_suite_runs",
    }
    for table in created:
        columns = _create_table_columns(ops, table)
        assert columns
        assert all(not column.startswith("eval_") for column in columns)
    assert {"id", "organisation_id", "check_suite_id", "check_type", "config_json"} <= _create_table_columns(ops, "checks")
    assert {"id", "check_definition_id", "check_name", "check_type"} <= _create_table_columns(ops, "check_backfill_violations")
    assert {"id", "suite_id", "dataset_id", "baseline_run_id", "owner_unresolved"} <= _create_table_columns(ops, "check_suite_runs")

    sql = _upgrade_sql(ops)
    assert _find_contraction(sql) is None
    assert re.search(r"\bRENAME\b", sql, re.IGNORECASE) is None
    assert re.search(r"\bDROP\b", sql, re.IGNORECASE) is None
    assert re.search(r"\bTRUNCATE\b", sql, re.IGNORECASE) is None
    assert re.search(r"CREATE\s+OR\s+REPLACE", sql, re.IGNORECASE) is None
    assert re.search(r"SET\s+NOT\s+NULL", sql, re.IGNORECASE) is None


def test_upgrade_adds_only_nullable_new_columns_to_referencing_tables() -> None:
    module, ops = _upgrade_ops()
    added = {(op.args[0], op.args[1].name): op.args[1] for op in ops if op.name == "add_column"}

    expected = {
        ("policy_gates", "check_id"),
        ("policy_gate_decisions", "check_id"),
        ("policy_gate_decisions", "check_result_id"),
        ("trigger_event_findings", "check_id"),
        ("system_map_nodes", "check_id"),
        ("feedback_records", "check_gap"),
        ("triggers", "check_suite_id"),
        ("agents", "checks"),
        ("variant_groups", "degraded_checks"),
    }
    assert set(added) == expected
    for column in added.values():
        assert column.nullable is True
        assert column.server_default is None
    assert {(table, old, new) for table, old, new in module._SHARED_COLUMN_PAIRS} == {
        ("policy_gates", "eval_id", "check_id"),
        ("policy_gate_decisions", "eval_id", "check_id"),
        ("policy_gate_decisions", "eval_result_id", "check_result_id"),
        ("trigger_event_findings", "eval_id", "check_id"),
        ("system_map_nodes", "eval_id", "check_id"),
        ("feedback_records", "eval_gap", "check_gap"),
        ("triggers", "eval_suite_id", "check_suite_id"),
        ("agents", "evals", "checks"),
        ("variant_groups", "degraded_evals", "degraded_checks"),
    }


def test_upgrade_backfills_new_tables_and_columns_idempotently() -> None:
    module, ops = _upgrade_ops()
    sql = _upgrade_sql(ops)

    for old_table, new_table, _mapping in module._ROW_MIRROR_PAIRS:
        assert f"INSERT INTO public.{new_table} (" in sql
        assert f"FROM public.{old_table} AS o WHERE NOT EXISTS (SELECT 1 FROM public.{new_table} AS n WHERE n.id = o.id) ON CONFLICT (id) DO NOTHING" in sql  # noqa: S608  # nosec B608 - test assertion over module constants
    assert "UPDATE public.check_suite_runs AS c SET baseline_run_id = o.baseline_run_id FROM public.suite_runs AS o" in sql
    for table, old_col, new_col in module._SHARED_COLUMN_PAIRS:
        assert f"UPDATE public.{table} SET {new_col} = {old_col} WHERE {new_col} IS NULL AND {old_col} IS NOT NULL" in sql  # noqa: S608  # nosec B608 - test assertion over module constants
    assert "UPDATE public.pipelines SET graph_nodes_json = public.r1_dual_vocab_json(graph_nodes_json::jsonb)::json" in sql
    assert "UPDATE public.evidence SET key = 'check_' || substr(key, 6)" not in sql
    assert "UPDATE public.evidence SET subject_type = 'check'" not in sql


def test_upgrade_installs_compatibility_triggers_and_recursion_guards() -> None:
    module, ops = _upgrade_ops()
    sql = _upgrade_sql(ops)

    for old_table, new_table, _mapping in module._ROW_MIRROR_PAIRS:
        assert f"CREATE FUNCTION public.r1_sync_{old_table}_to_{new_table}() RETURNS trigger" in sql
        assert f"CREATE FUNCTION public.r1_sync_{new_table}_to_{old_table}() RETURNS trigger" in sql
        assert f"CREATE TRIGGER r1_sync_{old_table}_to_{new_table} AFTER INSERT OR UPDATE OR DELETE ON public.{old_table}" in sql
        assert f"CREATE TRIGGER r1_sync_{new_table}_to_{old_table} AFTER INSERT OR UPDATE OR DELETE ON public.{new_table}" in sql
    assert "ON CONFLICT (id) DO UPDATE SET" in sql
    assert "current_setting('app.r1_check_rename_sync', true) = 'on'" in sql
    assert "PERFORM set_config('app.r1_check_rename_sync', 'on', true)" in sql
    assert "PERFORM set_config('app.r1_check_rename_sync', 'off', true)" in sql
    assert "DELETE FROM public.checks WHERE id = OLD.id" in sql
    assert "DELETE FROM public.evals WHERE id = OLD.id" in sql

    for table, old_col, new_col in module._SHARED_COLUMN_PAIRS:
        assert "CREATE FUNCTION public.r1_sync_column_pair() RETURNS trigger" in sql
        assert f"CREATE TRIGGER r1_sync_pair_{table}_{new_col} BEFORE INSERT OR UPDATE ON public.{table}" in sql
        assert f"public.r1_sync_column_pair('{old_col}', '{new_col}')" in sql
    assert "jsonb_populate_record" in sql

    pair_fn = module._PAIR_SYNC_FUNCTION_SQL
    declare_block = pair_fn.split("DECLARE", 1)[1].split("BEGIN", 1)[0]
    assert "to_jsonb(OLD)" not in declare_block, "OLD is unassigned on BEFORE INSERT; never evaluate it in DECLARE"
    assert pair_fn.index("old_src := to_jsonb(OLD)") > pair_fn.index("RETURN NEW;\n    END IF;")

    assert "CREATE FUNCTION public.r1_sync_evidence_vocabulary() RETURNS trigger" in sql
    assert "CREATE TRIGGER r1_sync_evidence_vocabulary BEFORE INSERT OR UPDATE ON public.evidence" in sql
    assert "IF NEW.producer_type = 'check' THEN" in sql
    assert "NEW.producer_type := 'eval';" in sql
    assert "IF NEW.subject_type = 'check' THEN" in sql
    assert "NEW.subject_type := 'eval';" in sql
    assert "NEW.key LIKE 'check!_%' ESCAPE '!'" in sql
    assert "NEW.key := 'eval_' || substr(NEW.key, 7);" in sql
    assert "NEW.key LIKE 'eval!_%' ESCAPE '!'" not in sql

    for table, column, _col_type in module._JSON_SYNC_SPECS:
        assert f"CREATE FUNCTION public.r1_json_sync_{table}() RETURNS trigger" in sql
        assert f"CREATE TRIGGER r1_sync_json_{table} BEFORE INSERT OR UPDATE OF {column} ON public.{table}" in sql
    for old_key, new_key in module._JSON_KEYS:
        assert f"'{old_key}'" in sql
        assert f"'{new_key}'" in sql
    assert "CREATE FUNCTION public.r1_dual_vocab_json(doc jsonb) RETURNS jsonb" in sql

    assert "CREATE TRIGGER trg_check_results_check_id_tenant BEFORE INSERT OR UPDATE OF check_id, organisation_id ON public.check_results" in sql
    assert "public.enforce_same_organisation('checks', 'check_id')" in sql
    assert "CREATE TRIGGER trg_check_results_run_id_tenant BEFORE INSERT OR UPDATE OF run_id, organisation_id ON public.check_results" in sql
    assert "public.enforce_same_organisation('runs', 'run_id')" in sql
    assert "CREATE TRIGGER trg_system_map_nodes_check_id_tenant BEFORE INSERT OR UPDATE OF check_id, organisation_id ON public.system_map_nodes" in sql


def test_upgrade_installs_rls_grants_and_owner_posture_for_new_tables() -> None:
    module, ops = _upgrade_ops()
    sql = _upgrade_sql(ops)

    for table in module._ORG_POLICY_TABLES:
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY rls_org_isolation ON public.{table}" in sql
    for table in module._TEAM_POLICY_TABLES:
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY rls_team_isolation ON public.{table}" in sql
    for table in module._FORCE_RLS_TABLES:
        assert f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY" in sql
        assert f"ALTER TABLE public.{table} OWNER TO farna_control_migrate" in sql
    assert "ALTER TABLE public.check_results FORCE ROW LEVEL SECURITY" not in sql
    for table in module._NEW_TABLES:
        for role in module._APP_ROLES:
            assert f"GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.{table} TO {role}" in sql


def test_upgrade_adds_new_fk_constraints_not_valid_then_validates_and_indexes() -> None:
    _module, ops = _upgrade_ops()
    sql = _upgrade_sql(ops)

    for constraint, fragment in (
        ("fk_policy_gates_check_org", "ALTER TABLE public.policy_gates ADD CONSTRAINT fk_policy_gates_check_org FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE CASCADE NOT VALID"),
        ("fk_policy_gate_decisions_check_org", "ALTER TABLE public.policy_gate_decisions ADD CONSTRAINT fk_policy_gate_decisions_check_org FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE RESTRICT NOT VALID"),
        ("fk_trigger_event_findings_check_org", "ALTER TABLE public.trigger_event_findings ADD CONSTRAINT fk_trigger_event_findings_check_org FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE CASCADE NOT VALID"),
        ("system_map_nodes_check_id_fkey", "ALTER TABLE public.system_map_nodes ADD CONSTRAINT system_map_nodes_check_id_fkey FOREIGN KEY (check_id) REFERENCES public.checks (id) ON DELETE SET NULL NOT VALID"),
        ("fk_triggers_check_suite_id", "ALTER TABLE public.triggers ADD CONSTRAINT fk_triggers_check_suite_id FOREIGN KEY (check_suite_id) REFERENCES public.check_suites (id) ON DELETE RESTRICT NOT VALID"),
    ):
        assert fragment in sql
        assert f"VALIDATE CONSTRAINT {constraint}" in sql
    for index_name in (
        "uq_policy_gates_check_id_live",
        "uq_policy_gate_decisions_check_result_id",
        "ix_trigger_event_findings_check_id",
        "uq_trigger_event_findings_org_event_check",
        "ix_system_map_nodes_check_id",
        "ix_triggers_check_suite_id",
        "ix_variant_groups_degraded_checks",
    ):
        assert index_name in sql
    assert "ALTER TABLE public.trigger_event_findings ADD CONSTRAINT uq_trigger_event_findings_org_event_check UNIQUE USING INDEX uq_trigger_event_findings_org_event_check" in sql


def test_downgrade_removes_only_r1_added_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    fake = _DowngradeOp()
    monkeypatch.setattr(module, "op", fake)

    module.downgrade()

    assert set(fake.dropped_tables) == set(module._NEW_TABLES)
    assert set(fake.dropped_columns) == {
        ("variant_groups", "degraded_checks"),
        ("agents", "checks"),
        ("triggers", "check_suite_id"),
        ("feedback_records", "check_gap"),
        ("system_map_nodes", "check_id"),
        ("trigger_event_findings", "check_id"),
        ("policy_gate_decisions", "check_result_id"),
        ("policy_gate_decisions", "check_id"),
        ("policy_gates", "check_id"),
    }
    sql = "\n".join(fake.sql)
    assert "DROP TRIGGER IF EXISTS r1_sync_" in sql
    assert "DROP TRIGGER IF EXISTS trg_check_results_check_id_tenant" in sql
    assert "DROP TRIGGER IF EXISTS trg_system_map_nodes_check_id_tenant" in sql
    assert "trg_eval_results" not in sql
    assert "trg_system_map_nodes_eval_id_tenant" not in sql
    assert "DROP FUNCTION IF EXISTS public.r1_" in sql
    assert "DROP INDEX IF EXISTS uq_policy_gates_check_id_live" in sql
    assert "ALTER TABLE public.policy_gates DROP CONSTRAINT IF EXISTS fk_policy_gates_check_org" in sql
    assert "DROP TABLE" not in sql
    assert "DROP COLUMN" not in sql
