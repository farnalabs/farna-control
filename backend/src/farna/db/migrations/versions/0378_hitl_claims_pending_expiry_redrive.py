"""FAR-3190 - bounded re-drive of HITL expiry evidence (backfill + partial index).

``record_review_expiry_outcomes`` (FAR-1854 / FAR-3152 / FAR-3162) writes two
expiry events per undecided gate on a run cancelled for review expiry, each
guarded by its own atomic marker on ``hitl_claims``:

* ``expiry_gate_event_recorded_at`` -- the gate-level ``hitl.review_expired``;
* ``expiry_evidence_recorded_at`` -- the run-scoped ``hitl.gate_decided`` the
  run's signed evidence pack collects.

Each marker and its event commit together, so a transient append failure leaves
the marker NULL and the event unwritten. But the recorder is handed only the
CURRENT reconcile tick's terminalized run ids, and a run that has left
``awaiting_human`` is never handed to it again -- so a lost event is lost
permanently. FAR-3190 adds a per-tick re-drive
(``review_expiry.record_pending_expiry_evidence``) that finds a terminal expiry
gate whose marker(s) are still NULL and records the missing event(s). This
migration supplies the two things the re-drive needs.

1. Legacy backfill (safety, not optional)
-----------------------------------------
Gates that expired BEFORE the markers existed (migration 0377) wrote their
event(s) with the OLD code, which stamped no marker, so they carry the evidence
with a NULL marker. A naive re-drive would see a NULL marker, assume the event is
missing, and append a DUPLICATE -- permanently corrupting the signed pack with
two terminal outcomes for one gate.

This migration backfills each marker from the event the old code already wrote,
so the re-drive skips what is already recorded. It runs at deploy time, before
the application boots (the release command runs ``alembic upgrade heads`` first),
so the re-drive can never observe a legacy row with a NULL marker once it is live:

* ``expiry_gate_event_recorded_at`` <- the ``hitl.review_expired`` event with
  ``resource_type='hitl_claim'`` and ``resource_id = claim.id``;
* ``expiry_evidence_recorded_at`` <- the run-scoped ``hitl.gate_decided`` event
  for the claim's run whose payload ``review_id`` matches AND whose payload
  ``outcome`` is ``expired_undecided`` (the discriminator that separates an
  expiry record from an ordinary decision on the same run).

Two cases, and they differ:

* a gate that expired AFTER FAR-3152 has BOTH events, so BOTH markers are
  backfilled and the re-drive skips it entirely;
* a gate that expired BEFORE FAR-3152 has ONLY the gate-level event (the
  run-scoped event did not exist yet). Its gate-level marker is backfilled, but
  its run-scoped marker has no matching event, so it stays NULL -- and the
  re-drive then adds that one run-scoped event exactly once, marked as backfilled
  (``reason="evidence_backfill"``) so it is honest about being created after the
  fact. That is a bounded, one-time evidence CREATION, never a duplicate.

Both statements are a single idempotent pass (``WHERE <marker> IS NULL``) and
deterministic (``MIN(created_at)`` of the matching events). They have NO ``LIMIT``
-- they update every matching claim in one statement; re-running sets nothing new.
Cost: one pass over the ``hitl.review_expired`` events (small -- one per expired
gate) and one pass over the ``expired_undecided`` subset of ``hitl.gate_decided``
events (the ``event_type`` single-column index narrows the scan; the payload
filter then discards ordinary decisions). A single UPDATE each, no table rewrite,
no row locks held beyond the statement.

2. Partial index for the every-tick pending query
-------------------------------------------------
The re-drive runs on EVERY dispatcher reconcile tick (every 60s), for every
organisation, independent of whether any run terminalized. Its pending query
filters ``organisation_id = ? AND decision IS NULL AND (expiry_evidence_
recorded_at IS NULL OR expiry_gate_event_recorded_at IS NULL)``. Without a
matching partial index that predicate would scan ``hitl_claims`` every tick.
``ix_hitl_claims_pending_expiry`` carries ``(organisation_id, terminalize_at, id)``
so the oldest-first order is index-ordered with no sort. It orders by
``terminalize_at`` (the absolute fire-time deadline, not reset on a claim), NOT
``expires_at`` (the claim TTL, which a claim re-arms). The partial predicate
keeps every UNDECIDED gate with at least one marker still NULL -- that includes
currently OPEN gates (undecided, both markers NULL) as well as expired gates
still owing evidence; the re-drive's ``runs`` join (expiry cancel + terminal
status) is what narrows the scan to the EXPIRED set.

Non-concurrent by necessity: the migration environment runs the whole chain in
ONE transaction (``env.py`` ``engine.begin()``) and rehearsal mode refuses an
autocommit escape hatch, so ``CREATE INDEX CONCURRENTLY`` cannot run here.
``hitl_claims`` is small (one row per HITL gate per run) and the index is
partial, so the plain build is fast; the annotated ``op.execute`` form is the
gate's sanctioned escape for additive DDL the object analyser cannot model.

Downgrade
---------
Drops the index. The backfill is a data REPAIR and is deliberately NOT reversed:
un-setting the markers on rollback would re-arm the duplicate that this migration
exists to prevent, and the pre-FAR-3162 code that a downgrade restores never
reads the markers (it writes unconditionally), so a set marker is inert to it. A
re-upgrade recreates the index and re-runs the idempotent backfill (a no-op once
the markers are set).

Revision ID: 0378_hitl_claims_pending_expiry_redrive
Revises: 0377_hitl_claims_expiry_evidence_recorded
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision: str = "0378_hitl_claims_pending_expiry_redrive"
down_revision: str | None = "0377_hitl_claims_expiry_evidence_recorded"
branch_labels = None
depends_on = None


_GATE_LEVEL_BACKFILL = """
UPDATE hitl_claims AS hc
SET expiry_gate_event_recorded_at = ae.first_recorded_at
FROM (
    SELECT resource_id, organisation_id, MIN(created_at) AS first_recorded_at
    FROM audit_events
    WHERE event_type = 'hitl.review_expired'
      AND resource_type = 'hitl_claim'
      AND resource_id IS NOT NULL
    GROUP BY resource_id, organisation_id
) AS ae
WHERE hc.id = ae.resource_id
  AND hc.organisation_id = ae.organisation_id
  AND hc.expiry_gate_event_recorded_at IS NULL
"""

_RUN_SCOPED_BACKFILL = """
UPDATE hitl_claims AS hc
SET expiry_evidence_recorded_at = ae.first_recorded_at
FROM (
    SELECT resource_id AS run_id,
           payload_json->>'review_id' AS review_id,
           organisation_id,
           MIN(created_at) AS first_recorded_at
    FROM audit_events
    WHERE event_type = 'hitl.gate_decided'
      AND resource_type = 'run'
      AND payload_json->>'outcome' = 'expired_undecided'
      AND resource_id IS NOT NULL
      AND payload_json->>'review_id' IS NOT NULL
    GROUP BY resource_id, payload_json->>'review_id', organisation_id
) AS ae
WHERE hc.run_id = ae.run_id
  AND hc.review_id = ae.review_id
  AND hc.organisation_id = ae.organisation_id
  AND hc.expiry_evidence_recorded_at IS NULL
"""

_PENDING_EXPIRY_INDEX = """
CREATE INDEX IF NOT EXISTS ix_hitl_claims_pending_expiry
ON hitl_claims (organisation_id, terminalize_at, id)
WHERE decision IS NULL
  AND (expiry_evidence_recorded_at IS NULL OR expiry_gate_event_recorded_at IS NULL)
"""


def upgrade() -> None:
    # 1. Backfill each marker from the event the old code already wrote, so the
    #    re-drive never duplicates already-recorded evidence. A pre-FAR-3152
    #    gate has only the gate-level event, so its run-scoped marker stays NULL
    #    and the re-drive adds that one event, marked backfilled.
    op.execute(_GATE_LEVEL_BACKFILL)  # migration-gate: data-only
    op.execute(_RUN_SCOPED_BACKFILL)  # migration-gate: data-only
    # 2. Partial index for the every-tick pending query. Additive DDL the object
    #    analyser cannot model (partial predicate); non-concurrent by necessity
    #    (single-transaction migration environment).
    op.execute(_PENDING_EXPIRY_INDEX)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index("ix_hitl_claims_pending_expiry", table_name="hitl_claims")
    # The marker backfill is a data repair and is intentionally NOT reversed
    # (see the module docstring): un-setting it would re-arm the legacy
    # duplicate this migration prevents, and the pre-FAR-3162 code ignores it.
