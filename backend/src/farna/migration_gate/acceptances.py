"""Declared acceptance record for justified non-concurrent raw-SQL index builds
and same-name CHECK constraint widenings.

The classifier rejects a non-concurrent ``CREATE INDEX`` / ``CREATE UNIQUE
INDEX`` on a table the migration does not create, both as ``op.create_index``
and as raw SQL in ``op.execute``. A migration whose plain build is justified is
accepted by listing its Alembic revision id here with a rationale of at least
``MIN_ACCEPTANCE_RATIONALE`` characters. The rationale is the declared
acceptance: without an entry the gate rejects the build, and an entry with a
missing or too-short rationale is not accepted.

A same-name CHECK constraint replacement (``op.drop_constraint`` followed by
``op.create_check_constraint`` with the same name, ``postgresql_not_valid=True``
and a later VALIDATE) is likewise contraction unless the revision is listed in
``CHECK_REPLACEMENT_ACCEPTANCES`` with a rationale. The declaration only waives
the drop-and-recreate shape for a CHECK constraint that is recreated NOT VALID;
the replacement itself is still held to the NOT VALID rule.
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
}

CHECK_REPLACEMENT_ACCEPTANCES: dict[str, str] = {
    "0418_pipeline_edge_loop_fields": "widens ck_pipeline_edges_type to admit loop edges; the same-name drop+recreate is NOT VALID then VALIDATEd in one transaction and the widened predicate is a strict superset the previous release's inserts satisfy",
}


def blocking_index_acceptance_rationale(revision: str) -> str | None:
    """Return the declared rationale for *revision*, or ``None`` when unaccepted."""
    rationale = BLOCKING_INDEX_ACCEPTANCES.get(revision, "").strip()
    if len(rationale) < MIN_ACCEPTANCE_RATIONALE:
        return None
    return rationale


def check_replacement_acceptance_rationale(revision: str) -> str | None:
    """Return the declared rationale for a CHECK replacement *revision*, or ``None``."""
    rationale = CHECK_REPLACEMENT_ACCEPTANCES.get(revision, "").strip()
    if len(rationale) < MIN_ACCEPTANCE_RATIONALE:
        return None
    return rationale
