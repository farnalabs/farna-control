"""FAR-3226 - persist the SCIM externalId on Users (memberships) and Groups (teams).

The SCIM 2.0 resource id is Farna Control's internal UUID, so the
client-supplied ``externalId`` was accepted on writes and discarded. An IdP that
created a resource with ``externalId=X`` then searched ``externalId eq "X"``
never matched and re-created a duplicate. This migration adds the durable column
so the value survives and can be filtered and echoed.

Shape
-----
* ``org_memberships.scim_external_id`` — a SCIM User resource is a membership
  in an organisation (the Account is account-global), so the IdP identifier is
  stored on the membership.
* ``teams.scim_external_id`` — a SCIM Group resource is an internal Team.
* Both are nullable with no server default, so the ``ADD COLUMN`` is
  metadata-only on Postgres (no table rewrite, no backfill). An absent
  externalId stays NULL.
* Each column carries a partial unique index scoped to the organisation:
  unique within an organisation where the value is NOT NULL, excluding
  soft-deleted teams. The same value may be reused across organisations.

Tenancy
-------
Both tables already carry their organisation RLS policy and table-level role
grants; adding nullable columns needs no new grant or policy.

Cost / safety
-------------
Two metadata-only ``ADD COLUMN`` operations plus two non-concurrent partial
unique indexes (the migration runs in one transaction; the tables are small
and the index build is bounded by existing rows, all NULL at upgrade time).
No existing row is rewritten and no data is moved.

Downgrade
---------
Drops both indexes and both columns, restoring the exact pre-0380 shape.
**DATA LOSS** for every SCIM externalId written after this migration.

Revision ID: 0380_scim_external_id
Revises: 0379_schema_release_identity
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0380_scim_external_id"
down_revision: str | None = "0379_schema_release_identity"
branch_labels = None
depends_on = None

# Partial unique indexes: the object analyser cannot model a partial predicate,
# so they are declared as additive SQL like 0378's pending-expiry index.
_MEMBERSHIP_EXTERNAL_ID_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_org_memberships_org_scim_external_id
ON org_memberships (organisation_id, scim_external_id)
WHERE scim_external_id IS NOT NULL
"""

_TEAM_EXTERNAL_ID_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_organisation_scim_external_id
ON teams (organisation_id, scim_external_id)
WHERE scim_external_id IS NOT NULL AND deleted_at IS NULL
"""


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN (no table rewrite).
    op.add_column(
        "org_memberships",
        sa.Column("scim_external_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "teams",
        sa.Column("scim_external_id", sa.String(length=255), nullable=True),
    )
    op.execute(_MEMBERSHIP_EXTERNAL_ID_INDEX)  # migration-gate: additive-sql
    op.execute(_TEAM_EXTERNAL_ID_INDEX)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index("uq_teams_organisation_scim_external_id", table_name="teams")
    op.drop_index("uq_org_memberships_org_scim_external_id", table_name="org_memberships")
    op.drop_column("teams", "scim_external_id")
    op.drop_column("org_memberships", "scim_external_id")
