"""0422 - persist loop-edge routing metadata on pipeline_edges.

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
Expand-only:

* two nullable ``ADD COLUMN`` statements, no server default, so PostgreSQL 11+
  adds them as metadata only (no table rewrite, no backfill);
* ``ck_pipeline_edges_type`` is replaced within the migration transaction:
  ``DROP CONSTRAINT``, then ``ADD CONSTRAINT ... NOT VALID``, then
  ``VALIDATE CONSTRAINT``. Locking is not free: ``DROP CONSTRAINT``,
  ``ADD CONSTRAINT ... NOT VALID`` and ``ADD COLUMN`` each take an ``ACCESS
  EXCLUSIVE`` lock on ``pipeline_edges``, and PostgreSQL holds a lock until the
  transaction commits. Alembic runs the whole upgrade in one transaction, so
  ``ACCESS EXCLUSIVE`` is held for the entire migration - including the
  ``VALIDATE CONSTRAINT`` table scan, which on its own would take only
  ``SHARE UPDATE EXCLUSIVE``. All reads and writes on ``pipeline_edges`` block
  for that window (bounded by the table's row count and the duration of the
  scan). The running previous release sees the table locked rather than the
  constraint missing, and the widened predicate is a STRICT SUPERSET of the
  three-value predicate, so every existing row and every write a
  previous-release session makes after commit stays valid.

  A same-name constraint replacement is contraction (the gate cannot prove the
  new predicate does not narrow the vocabulary), so this revision carries an
  explicit declared acceptance in
  ``farna.migration_gate.acceptances`` (``CONSTRAINT_REPLACEMENT_ACCEPTANCES``).
  The gate honours it only when the same migration drops a CHECK constraint
  (``type_='check'``) and recreates a CHECK constraint of the same name on the
  same table, and includes a matching ``VALIDATE CONSTRAINT`` for it; the
  recreate itself is still held to the NOT VALID + VALIDATE rule.

Downgrade
---------
Drops the two columns and restores the three-value predicate (NOT VALID, then
VALIDATE). Like the upgrade, it holds ``ACCESS EXCLUSIVE`` on ``pipeline_edges``
from the first ``ALTER TABLE`` through commit, so the validate scan blocks all
reads and writes for its duration. **REFUSES** (as any CHECK re-validation
does) if a ``loop`` edge row was written after this migration - delete those
rows before downgrading.

Revision ID: 0422_pipeline_edge_loop_fields
Revises: 0421_definition_workspace_scope
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0422_pipeline_edge_loop_fields"
down_revision: str | None = "0421_definition_workspace_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_CONSTRAINT_NAME = "ck_pipeline_edges_type"
_TABLE_NAME = "pipeline_edges"

PREVIOUS_TYPE_CHECK = "edge_type IN ('normal', 'reject', 'conditional')"
WIDENED_TYPE_CHECK = "edge_type IN ('normal', 'reject', 'conditional', 'loop')"


def _replace_type_check(predicate: str) -> None:
    """Replace the CHECK in one transaction; DROP's ACCESS EXCLUSIVE lasts through VALIDATE."""
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(
        _CHECK_CONSTRAINT_NAME,
        _TABLE_NAME,
        predicate,
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE pipeline_edges VALIDATE CONSTRAINT ck_pipeline_edges_type")  # migration-gate: additive-sql


def upgrade() -> None:
    _replace_type_check(WIDENED_TYPE_CHECK)
    op.add_column("pipeline_edges", sa.Column("max_iterations", sa.Integer(), nullable=True))
    op.add_column("pipeline_edges", sa.Column("default_target", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("pipeline_edges", "default_target")
    op.drop_column("pipeline_edges", "max_iterations")
    _replace_type_check(PREVIOUS_TYPE_CHECK)
