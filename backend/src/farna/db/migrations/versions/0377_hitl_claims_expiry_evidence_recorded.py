"""FAR-3162 - make each HITL expiry evidence record once-only.

Adds two nullable ``timestamptz`` idempotency markers to ``hitl_claims``:

* ``expiry_evidence_recorded_at`` -- the atomic once-only guard for the run-scoped
  ``hitl.gate_decided`` expiry evidence (FAR-3152, the event the run's signed pack
  collects);
* ``expiry_gate_event_recorded_at`` -- the atomic once-only guard for the
  gate-level ``hitl.review_expired`` expiry event.

The bug
-------
``record_review_expiry_outcomes`` selected gates with ``decision IS NULL`` and
wrote the expiry evidence for each, but wrote no marker back to the claim row. A
second invocation for the same run (a retried reconcile tick, or a re-driven stale
list) therefore appended a second expiry event for the same gate. In the signed
pack one gate then carried two terminal outcomes with no ordering or supersedes
marker, so the pack could not say which was authoritative.

The fix
-------
Each marker is claimed with an atomic
``UPDATE ... WHERE <marker> IS NULL AND decision IS NULL AND organisation_id = ?
RETURNING id`` in the SAME transaction that appends its event, and the two events
are written in SEPARATE transactions on SEPARATE markers. Under READ COMMITTED a
concurrent invocation blocks on the row lock, re-evaluates the predicate against
the committed row, finds the marker set, and writes nothing -- so each event is
at-most-once independently. Because a marker and its event commit together, a
failed append rolls its marker back (never set before the evidence is durable),
and the two failures are isolated: one event failing never rolls back the other.

Cost / safety
-------------
Both columns are nullable with no server default, so ``ADD COLUMN`` is
metadata-only on Postgres -- no table rewrite.

Legacy rows: a gate that expired BEFORE this migration keeps BOTH markers NULL. If
such a gate is re-driven after deploy (a stale run id handed to
``record_review_expiry_outcomes`` again), it will be claimed once on each marker and
receive one ADDITIONAL run-scoped ``hitl.gate_decided`` AND one ADDITIONAL
gate-level ``hitl.review_expired`` event on top of the ones the pre-fix code
already wrote. That is a one-time duplicate per legacy gate, bounded by the set of
gates that expired before the deploy and are re-driven afterwards, and only while
the platform is pre-release (no external operators, no signed packs in flight). It
is stated here rather than backfilled: a backfill would have to reconstruct "was
this gate already recorded?" from the audit chain with no reliable key, which is a
larger and riskier change than the one-time duplicate it would prevent. New rows
(gates that expire after this migration) are unaffected -- each is claimed exactly
once per event.

Downgrade
---------
Drops both columns, restoring the exact pre-0377 shape. Pre-release migration chain
(no customer data migration); DATA LOSS for the markers only -- the audit evidence
they guarded is unaffected.

Revision ID: 0377_hitl_claims_expiry_evidence_recorded
Revises: 0376_run_events
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0377_hitl_claims_expiry_evidence_recorded"
down_revision: str | None = "0376_run_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN (no table rewrite).
    op.add_column(
        "hitl_claims",
        sa.Column("expiry_evidence_recorded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "hitl_claims",
        sa.Column("expiry_gate_event_recorded_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("hitl_claims", "expiry_gate_event_recorded_at")
    op.drop_column("hitl_claims", "expiry_evidence_recorded_at")
