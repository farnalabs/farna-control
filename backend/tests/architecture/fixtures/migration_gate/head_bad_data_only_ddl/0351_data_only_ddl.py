"""Data-only declaration with trailing DDL: the gate must fail closed.

The leading statement is DML, so a first-keyword-only check would pass the
batch; the trailing ``DROP TABLE`` is contraction and must be rejected.
"""

from __future__ import annotations

from alembic import op

revision: str = "0351_data_only_ddl"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE fixture_base SET id = id; DROP TABLE fixture_base")  # migration-gate: data-only


def downgrade() -> None:
    pass
