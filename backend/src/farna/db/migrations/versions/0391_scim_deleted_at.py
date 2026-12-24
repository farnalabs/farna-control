"""FAR-3549 - add org_memberships.scim_deleted_at.

Adds a nullable ``timestamptz`` column separating a SCIM ``DELETE`` from a
deactivation. ``deactivated_at`` stays the access-revocation / ``active=false``
marker and leaves the membership readable; ``scim_deleted_at`` marks a DELETE.
A membership is SCIM-deleted only while both markers are set.

Backfill
--------
Existing rows with ``deactivated_at IS NOT NULL`` were hidden by the prior
conflated policy; they are stamped ``scim_deleted_at = deactivated_at`` so
previously deprovisioned users stay hidden. New ``active=false`` writes leave
``scim_deleted_at`` NULL.

Shape
-----
One nullable column with no server default: metadata-only on Postgres. Tenancy
is unchanged (the table already has RLS and grants). The backfill is idempotent
within an upgrade (``WHERE scim_deleted_at IS NULL``). A downgrade drops the
column and loses the distinction; a later re-upgrade stamps every deactivated
row as SCIM-deleted.

Downgrade
---------
Drops the column, restoring the pre-0391 shape.

Revision ID: 0391_scim_deleted_at
Revises: 0390_org_api_keys_revocation_reason
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0391_scim_deleted_at"
down_revision: str | None = "0390_org_api_keys_revocation_reason"
branch_labels = None
depends_on = None

_BACKFILL_SCIM_DELETED = "UPDATE org_memberships SET scim_deleted_at = deactivated_at WHERE deactivated_at IS NOT NULL AND scim_deleted_at IS NULL"


def upgrade() -> None:
    op.add_column(
        "org_memberships",
        sa.Column("scim_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(_BACKFILL_SCIM_DELETED)  # migration-gate: data-only


def downgrade() -> None:
    op.drop_column("org_memberships", "scim_deleted_at")
