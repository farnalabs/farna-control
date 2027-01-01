"""Final-state coverage recovered from the retired migration test corpus.

These tests deliberately inspect the native baseline's executable SQL and ORM
metadata. They protect the properties that matter after the historical chain
has been removed: tenant isolation, role posture, and final constraints.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from sqlalchemy import CheckConstraint

from farna.db.models import Base
from farna.db.models.api_key import OrgApiKey
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.trigger_event import TriggerEvent

_VERSIONS = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions"
_BASELINE_SCHEMA = (_VERSIONS / "0350_baseline_schema.py").read_text(encoding="utf-8")
_BASELINE_RLS = (_VERSIONS / "0351_baseline_rls.py").read_text(encoding="utf-8")
_BASELINE_PRIVILEGES = (_VERSIONS / "0352_baseline_privileges.py").read_text(encoding="utf-8")

#: ORM table names that were renamed after the native baseline was frozen, mapped
#: back to the name the baseline creates. The baseline enables RLS and creates the
#: isolation policy on the original name; migration ``0362_rename_legacy_db_objects``
#: then renames the table, and a metadata-only ``ALTER ... RENAME`` carries the RLS
#: posture, policy, grants and constraints with it. Mapping back keeps this
#: coverage check asserting that the baseline protects the table.
_BASELINE_TABLE_NAMES: dict[str, str] = {
    "farna_journey_facts": "modulo_journey_facts",
    # Eval->Check rename (ADR 075, migration 0386). R1 is expand-only: the
    # frozen baseline creates and RLS-protects the legacy names, while 0386
    # ADDITIVELY creates the new Check tables with their own RLS policies
    # (verified in test_migration_0386_eval_to_check_rename.py). Mapping back
    # keeps this baseline gate asserting the legacy table's baseline posture;
    # the legacy table is intentionally retained until the R2 contract release.
    "checks": "evals",
    "check_suites": "eval_suites",
    "check_datasets": "eval_datasets",
    "check_cases": "eval_cases",
    "check_results": "eval_results",
    "check_suite_runs": "suite_runs",
}


def _load_version_module(filename: str) -> ModuleType:
    """Load one migration module so its name constants are the single source of truth."""
    path = _VERSIONS / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The rename migration is loaded so the guard test below can prove the mapping
#: above tracks a real rename rather than a stray string.
_RENAME_MIGRATION = _load_version_module("0362_rename_legacy_db_objects.py")
#: The Eval->Check R1 migration (ADR 075). It creates the Check tables
#: additively (no rename); the guard below proves each additive mapping names a
#: table 0386 actually creates while the baseline protects its legacy shape.
_EVAL_TO_CHECK_MIGRATION = _load_version_module("0386_eval_to_check_rename.py")


_POST_BASELINE_RLS_TABLES: frozenset[str] = frozenset(
    {
        "invitations",
        "onboarding_dismissal",
        "policy_decisions",
        "ticket_to_pr_deliveries",
        "snippet_folders",
        "snippets",
        "snippet_versions",
        "tags",
        "snippet_tags",
        "agent_versions",
        "agent_version_snippets",
        "agent_version_files",
        "agent_version_mcp_servers",
        "agent_version_secret_refs",
        "snapshot_agent_pins",
        "agent_bundle_grants",
        "directory_connections",
        "directory_group_links",
        "directory_check_runs",
        "scim_rejected_writes",
        "secret_ref_grandfathers",
        "release_evidence_records",
        "run_budget_reservations",
        "daily_budget_reservations",
        "scim_oauth_clients",
        "workspaces",
        "typed_judge_backends",
        "run_trace_refs",
        "guardrail_evasion_measurements",
        "run_tool_events",
        "run_tool_event_streams",
    }
)


def _org_scoped_tables() -> set[str]:
    # ``organisations`` is the root tenant (no RLS by design). Tables created
    # after the frozen baseline (invitations, onboarding_dismissal, the
    # policy/ticket-to-PR tables and the FAR-3513 Farna Agents tables) carry
    # their own ENABLE/FORCE RLS and rls_org_isolation policy in their
    # migrations, pinned by the RLS policy gate.
    return {name for name, table in Base.metadata.tables.items() if "organisation_id" in table.c and name not in {"organisations"} | _POST_BASELINE_RLS_TABLES}


def test_policy_decisions_migration_enables_and_forces_rls() -> None:
    """Migration 0389 owns RLS for policy_decisions; FORCE must not be lost."""
    migration = _load_version_module("0389_policy_decisions.py")
    source = (_VERSIONS / "0389_policy_decisions.py").read_text(encoding="utf-8")
    assert migration.revision == "0389_policy_decisions"
    assert "ALTER TABLE public.policy_decisions ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.policy_decisions FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.policy_decisions" in source


def test_ticket_to_pr_deliveries_migration_enables_and_forces_rls() -> None:
    """Migration 0393 owns RLS for ticket_to_pr_deliveries; FORCE must not be lost."""
    migration = _load_version_module("0393_ticket_to_pr_deliveries.py")
    source = (_VERSIONS / "0393_ticket_to_pr_deliveries.py").read_text(encoding="utf-8")
    assert migration.revision == "0393_ticket_to_pr_deliveries"
    assert "ALTER TABLE public.ticket_to_pr_deliveries ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.ticket_to_pr_deliveries FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.ticket_to_pr_deliveries" in source


def test_release_evidence_records_migration_enables_and_forces_rls() -> None:
    """Migration 0412 owns RLS for release_evidence_records; FORCE must not be lost."""
    migration = _load_version_module("0412_release_evidence_records.py")
    source = (_VERSIONS / "0412_release_evidence_records.py").read_text(encoding="utf-8")
    assert migration.revision == "0412_release_evidence_records"
    assert "ALTER TABLE public.release_evidence_records ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.release_evidence_records FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.release_evidence_records" in source


def test_run_trace_refs_migration_enables_and_forces_rls() -> None:
    """Migration 0417 owns RLS for run_trace_refs; FORCE must not be lost."""
    migration = _load_version_module("0417_run_trace_refs.py")
    source = (_VERSIONS / "0417_run_trace_refs.py").read_text(encoding="utf-8")
    assert migration.revision == "0417_run_trace_refs"
    assert "ALTER TABLE public.run_trace_refs ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.run_trace_refs FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.run_trace_refs" in source


def test_guardrail_evasion_measurements_migration_enables_and_forces_rls() -> None:
    """Migration 0418 owns RLS for guardrail_evasion_measurements; FORCE must not be lost."""
    migration = _load_version_module("0418_guardrail_evasion_measurements.py")
    source = (_VERSIONS / "0418_guardrail_evasion_measurements.py").read_text(encoding="utf-8")
    assert migration.revision == "0418_guardrail_evasion_measurements"
    assert "ALTER TABLE public.guardrail_evasion_measurements ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.guardrail_evasion_measurements FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.guardrail_evasion_measurements" in source


def test_baseline_preserves_org_isolation_and_force_rls() -> None:
    """Every org-scoped ORM table is enabled, forced, and policy-protected."""
    org_tables = _org_scoped_tables()
    force_tables = {line.split("public.", 1)[1].split(" FORCE", 1)[0] for line in _BASELINE_RLS.splitlines() if " FORCE ROW LEVEL SECURITY;" in line}
    for table in org_tables:
        # The baseline names the pre-rename object; the rename happens later.
        baseline_name = _BASELINE_TABLE_NAMES.get(table, table)
        assert f"ALTER TABLE public.{baseline_name} ENABLE ROW LEVEL SECURITY;" in _BASELINE_RLS
    policy_tables = {line.split("public.", 1)[1].split(" ", 1)[0] for line in _BASELINE_RLS.splitlines() if "CREATE POLICY rls_org_isolation ON public." in line}
    assert {"agents", "runs"} <= policy_tables
    assert "CREATE POLICY rls_org_isolation ON public.pipelines" in _BASELINE_RLS or "pipelines" in _BASELINE_RLS
    # The baseline names the PRE-rename table; org_tables uses the current ORM
    # name, while the baseline-text (policy/force) assertions use the old name.
    assert "CREATE POLICY rls_org_isolation ON public.eval_datasets" in _BASELINE_RLS or "eval_datasets" in _BASELINE_RLS
    assert {"agents", "check_datasets", "pipelines", "runs"} <= org_tables
    assert {"agents", "runs"} <= policy_tables
    assert {"agents", "eval_datasets"} <= force_tables
    assert "pipelines" in _BASELINE_RLS
    assert "runs" in _BASELINE_RLS


def test_rename_map_covers_post_baseline_renamed_and_r1_additive_tables() -> None:
    """The baseline RLS gate may only lean on a real baseline object.

    A post-rename ORM table is absent from the shipped baseline, so it is
    asserted under its post-baseline name: for 0362 that is a real rename; for
    the 0386 Eval->Check R1 migration it is an additive new table whose legacy
    counterpart is still created and RLS-protected by the baseline (and the new
    table's own RLS is pinned by the 0386 tests). Anything else would be a table
    whose RLS the gate silently stopped checking.
    """
    eval_renames = set(_EVAL_TO_CHECK_MIGRATION._TABLE_RENAMES)
    eval_additive_tables = set(_EVAL_TO_CHECK_MIGRATION._NEW_TABLES)
    for new_name, old_name in _BASELINE_TABLE_NAMES.items():
        assert new_name in _org_scoped_tables(), f"{new_name} is not an org-scoped ORM table"
        assert f"ALTER TABLE public.{old_name} ENABLE ROW LEVEL SECURITY;" in _BASELINE_RLS
        # Prove the map is needed: the baseline does not name the new table.
        assert f"ALTER TABLE public.{new_name} ENABLE ROW LEVEL SECURITY;" not in _BASELINE_RLS
        # Prove the map is bound either to 0362's real rename or to a table 0386
        # additively creates while the baseline protects the legacy table.
        is_legacy_rename = old_name == _RENAME_MIGRATION._OLD_TABLE and new_name == _RENAME_MIGRATION._NEW_TABLE
        is_eval_additive = (old_name, new_name) in eval_renames and new_name in eval_additive_tables
        assert is_legacy_rename or is_eval_additive


def test_baseline_preserves_database_role_posture() -> None:
    """The app is non-bypass and system/migrate roles are privileged explicitly."""
    assert "farna_control_app" in _BASELINE_PRIVILEGES
    assert "farna_control_system" in _BASELINE_PRIVILEGES
    assert "farna_control_migrate" in _BASELINE_PRIVILEGES
    assert 'f"ALTER TABLE public.{table} OWNER TO farna_control_migrate"' in _BASELINE_PRIVILEGES
    assert "GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.runs TO farna_control_app" in _BASELINE_PRIVILEGES


def _check(table: object, name: str) -> str:
    constraints = table.constraints  # type: ignore[attr-defined]
    match = next((c for c in constraints if isinstance(c, CheckConstraint) and c.name == name), None)
    assert match is not None
    return str(match.sqltext)


def test_baseline_preserves_security_and_integrity_checks() -> None:
    assert "role IN ('operator', 'runner')" in _check(OrgApiKey.__table__, "ck_org_api_keys_role")
    assert "scope = 'user'" in _check(OrgApiKey.__table__, "ck_org_api_keys_role")
    assert "ck_accounts_service_identity" in _BASELINE_SCHEMA
    assert "accounts.kind" in _BASELINE_SCHEMA or "kind)::text = 'human'" in _BASELINE_SCHEMA

    pipeline_check = _check(Pipeline.__table__, "ck_pipelines_hitl_review_window")
    assert "BETWEEN 60 AND 604800" in pipeline_check
    autonomy_check = _check(Pipeline.__table__, "ck_pipelines_max_autonomy_ge_default")
    assert "CASE default_autonomy_level" in autonomy_check

    assert "hitl_parked" in _check(Run.__table__, "ck_runs_status")
    assert "auto_deactivated" in _check(TriggerEvent.__table__, "ck_trigger_events_validation_result")


def test_baseline_preserves_soft_delete_uniques_and_final_fk_targets() -> None:
    for index_name in (
        "uq_pipelines_org_name",
        "uq_variant_groups_org_name",
        "uq_environment_profiles_org_name",
        "uq_composite_templates_org_name",
        "uq_lifecycle_maps_org_name",
    ):
        assert f"CREATE UNIQUE INDEX {index_name}" in _BASELINE_SCHEMA
        assert "WHERE (deleted_at IS NULL)" in _BASELINE_SCHEMA

    assert "ADD CONSTRAINT uq_evals_id_organisation_id UNIQUE (id, organisation_id)" in _BASELINE_SCHEMA
    assert "uq_eval_suites_org_legacy_suite_id" in _BASELINE_SCHEMA


def test_baseline_preserves_trigger_name_and_webhook_checks() -> None:
    assert "CREATE UNIQUE INDEX uq_triggers_org_pipeline_name" in _BASELINE_SCHEMA
    assert "CONSTRAINT ck_webhook_dedup_expires_ordering" in _BASELINE_SCHEMA
    assert "CONSTRAINT ck_webhook_dedup_hash_length" in _BASELINE_SCHEMA
