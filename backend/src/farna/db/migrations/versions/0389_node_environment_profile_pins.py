"""FAR-3512 - per-node environment-profile pins on pipeline snapshots.

Adds the nullable ``pipeline_snapshots.environment_profile_pins_json`` column
(JSONB) that records the effective environment profile pin for every expanded
sandbox leaf node in a snapshot. Legacy snapshots keep NULL pins and retain the
previous single-profile semantics.

Downgrade
---------
Drops the column. Pin data written after this migration is lost.

Revision ID: 0389_node_environment_profile_pins
Revises: 0388_detection_only_outputs
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0389_node_environment_profile_pins"
down_revision: str | None = "0388_detection_only_outputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipeline_snapshots",
        sa.Column(
            "environment_profile_pins_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("pipeline_snapshots", "environment_profile_pins_json")
