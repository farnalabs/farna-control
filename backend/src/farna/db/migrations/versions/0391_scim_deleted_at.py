"""FAR-3549 - separate SCIM deletion (hidden) from deactivation (active=false).

A SCIM User resource is the org membership. Before this migration any
``deactivated_at`` tombstone made the membership absent from SCIM reads, so
``PATCH active=false`` (a suspended-but-readable resource per RFC 7644) and
``DELETE`` (a removed resource) were conflated. This adds a distinct
``org_memberships.scim_deleted_at`` marker:

* ``deactivated_at`` stays the access-revocation / ``active=false`` marker and
  a deactivated membership remains a readable SCIM resource with
  ``active=false``;
* ``scim_deleted_at`` marks a SCIM ``DELETE`` and excludes the resource from
  GET/LIST (404 ``noTarget``).

Backfill
--------
Existing rows with ``deactivated_at IS NOT NULL`` predate the distinction:
every one of them was already invisible to SCIM reads (the old code treated
any tombstone as absent). They are stamped ``scim_deleted_at = deactivated_at``
so the migration does not suddenly expose previously deprovisioned users. New
``active=false`` writes leave ``scim_deleted_at`` NULL, making the resource
visible and inactive.

Shape
-----
A single nullable ``timestamptz`` column with no server default: the
``ADD COLUMN`` is metadata-only on Postgres. Tenancy is unchanged (the table
already has RLS and grants). The backfill touches only rows with a non-null
``deactivated_at`` and is idempotent within an upgrade (``WHERE
scim_deleted_at IS NULL``). A downgrade drops the column and loses the
distinction, so a later re-upgrade stamps every deactivated row as
SCIM-deleted - matching the downgraded pre-0391 conflated semantics.

Downgrade
---------
Drops the column, restoring the pre-0391 shape. The deactivation markers
remain, so downgraded behaviour matches the old conflated tombstone policy.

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

# Pre-existing tombstones were all invisible to SCIM; stamp them as deleted so
# the new distinction does not resurrect them as active=false resources.
_BACKFILL_SCIM_DELETED = "UPDATE org_memberships SET scim_deleted_at = deactivated_at WHERE deactivated_at IS NOT NULL AND scim_deleted_at IS NULL"


def upgrade() -> None:
    op.add_column(
        "org_memberships",
        sa.Column("scim_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(_BACKFILL_SCIM_DELETED)  # migration-gate: data-only


def downgrade() -> None:
    op.drop_column("org_memberships", "scim_deleted_at")
