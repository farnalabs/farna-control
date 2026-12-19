"""FAR-3227 - store SCIM User attributes on the org membership.

A SCIM User resource is an organisation membership, not the account-global
identity, so the User attributes an IdP provisions (displayName, the name
sub-attributes, multi-valued emails and the enterprise User extension) are
stored on ``org_memberships`` rather than on ``accounts``.

Shape
-----
* Single-valued scalar columns, all nullable with no server default:
  ``scim_display_name``, ``scim_name_given``, ``scim_name_middle``,
  ``scim_name_family``, ``scim_name_formatted``, ``scim_department``,
  ``scim_division``, ``scim_organization``, ``scim_employee_number`` and
  ``scim_manager_value``.
* ``scim_emails`` is ``jsonb`` (matching ``JSONB_COL`` in the ORM model) holding
  the multi-valued email list (``value``, ``type``, ``primary``), or NULL when
  no list is stored (the serialiser then derives a primary work address from
  the account user name).
* The read-only ``groups`` attribute is computed from team memberships and is
  not stored.

Tenancy
-------
``org_memberships`` already carries its organisation RLS policy and table-level
role grants; adding nullable columns needs no new grant or policy.

Cost / safety
-------------
Every ``ADD COLUMN`` is metadata-only on Postgres (nullable, no server default,
no table rewrite). No existing row is rewritten and no data is moved.

Downgrade
---------
Drops every column added here, restoring the exact pre-0387 shape.
**DATA LOSS** for every SCIM User attribute written after this migration.

Revision ID: 0387_scim_user_attributes
Revises: 0384_scim_external_id (main head; 0385 and 0386 are held by the
train-batch migrations, so this follows main as 0387)
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0387_scim_user_attributes"
down_revision: str | None = "0384_scim_external_id"
branch_labels = None
depends_on = None

_SCALAR_COLUMNS = (
    "scim_display_name",
    "scim_name_given",
    "scim_name_middle",
    "scim_name_family",
    "scim_name_formatted",
    "scim_department",
    "scim_division",
    "scim_organization",
    "scim_employee_number",
    "scim_manager_value",
)


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN (no table rewrite).
    for column in _SCALAR_COLUMNS:
        op.add_column(
            "org_memberships",
            sa.Column(column, sa.String(length=255), nullable=True),
        )
    op.add_column(
        "org_memberships",
        sa.Column("scim_emails", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("org_memberships", "scim_emails")
    for column in reversed(_SCALAR_COLUMNS):
        op.drop_column("org_memberships", column)
