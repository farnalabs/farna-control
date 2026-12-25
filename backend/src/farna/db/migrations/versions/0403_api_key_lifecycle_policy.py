"""KEYS-05 - key lifecycle automation policy metadata on org_api_keys.

Adds the metadata-only columns the key lifecycle sweep needs:

* ``rotation_interval_days`` — optional scheduled rotation cadence (positive
  integer days; NULL = no scheduled rotation).
* ``rotation_due_at`` — derived due timestamp; set when the interval is
  configured or the key is rotated, so the sweep selects due keys without
  recomputing date arithmetic per row.
* ``expiry_notice_sent_at`` — when an expiry notice was emitted for the key,
  so a notice is sent once per expiry window and not on every sweep tick.

No credential material is added or changed: the table still stores only the
lookup prefix and the SHA-256 hash. The CHECK constraint refuses a zero or
negative rotation interval.

Shape
-----
Three nullable ``ADD COLUMN`` statements and one CHECK constraint on a small
table (org_api_keys); no backfill and no table rewrite.

Tenancy
-------
``org_api_keys`` already carries its organisation RLS policy and table-level
role grants; adding nullable columns needs no new grant or policy.

Downgrade
---------
Drops the CHECK constraint and the three columns. **DATA LOSS** for the
stored lifecycle policy metadata.

Revision ID: 0403_api_key_lifecycle_policy
Revises: 0402_agent_version_purge_triggers
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0403_api_key_lifecycle_policy"
down_revision: str | None = "0402_agent_version_purge_triggers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "org_api_keys",
        sa.Column("rotation_interval_days", sa.Integer(), nullable=True),
    )
    op.add_column(
        "org_api_keys",
        sa.Column("rotation_due_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "org_api_keys",
        sa.Column("expiry_notice_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_org_api_keys_rotation_interval",
        "org_api_keys",
        "rotation_interval_days IS NULL OR rotation_interval_days > 0",
        postgresql_not_valid=True,
    )
    op.execute("ALTER TABLE org_api_keys VALIDATE CONSTRAINT ck_org_api_keys_rotation_interval")  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_constraint("ck_org_api_keys_rotation_interval", "org_api_keys", type_="check")
    op.drop_column("org_api_keys", "expiry_notice_sent_at")
    op.drop_column("org_api_keys", "rotation_due_at")
    op.drop_column("org_api_keys", "rotation_interval_days")
