"""Contraction head fixture: a rename must be rejected."""

from alembic import op

revision: str = "0351_rename"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("fixture_base", "old_name", new_column_name="new_name")


def downgrade() -> None:
    op.alter_column("fixture_base", "new_name", new_column_name="old_name")
