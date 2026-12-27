"""The key vocabulary redaction classes cover (shared, import-light).

Role-based evidence redaction (`farna.core.evidence_redaction`) and the signed
evidence-pack exclusion-manifest verifier both need the same class-to-field
mapping. Keeping it in a module that imports no database or settings code lets
the offline verifier check redaction completeness without pulling the app
runtime into the offline path.
"""

from __future__ import annotations

__all__ = ["PACK_EXCLUDED_FIELDS", "PACK_NEVER_EXPORTED_FIELDS", "PACK_STRUCTURAL_REDACTED_KEYS", "REDACTION_CLASS_FIELDS"]

#: The redaction CLASSES (§2.3) and the evidence ``value`` JSON keys each covers.
#:
#: The names are the vocabulary stored in ``evidence_redaction_rules.redacted_fields``
#: (and in the §2.4 catch-all seed) — the mapping to JSON keys lives HERE, in one
#: place, so a rule never needs to enumerate raw field names.
REDACTION_CLASS_FIELDS: dict[str, frozenset[str]] = {
    # Raw LLM judge output, model response text, raw regex match groups, and the
    # prompt/tool payloads a run fed the model (all model-facing content).
    "sensitive_output": frozenset(
        {
            "raw_output",
            "raw",
            "model_response",
            "response_text",
            "reasoning",
            "judge_output",
            "match_groups",
            "matched_text",
            "output_text",
            "chain_of_thought",
            "prompt",
            "tool_args",
        }
    ),
    # Check configuration details, pipeline-internal node identifiers, snapshot internals.
    "internal_metadata": frozenset(
        {
            "config",
            "check_config",
            "node_id",
            "snapshot_id",
            "snapshot",
            "pipeline_internals",
        }
    ),
}

#: Keys redacted under ``redact=true`` that are NOT in any redaction class: the
#: event ``actor_display_name`` and the run-record ``error_detail`` /
#: ``delivered_pr_urls``. They travel through the same any-depth walk as the
#: class keys, so a nested occurrence is replaced too.
PACK_STRUCTURAL_REDACTED_KEYS: frozenset[str] = frozenset({"actor_display_name", "error_detail", "delivered_pr_urls"})

#: The run-record fields the exporter deliberately omits from a signed evidence
#: pack (disposition ``excluded`` in the signed exclusion manifest). It mirrors
#: the backend's derived inventory in ``farna.core.evidence_pack.excluded_fields``
#: (the Run model columns not carried by ``run-record.json`` plus the legacy raw
#: output/telemetry columns and derived run-IO projection fields); the offline
#: verifier cannot import the ORM, so this static copy is pinned equal to that
#: derivation by a unit test.
PACK_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {
        "account_id",
        "admission_deferred_at",
        "batch_id",
        "blocked_partial_summary",
        "cancel_reason",
        "cancellation_requested",
        "cancelled_by",
        "claim_count",
        "claim_token",
        "claimed_by",
        "cost_breakdown",
        "dispatch_phase",
        "dispatch_phase_entered_at",
        "dispatch_phase_history",
        "dispatch_phase_write_drops",
        "dispatched_at",
        "dispatcher",
        "enqueue_failed_at",
        "execution_attempt_count",
        "fixture_map",
        "guardrail_override_resume_pending",
        "guardrail_summary_json",
        "heartbeat_at",
        "idempotency_key",
        "input_hash",
        "input_payload",
        "is_replay",
        "langgraph_thread_id",
        "ledger_refused_at",
        "ledger_written",
        "node_attempt_count",
        "node_deadline_watchdog_fired_count",
        "node_labels",
        "node_telemetry",
        "node_telemetry_json",
        "node_token_usage",
        "outputs_json",
        "owner_unresolved",
        "parent_run_id",
        "rate_limit_key",
        "raw_output_markers",
        "run_group_id",
        "run_group_kind",
        "sandbox_dispatch_state",
        "sandbox_id",
        "saq_job_id",
        "schema_validation_outcome",
        "schema_validator_mode",
        "seam_coverage_json",
        "stderr_total_length",
        "stdout_total_length",
        "trigger_id",
        "updated_at",
        "variant_config_snapshot",
        "variant_group_id",
        "work_item_id",
        "work_item_refs",
        "workspace_inputs_drift_detected",
    }
)


#: Excluded data fields that must not appear as run-data fields in the pack's
#: artefacts (audit-event payloads or the run record outside its
#: ``binding_snapshot`` user-config subtree, at any depth): the legacy
#: raw-output/telemetry columns and derived run-IO fields. Mirrors
#: ``farna.core.evidence_pack.excluded_fields.PACK_NEVER_EXPORTED_FIELDS``.
PACK_NEVER_EXPORTED_FIELDS: frozenset[str] = frozenset(
    {
        "outputs_json",
        "node_telemetry_json",
        "raw_output_markers",
        "node_telemetry",
        "fixture_map",
        "node_labels",
        "stdout_total_length",
        "stderr_total_length",
    }
)
