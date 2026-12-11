"""Casted-literal server defaults: stable, so the gate must pass them.

``'{}'::jsonb`` and ``0::bigint`` are literals with a cast, not volatile
functions, so they do not rewrite the table for existing rows.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0351_cast_literal_default"
down_revision: str | None = "0350_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fixture_base",
        sa.Column("settings", sa.Text(), nullable=True, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "fixture_base",
        sa.Column("counter", sa.Text(), nullable=True, server_default=sa.text("0::bigint")),
    )


def downgrade() -> None:
    op.drop_column("fixture_base", "counter")
    op.drop_column("fixture_base", "settings")
