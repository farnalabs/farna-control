from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0405_observability_alert_trigger"
down_revision: str | None = "0404_observation_capture_redaction"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

ALERT_PROVIDER_CHECK = "alert_provider IS NULL OR (trigger_type = 'webhook' AND alert_provider IN ('sentry', 'datadog'))"


def upgrade() -> None:
    op.add_column(
        "triggers",
        sa.Column("alert_provider", sa.String(length=20), nullable=True),
    )
    op.create_check_constraint(
        "ck_triggers_alert_provider",
        "triggers",
        ALERT_PROVIDER_CHECK,
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE public.triggers VALIDATE CONSTRAINT ck_triggers_alert_provider")  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_constraint("ck_triggers_alert_provider", "triggers", type_="check")
    op.drop_column("triggers", "alert_provider")
