"""FAR-3551 - add org_memberships.scim_unassigned.

Adds a nullable ``jsonb`` column recording the canonical SCIM User attributes
that an IdP explicitly unassigned through PATCH ``remove``. NULL means the
membership has no explicit removals, so the existing "never stored" fallbacks
(displayName/name/emails derived from the account) still apply. Once a writable
optional attribute is removed, its canonical name is stored here and a
subsequent GET/LIST omits it (a removed name sub-attribute renders as null
within the remaining name object) instead of re-deriving a fallback value.

Shape
-----
One nullable column with no server default: metadata-only on Postgres. Tenancy
is unchanged (the table already has RLS and grants).

Downgrade
---------
Drops the column, restoring the pre-0396 shape. **DATA LOSS** for the explicit
unassigned markers; previously removed attributes will render their legacy
fallbacks again.

Revision ID: 0396_scim_unassigned
Revises: 0393_login_lockouts
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0396_scim_unassigned"
down_revision: str | None = "0393_login_lockouts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "org_memberships",
        sa.Column("scim_unassigned", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("org_memberships", "scim_unassigned")
