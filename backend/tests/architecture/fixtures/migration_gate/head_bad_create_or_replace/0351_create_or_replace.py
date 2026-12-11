"""``CREATE OR REPLACE`` declared additive-sql: the gate must fail closed.

Replacing an object's definition changes behaviour a still-running previous
release may call, so it is contraction, not additive.
"""

from __future__ import annotations

from alembic import op

revision: str = "0351_create_or_replace"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE OR REPLACE VIEW fixture_view AS SELECT 1 AS one")  # migration-gate: additive-sql


def downgrade() -> None:
    pass
