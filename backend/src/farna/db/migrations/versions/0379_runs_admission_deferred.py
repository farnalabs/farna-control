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

Expand-only: one nullable column with no default, which is a metadata-only
``ADD COLUMN`` on PostgreSQL (no table rewrite, even on ``runs``). A previous
release ignores the column and keeps serving, so the deploy window needs no
coordination. ``downgrade`` drops it for a clean uninstall path.

No index is created here, deliberately. The only reader is the operator
visibility count on ``GET /api/v1/deployment``, a manual poll alongside the
existing sandbox-population aggregate; the migration gate rejects a
non-concurrent index build on an existing hot table because it blocks writes on
``runs`` for the duration of the build, and a ``CONCURRENTLY`` build cannot run
in this single-transaction migration environment. The count is a bounded scan
on a rarely-called operational endpoint, which is cheaper than stalling the
deploy window on the largest table.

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


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN on PostgreSQL 11+.
    op.add_column(
        "runs",
        sa.Column("admission_deferred_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("runs", "admission_deferred_at")
