"""KEYS-04 - record the API key revocation reason on org_api_keys.

A revoked run-scoped key must block every new broker-token mint (a revoked key
cannot mint a new broker token), while the run-teardown seal's revocation at
terminalisation must still allow a recovered/overridden run to rotate to a
fresh credential. The revocation FACT alone cannot distinguish the two, so this
migration adds a nullable ``revocation_reason`` column (``operator``,
``key_rotation``, ``run_teardown``, ``account_decommissioned``).

Shape
-----
* ``org_api_keys.revocation_reason`` — nullable ``varchar(40)`` with no server
  default, so the ``ADD COLUMN`` is metadata-only on Postgres (no table
  rewrite, no backfill). Legacy revoked rows stay NULL and are treated
  conservatively (a revoked key blocks a new mint).

Tenancy
-------
``org_api_keys`` already carries its organisation RLS policy and table-level
role grants; adding a nullable column needs no new grant or policy.

Cost / safety
-------------
One metadata-only ``ADD COLUMN``. No existing row is rewritten.

Downgrade
---------
Drops the column, restoring the pre-0389 shape. **DATA LOSS** for the recorded
revocation reasons.

Revision ID: 0389_org_api_keys_revocation_reason
Revises: 0388_detection_only_outputs
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0389_org_api_keys_revocation_reason"
down_revision: str | None = "0388_detection_only_outputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN (no table rewrite).
    op.add_column(
        "org_api_keys",
        sa.Column("revocation_reason", sa.String(length=40), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("org_api_keys", "revocation_reason")
