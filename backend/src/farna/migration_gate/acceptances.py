"""Declared acceptance records for justified non-additive-but-safe shapes.

Two waivers are recorded here, each keyed by Alembic revision id with a
rationale of at least ``MIN_ACCEPTANCE_RATIONALE`` characters. The rationale
is the declared acceptance: without an entry (or with a missing or too-short
rationale) the gate rejects the change as usual.

``BLOCKING_INDEX_ACCEPTANCES``
    The classifier rejects a non-concurrent ``CREATE INDEX`` / ``CREATE UNIQUE
    INDEX`` on a table the migration does not create, both as
    ``op.create_index`` and as raw SQL in ``op.execute``. A migration whose
    plain build is justified is accepted by listing its revision here.

``CONSTRAINT_REPLACEMENT_ACCEPTANCES``
    The classifier rejects ``drop_constraint`` as contraction. A migration that
    ATOMICALLY replaces a same-named CHECK constraint with a wider predicate
    (drop, ``ADD CONSTRAINT ... NOT VALID``, then ``VALIDATE CONSTRAINT`` in
    its single transaction) is accepted by declaring the revision and the
    widening rationale here. The drop must declare ``type_='check'``; the gate
    honours the entry only when the same migration recreates a
    ``create_check_constraint`` of the same name on the same table AND includes
    a matching ``ALTER TABLE ... VALIDATE CONSTRAINT`` for that name, and the
    recreate still has to satisfy the NOT VALID rule. Note the lock cost the
    acceptance carries: ``DROP CONSTRAINT`` takes ``ACCESS EXCLUSIVE`` on the
    table and PostgreSQL holds it until the transaction commits, so the NOT
    VALID add and the ``VALIDATE CONSTRAINT`` scan run under that same
    ``ACCESS EXCLUSIVE`` lock, not the ``SHARE UPDATE EXCLUSIVE`` lock
    ``VALIDATE CONSTRAINT`` takes alone. The declaration cannot waive a drop
    that is not paired that way, nor a drop of another constraint type, nor any
    other contraction.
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
    "0423_definition_workspace_scope_remainder": "the single-transaction migration cannot build concurrently; the 13 small tables gain workspace_id plus owner_team_id indexes and the snippet_folders live-name unique index is rebuilt to include workspace_id",
}


CONSTRAINT_REPLACEMENT_ACCEPTANCES: dict[str, str] = {
    "0422_pipeline_edge_loop_fields": (
        "atomic same-name widening of ck_pipeline_edges_type to admit loop edges: the widened predicate is a "
        "strict superset of the three-value predicate, so every existing row and every previous-release write "
        "stays valid; drop + NOT VALID add + VALIDATE run in the migration's single transaction, so the ACCESS "
        "EXCLUSIVE locks taken by DROP CONSTRAINT, ADD CONSTRAINT ... NOT VALID and ADD COLUMN are held through "
        "the VALIDATE table scan and block all reads and writes on pipeline_edges until commit - the previous "
        "release never observes the constraint missing, but it is blocked for the migration's duration"
    ),
}


def _declared_rationale(record: dict[str, str], revision: str) -> str | None:
    rationale = record.get(revision, "").strip()
    if len(rationale) < MIN_ACCEPTANCE_RATIONALE:
        return None
    return rationale


def blocking_index_acceptance_rationale(revision: str) -> str | None:
    """Return the declared rationale for *revision*, or ``None`` when unaccepted."""
    return _declared_rationale(BLOCKING_INDEX_ACCEPTANCES, revision)


def constraint_replacement_acceptance_rationale(revision: str) -> str | None:
    """Return the declared rationale for *revision*, or ``None`` when unaccepted."""
    return _declared_rationale(CONSTRAINT_REPLACEMENT_ACCEPTANCES, revision)
