"""0418 - persist loop-edge routing metadata on pipeline_edges.

The graph compiler and validator already support ``loop`` edges carrying a
``max_iterations`` cap and a ``default_target`` exit node, but persistence did
not: ``ck_pipeline_edges_type`` allowed only ``normal`` / ``reject`` /
``conditional`` and the table had no columns for the two loop fields, so an
API write silently dropped them and an insert with ``edge_type='loop'`` failed
the CHECK.

This migration widens the CHECK to admit ``loop`` and adds two nullable
columns (``max_iterations`` integer, ``default_target`` varchar(64)). Every
existing row is a non-loop edge, so both columns stay NULL and the widened
predicate is satisfied by every existing row.

Cost / safety
-------------
Same-name CHECK replacement plus two nullable ``ADD COLUMN`` statements on
``pipeline_edges``. The replacement is created ``NOT VALID`` and then validated
so no write-locking table scan happens during the add; widening the vocabulary
only grows the accepted set, and the replacement is declared in
``farna.migration_gate.acceptances.CHECK_REPLACEMENT_ACCEPTANCES``. Nullable adds
do not rewrite the table on PostgreSQL 11+.

Downgrade
---------
Drops the two columns and restores the three-value predicate. **REFUSES** (as
any CHECK re-validation does) if a ``loop`` edge row was written after this
migration - delete those rows before downgrading.

Revision ID: 0418_pipeline_edge_loop_fields
Revises: 0417_run_trace_refs
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0418_pipeline_edge_loop_fields"
down_revision: str | None = "0417_run_trace_refs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_CONSTRAINT_NAME = "ck_pipeline_edges_type"
_TABLE_NAME = "pipeline_edges"

PREVIOUS_TYPE_CHECK = "edge_type IN ('normal', 'reject', 'conditional')"
WIDENED_TYPE_CHECK = "edge_type IN ('normal', 'reject', 'conditional', 'loop')"


_VALIDATE_WIDENED_CHECK_SQL = f"ALTER TABLE public.{_TABLE_NAME} VALIDATE CONSTRAINT {_CHECK_CONSTRAINT_NAME}"


def _replace_type_check(predicate: str) -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, predicate)


def upgrade() -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(
        _CHECK_CONSTRAINT_NAME,
        _TABLE_NAME,
        WIDENED_TYPE_CHECK,
        postgresql_not_valid=True,
    )
    op.execute(_VALIDATE_WIDENED_CHECK_SQL)  # migration-gate: additive-sql
    op.add_column("pipeline_edges", sa.Column("max_iterations", sa.Integer(), nullable=True))
    op.add_column("pipeline_edges", sa.Column("default_target", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("pipeline_edges", "default_target")
    op.drop_column("pipeline_edges", "max_iterations")
    _replace_type_check(PREVIOUS_TYPE_CHECK)
