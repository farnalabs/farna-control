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
Two nullable ``ADD COLUMN`` statements and a same-name CHECK replacement on
``pipeline_edges``. Widening the vocabulary only grows the accepted set, and
nullable adds do not rewrite the table on PostgreSQL 11+. The replacement
constraint is created ``NOT VALID`` and validated in a separate statement, so
no immediate table scan runs under the migration transaction's lock. The
same-name replacement is listed in ``farna.migration_gate.acceptances``
(``CHECK_REPLACEMENT_ACCEPTANCES``) with its rationale.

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


def _replace_type_check(predicate: str) -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(
        _CHECK_CONSTRAINT_NAME,
        _TABLE_NAME,
        predicate,
        postgresql_not_valid=True,
    )


def upgrade() -> None:
    op.add_column("pipeline_edges", sa.Column("max_iterations", sa.Integer(), nullable=True))
    op.add_column("pipeline_edges", sa.Column("default_target", sa.String(length=64), nullable=True))
    _replace_type_check(WIDENED_TYPE_CHECK)
    op.execute("ALTER TABLE pipeline_edges VALIDATE CONSTRAINT ck_pipeline_edges_type")  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_column("pipeline_edges", "default_target")
    op.drop_column("pipeline_edges", "max_iterations")
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, PREVIOUS_TYPE_CHECK)
