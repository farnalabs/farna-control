"""Unannotated raw SQL head fixture: the gate must fail closed."""

from alembic import op

revision: str = "0351_unannotated"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TABLE surprise (id integer)")


def downgrade() -> None:
    pass
