"""Contraction head fixture: a drop must be rejected."""

from alembic import op

revision: str = "0351_drop"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("fixture_base", "obsolete")


def downgrade() -> None:
    pass
