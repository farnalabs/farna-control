"""OBS-03 - capture-degraded marker for observation captures.

Adds ``observation_captures.capture_degraded``: true when a scrub failure
replaced the capture payload with a tombstone. Defaults false for existing rows
and clean captures.

Shape
-----
Expand-only: the column is added NULLABLE with a literal ``false`` server
default and existing rows are backfilled to false in a bounded UPDATE. The ORM
declares the final NOT NULL contract; a later release contraction adds the
NOT NULL constraint once every writer supplies the value.

Revision ID: 0404_observation_capture_redaction
Revises: 0404_bundled_runner_capabilities
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0404_observation_capture_redaction"
down_revision: str | None = "0404_bundled_runner_capabilities"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_CAPTURE_DEGRADED = "UPDATE observation_captures SET capture_degraded = false WHERE capture_degraded IS NULL"


def upgrade() -> None:
    op.add_column(
        "observation_captures",
        sa.Column("capture_degraded", sa.Boolean(), server_default=sa.text("false"), nullable=True),
    )
    op.execute(_BACKFILL_CAPTURE_DEGRADED)  # migration-gate: data-only


def downgrade() -> None:
    op.drop_column("observation_captures", "capture_degraded")
