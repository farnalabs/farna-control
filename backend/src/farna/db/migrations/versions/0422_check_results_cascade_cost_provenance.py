"""Check results: cascade/cost provenance columns (ADR 066 D14/D15/D18).

Adds the ledger columns the typed-judge cascade and aggregate reconciliation
need:

* ``question_set_hash`` - sha256 over the question set (questions + pass_rule +
  verdict_kind), so regression segments never mix question sets.
* ``escalated`` - whether the verdict's cascade ran an escalated rung.
* ``cost_basis`` - ``vendor_reported`` / ``provider_reported`` / ``unpriced``.
* ``estimated_cost_usd`` - nominal estimate; NULL when unpriced ("cost
  unavailable", never $0).

All four are additive. ``escalated`` is NOT NULL with a constant false server
default, so existing rows read false and the previous release's inserts still
succeed during the rollout window.

Revision ID: 0422_check_results_cascade_cost_provenance
Revises: 0421_definition_workspace_scope
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0422_check_results_cascade_cost_provenance"
down_revision: str | None = "0421_definition_workspace_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "check_results"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("question_set_hash", sa.String(length=64), nullable=True))
    op.add_column(
        TABLE,
        sa.Column("escalated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(TABLE, sa.Column("cost_basis", sa.String(length=32), nullable=True))
    op.add_column(TABLE, sa.Column("estimated_cost_usd", sa.Numeric(14, 6), nullable=True))
    op.create_check_constraint(
        "ck_check_results_cost_basis",
        TABLE,
        "cost_basis IS NULL OR cost_basis IN ('vendor_reported', 'provider_reported', 'unpriced')",
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE public.check_results VALIDATE CONSTRAINT ck_check_results_cost_basis")  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_constraint("ck_check_results_cost_basis", TABLE, type_="check")
    op.drop_column(TABLE, "estimated_cost_usd")
    op.drop_column(TABLE, "cost_basis")
    op.drop_column(TABLE, "escalated")
    op.drop_column(TABLE, "question_set_hash")
