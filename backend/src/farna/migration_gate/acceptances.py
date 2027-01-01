"""Declared acceptance record for justified non-concurrent raw-SQL index builds.

The classifier rejects a non-concurrent ``CREATE INDEX`` / ``CREATE UNIQUE
INDEX`` on a table the migration does not create, both as ``op.create_index``
and as raw SQL in ``op.execute``. A migration whose plain build is justified is
accepted by listing its Alembic revision id here with a rationale of at least
``MIN_ACCEPTANCE_RATIONALE`` characters. The rationale is the declared
acceptance: without an entry the gate rejects the build, and an entry with a
missing or too-short rationale is not accepted.
"""

from __future__ import annotations

MIN_ACCEPTANCE_RATIONALE = 10

BLOCKING_INDEX_ACCEPTANCES: dict[str, str] = {
    "0378_hitl_claims_pending_expiry_redrive": "hitl_claims is small and the partial pending-expiry index build is fast",
    "0380_pipeline_create_idempotency": "pipelines is small and the partial idempotency index build is bounded by keyed rows",
    "0384_scim_external_id": "org_memberships and teams are small and the partial external-id index build is bounded by existing rows",
    "0386_eval_to_check_rename": "the single-transaction migration cannot build concurrently; these indexes back the check schema constraints",
    "0393_snapshot_agent_pins": "the single-transaction migration cannot build concurrently; the index backs the snapshot composite FK",
    "0399_farna_agent_schema": "the single-transaction migration cannot build concurrently; the indexes back the agents and mcp_servers composite FKs and agent lookups",
    "0408_runs_reconcile_candidate_page_index": "the single-transaction migration cannot build concurrently; the partial index serves the every-tick reconcile candidate page pending an online build path",
    "0412_assistant_context_sources_personal_unique": "the single-transaction migration dedupes personal and org context sources before building the partial unique indexes; these indexes back the dedupe invariants",
    "0413_workspaces": "the single-transaction migration cannot build concurrently; pipelines is small and the new index backs the explicit workspace foreign key",
    "0414_pipeline_run_queue_priority": "the single-transaction migration cannot build concurrently; the atomic same-name replacement of the reconcile candidate-page index rebuilds one bounded index on runs",
    "0416_run_budget_reservations_terminal_prune_index": "the single-transaction migration cannot build concurrently; the partial terminal-state prune index is bounded by the 90-day retention window and the single-transaction build matches the house pattern",
    "0420_unattributed_preauth_errors": "the single-transaction migration cannot build concurrently; the plain build holds a SHARE lock on error_events for one full heap scan and writes no index entries because the attribution column is added in the same migration",
    "0421_definition_workspace_scope": "the single-transaction migration cannot build concurrently; the definition tables are small, the four workspace_id indexes back the containment foreign key, and the two ix_*_owner_team_id indexes back the team-owner foreign keys",
    "0422_definition_workspace_scope_remainder": "the single-transaction migration cannot build concurrently; the five definition tables are small, and the workspace_id plus owner_team_id indexes back newly-added containment and ownership foreign keys",
}


def blocking_index_acceptance_rationale(revision: str) -> str | None:
    """Return the declared rationale for *revision*, or ``None`` when unaccepted."""
    rationale = BLOCKING_INDEX_ACCEPTANCES.get(revision, "").strip()
    if len(rationale) < MIN_ACCEPTANCE_RATIONALE:
        return None
    return rationale
