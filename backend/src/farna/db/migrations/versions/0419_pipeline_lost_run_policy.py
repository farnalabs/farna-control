"""Per-pipeline lost-run policy.

Adds the opt-in lost-run handling policy to ``pipelines``:

* ``lost_run_policy`` — ``'fail'`` (default) or ``'requeue'``. Existing and
  new pipelines default to ``fail`` (no re-execution).
* ``lost_run_requeue_limit`` — the hard-bounded requeue allowance (1..5,
  default 1), only meaningful while the policy is ``requeue``.

Revision ID: 0419_pipeline_lost_run_policy
Revises: 0418_guardrail_evasion_measurements
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0419_pipeline_lost_run_policy"
down_revision: str | None = "0418_guardrail_evasion_measurements"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "pipelines",
        sa.Column("lost_run_policy", sa.String(length=16), nullable=True, server_default=sa.text("'fail'")),
    )
    op.add_column(
        "pipelines",
        sa.Column("lost_run_requeue_limit", sa.Integer(), nullable=True, server_default="1"),
    )
    op.create_check_constraint(
        "ck_pipelines_lost_run_policy",
        "pipelines",
        "lost_run_policy IS NOT NULL AND lost_run_policy IN ('fail', 'requeue')",
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE pipelines VALIDATE CONSTRAINT ck_pipelines_lost_run_policy")  # migration-gate: additive-sql
    op.create_check_constraint(
        "ck_pipelines_lost_run_requeue_limit",
        "pipelines",
        "lost_run_requeue_limit IS NOT NULL AND lost_run_requeue_limit BETWEEN 1 AND 5",
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE pipelines VALIDATE CONSTRAINT ck_pipelines_lost_run_requeue_limit")  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_constraint("ck_pipelines_lost_run_requeue_limit", "pipelines", type_="check")
    op.drop_constraint("ck_pipelines_lost_run_policy", "pipelines", type_="check")
    op.drop_column("pipelines", "lost_run_requeue_limit")
    op.drop_column("pipelines", "lost_run_policy")
