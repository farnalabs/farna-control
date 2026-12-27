from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0405_observability_alert_trigger"
down_revision: str | None = "0404_observation_capture_redaction"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

ALERT_PROVIDER_CHECK = "alert_provider IS NULL OR (trigger_type = 'webhook' AND alert_provider IN ('sentry', 'datadog'))"
ALERT_PROVIDER_VALUE_CHECK = "alert_provider IS NULL OR alert_provider IN ('sentry', 'datadog')"
_TRIGGERS_TABLE = "triggers"
_ALERT_PROVIDER_COLUMN = "alert_provider"

_ALERT_COLUMN_TABLES: tuple[tuple[str, str, str], ...] = (
    (
        "runs",
        "ck_runs_alert_provider",
        "ALTER TABLE public.runs VALIDATE CONSTRAINT ck_runs_alert_provider",
    ),
    (
        "trigger_events",
        "ck_trigger_events_alert_provider",
        "ALTER TABLE public.trigger_events VALIDATE CONSTRAINT ck_trigger_events_alert_provider",
    ),
    (
        "run_daily_facts",
        "ck_run_daily_facts_alert_provider",
        "ALTER TABLE public.run_daily_facts VALIDATE CONSTRAINT ck_run_daily_facts_alert_provider",
    ),
)


def upgrade() -> None:
    op.add_column(
        _TRIGGERS_TABLE,
        sa.Column(_ALERT_PROVIDER_COLUMN, sa.String(length=20), nullable=True),
    )
    op.create_check_constraint(
        "ck_triggers_alert_provider",
        _TRIGGERS_TABLE,
        ALERT_PROVIDER_CHECK,
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE public.triggers VALIDATE CONSTRAINT ck_triggers_alert_provider")  # migration-gate: additive-sql
    for table, constraint, validate_sql in _ALERT_COLUMN_TABLES:
        op.add_column(table, sa.Column(_ALERT_PROVIDER_COLUMN, sa.String(length=20), nullable=True))
        op.create_check_constraint(
            constraint,
            table,
            ALERT_PROVIDER_VALUE_CHECK,
            postgresql_not_valid=True,
        )
        op.execute(validate_sql)  # migration-gate: additive-sql


def downgrade() -> None:
    for table, constraint, _validate_sql in reversed(_ALERT_COLUMN_TABLES):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, _ALERT_PROVIDER_COLUMN)
    op.drop_constraint("ck_triggers_alert_provider", _TRIGGERS_TABLE, type_="check")
    op.drop_column(_TRIGGERS_TABLE, _ALERT_PROVIDER_COLUMN)
