"""Additive head fixture: every change expands, so the gate must pass it."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0351_additive"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fixture_base", sa.Column("added", sa.String(length=10), nullable=True))
    op.create_table("fixture_new", sa.Column("id", sa.Uuid(), nullable=False))
    # An index on the table created above is safe non-concurrently.
    op.create_index("ix_fixture_new_id", "fixture_new", ["id"])
    # An index on an existing table must be CONCURRENTLY.
    op.create_index("ix_fixture_base_added", "fixture_base", ["added"], postgresql_concurrently=True)
    op.create_check_constraint("ck_fixture_base_added", "fixture_base", "added IS NOT NULL", postgresql_not_valid=True)
    op.execute("UPDATE fixture_base SET added = 'x' WHERE added IS NULL")  # migration-gate: data-only
    # migration-gate: additive-sql
    op.execute("ALTER TABLE fixture_base VALIDATE CONSTRAINT ck_fixture_base_added")


def downgrade() -> None:
    op.drop_constraint("ck_fixture_base_added", "fixture_base", type_="check")
    op.drop_index("ix_fixture_base_added", table_name="fixture_base")
    op.drop_index("ix_fixture_new_id", table_name="fixture_new")
    op.drop_table("fixture_new")
    op.drop_column("fixture_base", "added")
