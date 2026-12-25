"""OBS-03 - capture-degraded marker for observation captures.

Adds ``observation_captures.capture_degraded``: true when a scrub failure
replaced the capture payload with a tombstone. Defaults false for existing rows
and clean captures.

Revision ID: 0400_observation_capture_redaction
Revises: 0399_farna_agent_schema
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0400_observation_capture_redaction"
down_revision: str | None = "0399_farna_agent_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "observation_captures",
        sa.Column("capture_degraded", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("observation_captures", "capture_degraded")
