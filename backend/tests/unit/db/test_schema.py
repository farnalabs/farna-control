from farna.db.models import Base

# Tables DELIBERATELY exempt from the "every resource table carries an
# ``organisation_id`` column" rule. Membership is PINNED by
# ``test_org_scoped_exempt_tables_is_pinned`` below (mirroring
# ``test_rls_coverage.py``'s ``test_organisations_table_is_the_only_exclusion``):
# adding a table here is a deliberate, reviewable act, never a silent escape.
_ORG_SCOPED_EXEMPT_TABLES: frozenset[str] = frozenset(
    {
        # Root tenant entity — read before an org context exists.
        "organisations",
        "accounts",
        "system_config",
        # system_audit_events (FAR-1517) is the org-independent durable ledger:
        # it records the org id as a PLAIN ``org_id`` value on purpose, because
        # the organisation_id column is exactly what the RLS regime and the ORM
        # tenant filter key on, and both must not scope the record out once the
        # org is gone.
        "system_audit_events",
        "tier_catalog",
        "feature_flag_catalog",
        # collection_install_entity is the per-entity child of the org-scoped
        # collection_install table; access is always via the parent's
        # install_id, so it deliberately carries no organisation_id of its own.
        "collection_install_entity",
        # licence_gate_baselines / _waivers / _verdicts (FAR-2935) are
        # aggregate children of the org-scoped collection_install table, the
        # same shape as collection_install_entity: every read resolves the
        # install under the caller's organisation context first, so they carry
        # no organisation_id of their own.
        "licence_gate_baselines",
        "licence_gate_verdicts",
        "licence_gate_waivers",
        # continuous_improvement_findings / _coverage (FAR-2939) are aggregate
        # children of the org-scoped ``pipelines`` row, the same shape as the
        # licence-gate records: every read/write resolves the pipeline under the
        # caller's organisation context first, so they carry no organisation_id
        # of their own.
        "continuous_improvement_findings",
        "continuous_improvement_coverage",
        # run_events (FAR-3134) is an aggregate child of the org-scoped ``runs``
        # row: every read resolves the parent run under the caller's
        # organisation context first, then filters by ``run_id``.
        "run_events",
        # observation_captures is an aggregate child of the org-scoped ``runs``
        # row: every read resolves the parent run under the caller's
        # organisation context first, then filters by ``run_id``.
        "observation_captures",
        # detection_only_outputs (FLOOR-03) is an aggregate child of the
        # org-scoped ``runs`` row: every read resolves the parent run under the
        # caller's organisation context first, then filters by ``run_id``.
        "detection_only_outputs",
        # run_binding_snapshots (SNAP-01) is an immutable aggregate child of the
        # org-scoped ``runs`` row: every read resolves the parent run under the
        # caller's organisation context first, then filters by ``run_id``.
        "run_binding_snapshots",
        # organisation_cost_state (FAR-1833) is a one-row-per-org child keyed by
        # ``org_id`` (its primary key), not ``organisation_id``, so it is outside
        # the generic organisation_id sweep. It STILL enables its own ``org_id``
        # RLS policy (migration 0321) — the exemption here is about the column
        # name, not the tenancy posture.
        "organisation_cost_state",
        # schema_release (FAR-3204) is instance-wide schema provenance: a
        # single row recording the release whose image produced the schema. It
        # is stamped by the migration owner and read by the upgrade preflight
        # before any org context exists, so it carries no organisation_id and
        # deliberately has no RLS.
        "schema_release",
        "login_lockouts",
        # unattributed_error_aggregates (FAR-3752) is the instance-global
        # dedupe counter for pre-auth (unattributed) errors: it carries no
        # organisation_id, RLS is enabled with no tenant policy so the app role
        # is denied, and only the system-role system-admin read touches it.
        "unattributed_error_aggregates",
    }
)


def test_org_scoped_exempt_tables_is_pinned() -> None:
    """Pin the exact organisation_id-exemption set.

    A future addition to the exemption set must be deliberate (and reviewed),
    never a silent way to dodge the organisation_id contract — the same guard
    style as ``test_rls_coverage.py::test_organisations_table_is_the_only_exclusion``.
    """
    assert sorted(_ORG_SCOPED_EXEMPT_TABLES) == [
        "accounts",
        "collection_install_entity",
        "continuous_improvement_coverage",
        "continuous_improvement_findings",
        "detection_only_outputs",
        "feature_flag_catalog",
        "licence_gate_baselines",
        "licence_gate_verdicts",
        "licence_gate_waivers",
        "login_lockouts",
        "observation_captures",
        "organisation_cost_state",
        "organisations",
        "run_binding_snapshots",
        "run_events",
        "schema_release",
        "system_audit_events",
        "system_config",
        "tier_catalog",
        "unattributed_error_aggregates",
    ]


def test_initial_schema_contains_required_tables() -> None:
    required = {
        "accounts",
        "agents",
        "agent_runner_bindings",
        "agent_versions",
        "agent_version_files",
        "agent_version_mcp_servers",
        "agent_version_secret_refs",
        "agent_version_snippets",
        "audit_chain_heads",
        "audit_events",
        "chat_messages",
        "chat_sessions",
        "collection_install",
        "collection_install_entity",
        "composite_templates",
        "connector_instances",
        "connector_profiles",
        "continuous_improvement_coverage",
        "continuous_improvement_findings",
        "cost_components",
        "deleted_defaults",
        "detection_only_outputs",
        "dismissals",
        "environment_profiles",
        "error_events",
        "error_forwarder_configs",
        "error_groups",
        "error_notification_rules",
        "check_cases",
        "check_datasets",
        "check_results",
        "check_suites",
        "checks",
        "evidence",
        "evidence_redaction_rules",
        "external_agents",
        "feature_flag_catalog",
        "feedback_records",
        "hitl_claims",
        "invitations",
        "journeys",
        "library_primitives",
        "licence_gate_baselines",
        "licence_gate_verdicts",
        "licence_gate_waivers",
        "lifecycle_maps",
        "lifecycle_map_stages",
        "login_lockouts",
        "mcp_servers",
        "mcp_setup_tokens",
        "metrics_staging",
        "model_backends",
        "farna_journey_facts",
        "node_categories",
        "node_observations",
        "nodes",
        "observation_captures",
        "notification_delivery_log",
        "notification_endpoints",
        "notification_preferences",
        "notifications",
        "onboarding_dismissal",
        "onboarding_progress",
        "oauth_authorization_codes",
        "oauth_clients",
        "oauth_consent_states",
        "oauth_token_families",
        "org_api_keys",
        "org_daily_run_counts",
        "org_memberships",
        "organisation_cost_state",
        "organisations",
        "pipeline_edges",
        "pipeline_folders",
        "parameter_schemas",
        "parameter_sets",
        "pipeline_snapshots",
        "pipelines",
        "policy_decisions",
        "policy_gate_decisions",
        "policy_gates",
        "primitive_abuse_reports",
        "primitive_ratings",
        "publishers",
        "release_evidence_records",
        "assistant_context_sources",
        "assistant_skills",
        "run_attempts",
        "run_binding_snapshots",
        "run_budget_reservations",
        "daily_budget_reservations",
        "run_daily_facts",
        "run_events",
        "run_evidence",
        "run_node_outputs",
        "runner_probe_cache",
        "runs",
        "scheduled_reports",
        "scim_oauth_clients",
        "scim_rejected_writes",
        "agent_bundle_grants",
        "snapshot_agent_pins",
        "snapshot_schema_pins",
        "snippet_folders",
        "snippet_tags",
        "snippet_versions",
        "snippets",
        "schema_folders",
        "schema_release",
        "schema_versions",
        "schemas",
        "secrets",
        "secret_ref_grandfathers",
        "spend_anomalies",
        "sso_providers",
        "check_suite_runs",
        "system_audit_events",
        "system_config",
        "system_maps",
        "system_map_revisions",
        "system_map_nodes",
        "system_map_relationships",
        "system_map_loop_configs",
        "system_map_attribution_bindings",
        "system_map_loop_admission_attempts",
        "system_map_loop_reservations",
        "tags",
        "team_memberships",
        "teams",
        "ticket_to_pr_deliveries",
        "tier_catalog",
        "token_families",
        "trigger_event_findings",
        "trigger_events",
        "triggers",
        "unattributed_error_aggregates",
        "variant_batch_state",
        "variant_groups",
        "webhook_dedup_hashes",
        "webhook_payloads",
        "web_vital_events",
    }

    assert required == set(Base.metadata.tables)


def test_all_resource_tables_are_organisation_scoped() -> None:
    for name, table in Base.metadata.tables.items():
        if name not in _ORG_SCOPED_EXEMPT_TABLES:
            assert "organisation_id" in table.c, f"{name} is missing organisation_id"


def test_initial_schema_includes_forward_compatible_fields() -> None:
    tables = Base.metadata.tables

    for name in (
        "connector_instances",
        "library_primitives",
        "model_backends",
        "pipelines",
    ):
        assert {"owner_team_id", "visibility"} <= set(tables[name].c.keys())

    assert tables["agents"].c.checks.nullable
    assert {
        "id",
        "pipeline_id",
        "source_node_id",
        "target_node_id",
        "edge_type",
        "hitl_review_config",
    } <= set(tables["pipeline_edges"].c.keys())
    assert {
        "run_id",
        "review_id",
        "pipeline_id",
        "account_id",
        "claimed_at",
        "claim_token",
        "expires_at",
    } <= set(tables["hitl_claims"].c.keys())


def test_reviewed_security_and_provenance_contracts() -> None:
    tables = Base.metadata.tables

    assert {"hashed_secret", "team_id"} <= set(tables["org_api_keys"].c.keys())
    assert "key_hash" not in tables["org_api_keys"].c
    assert "graph_nodes_json" in tables["pipelines"].c
    assert {
        "forked_from",
        "source_url",
        "checksum",
        "ed25519_signature",
        "verified",
        "download_count",
        "average_rating",
        "review_count",
    } <= set(tables["library_primitives"].c.keys())
    assert {"received_at", "validation_result", "error_detail"} <= set(tables["trigger_events"].c.keys())

    agent_foreign_keys = {constraint.name for constraint in tables["agents"].foreign_key_constraints}
    assert "fk_agents_input_schema_version" in agent_foreign_keys
    assert "fk_agents_output_schema_version" in agent_foreign_keys


def test_visibility_and_trigger_outcome_constraints_are_complete() -> None:
    tables = Base.metadata.tables
    for name in (
        "connector_instances",
        "library_primitives",
        "model_backends",
        "pipelines",
    ):
        constraint_names = {constraint.name for constraint in tables[name].constraints}
        assert any(value is not None and value.endswith("_team_owner") for value in constraint_names)

    trigger_checks = " ".join(str(constraint.sqltext) for constraint in tables["trigger_events"].constraints if hasattr(constraint, "sqltext"))
    # The ORM CheckConstraint is generated from the full 19-value vocabulary —
    # every value must appear and the generated SQL must match exactly.
    from farna.db.models.trigger_event import VALIDATION_RESULT_VALUES

    assert f"validation_result IN {tuple(VALIDATION_RESULT_VALUES)}" in trigger_checks
    for outcome in VALIDATION_RESULT_VALUES:
        assert outcome in trigger_checks
