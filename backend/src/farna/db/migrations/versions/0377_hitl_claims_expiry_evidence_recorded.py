"""FAR-3162 - make a gate's run-scoped HITL expiry evidence once-only.

Adds ``hitl_claims.expiry_evidence_recorded_at`` (nullable ``timestamptz``): the
atomic once-only guard for the run-scoped ``hitl.gate_decided`` expiry evidence
introduced by FAR-3152.

The bug
-------
``record_review_expiry_outcomes`` selected gates with ``decision IS NULL`` and
wrote the run-scoped evidence for each, but wrote no marker back to the claim
row. A second invocation for the same run (a retried reconcile tick, or a
re-driven stale list) therefore appended a second run-scoped expiry event for the
same gate. In the signed pack one gate then carried two terminal outcomes with no
ordering or supersedes marker, so the pack could not say which was authoritative.

The fix
-------
This column is the claim-row marker the recorder stamps with an atomic
``UPDATE ... WHERE expiry_evidence_recorded_at IS NULL RETURNING id`` in the SAME
transaction that appends the run-scoped evidence. Under READ COMMITTED a
concurrent invocation blocks on the row lock, then re-evaluates the predicate
against the committed row, finds the marker set, and writes nothing -- so exactly
one invocation ever records a gate. Because the marker and the evidence commit
together, a failed append rolls the marker back and a later tick can still record
the gate (the marker is never set before the evidence is durable).

Cost / safety
-------------
Nullable with no server default, so ``ADD COLUMN`` is metadata-only on Postgres
-- no table rewrite.

Legacy rows: a gate that expired BEFORE this migration keeps NULL, so its marker
is unset. If such a gate is re-driven after deploy (a stale run id handed to
``record_review_expiry_outcomes`` again), it will be claimed once and receive one
ADDITIONAL run-scoped ``hitl.gate_decided`` expiry event on top of the one the
pre-fix code already wrote. That is a one-time duplicate per legacy gate, bounded
by the set of gates that expired before the deploy and are re-driven afterwards,
and only while the platform is pre-release (no external operators, no signed
packs in flight). It is stated here rather than backfilled: a backfill would have
to reconstruct "was this gate already recorded?" from the audit chain with no
reliable key, which is a larger and riskier change than the one-time duplicate it
would prevent. New rows (gates that expire after this migration) are unaffected --
they are claimed exactly once.

Downgrade
---------
Drops the column, restoring the exact pre-0377 shape. Pre-release migration chain
(no customer data migration); DATA LOSS for the marker only -- the audit evidence
it guarded is unaffected.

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


def downgrade() -> None:
    op.drop_column("hitl_claims", "expiry_evidence_recorded_at")
