"""Add the observability-alert trigger discriminator column.

The first-class ``observability_alert`` trigger type (Sentry / Datadog alert
webhooks) is stored as the frozen CHECK-allowed ``webhook`` trigger_type plus a
nullable ``alert_provider`` discriminator (``sentry`` / ``datadog``). The legacy
trigger-type CHECK constraints on ``triggers``, ``runs``, ``trigger_events`` and
``run_daily_facts`` enumerate the stored vocabulary and cannot be widened by an
expand-only migration - widening a CHECK needs DROP + ADD, which is contraction
(the migration gate rejects it). The ORM exposes the logical trigger type
through a hybrid property while the stored column stays inside the frozen
vocabulary (the same R1 compatibility shape as ADR 075's ``vocab_compat``).

Shape / safety
--------------
Expand-only: adds one nullable column with no default (no table rewrite) and a
NOT VALID CHECK constraint that permits NULL for every existing row, then
validates it. Zero existing rows are affected.

Revision ID: 0405_observability_alert_trigger
Revises: 0404_bundled_runner_capabilities
Create Date: 2026-12-26
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0405_observability_alert_trigger"
down_revision: str | None = "0404_bundled_runner_capabilities"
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
