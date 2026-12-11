"""Base migration for the migration-gate fixture pair.

The gate classifies only files ADDED between two refs, so every head fixture
carries this file unchanged and adds exactly one new revision.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0350_base"
down_revision: str | None = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("fixture_base", sa.Column("id", sa.Uuid(), nullable=False))


def downgrade() -> None:
    op.drop_table("fixture_base")
