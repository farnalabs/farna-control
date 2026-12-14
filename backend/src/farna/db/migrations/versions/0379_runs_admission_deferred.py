"""FAR-3135 - a deployment-drain deferred run admission carrier.

The deploy drain used to refuse every sandbox-graph run creation with
``DeploymentDrainError``. For an interactive origin that refusal is honest
(the caller is present and retries), but for a FIRE origin -- cron, polling,
ongoing, webhook, agent_signal, slack_app_mention -- it silently loses a
one-shot event: a cron epoch is already consumed by the time the fire job runs,
a webhook delivery is acked ``paused``, and an agent-signal child is skipped.
Broadening the gate without a deferral carrier therefore turns each deploy into
a functional outage.

This migration adds the carrier: ``runs.admission_deferred_at``, a nullable
timestamp stamped at insert when a fire-originated run's admission is deferred
by an active drain. The run is persisted ``pending`` (nothing lost), the
``dispatcher_reconcile`` capacity-deferred leg re-dispatches it, and
``dispatch_run`` holds it while the drain is active and clears the marker once
it releases. A DEDICATED column, not a sentinel in ``error_code`` /
``error_detail``: those are observation surfaces (the analytics error taxonomy
and the public API) and a queued run must not read as a failure.

Expand-only: one nullable column (no default, no rewrite) plus one partial index
for the operator visibility count. A previous release ignores the column and
keeps serving, so the deploy window needs no coordination. ``downgrade`` drops
both for a clean uninstall path.

Non-concurrent by necessity: the migration environment runs the whole chain in
ONE transaction (``env.py``) and rehearsal mode refuses an autocommit escape
hatch, so ``CREATE INDEX CONCURRENTLY`` cannot run here. The index is partial
and the predicate is false for every existing row, so the build writes an empty
index after one scan.

Revision ID: 0379_runs_admission_deferred
Revises: 0378_hitl_claims_pending_expiry_redrive
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0379_runs_admission_deferred"
down_revision: str | None = "0378_hitl_claims_pending_expiry_redrive"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "ix_runs_admission_deferred"


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN on PostgreSQL 11+.
    op.add_column(
        "runs",
        sa.Column("admission_deferred_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Partial index for GET /api/v1/deployment's deferred-population count. The
    # predicate is that query's WHERE verbatim, so the index holds only the
    # transient deferred slice.
    op.create_index(
        _INDEX_NAME,
        "runs",
        ["admission_deferred_at"],
        unique=False,
        postgresql_where=sa.text("admission_deferred_at IS NOT NULL"),
        sqlite_where=sa.text("admission_deferred_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(_INDEX_NAME, table_name="runs")
    op.drop_column("runs", "admission_deferred_at")
