"""0397_workspace_rules - read-only workspace rules state on the organisation row.

Adds ``organisations.workspace_rules_json``: one organisation-scoped JSONB
document holding the repository rule source, the compiled rule artefact, its
canonical digest and the pinned digest. The compiled artefact is never editable
in the product (the read API exposes the state read-only and the ORM raises on
in-place compiled artefact updates).

Tenancy
-------
``organisations`` is the organisation root table; it already carries its
table-level role grants and needs no org-isolation RLS policy.

Cost / safety
-------------
Adds one NOT NULL JSONB column with an empty-object server default so existing
rows receive ``{}`` without a table rewrite beyond the column metadata. The ORM
and API treat ``{}`` as the source-missing state.

Downgrade
---------
Drops ``organisations.workspace_rules_json``. **DATA LOSS** for every workspace
rules state recorded after this migration.

Revision ID: 0397_workspace_rules
Revises: 0396_scim_unassigned
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0397_workspace_rules"
down_revision: str | None = "0396_scim_unassigned"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "organisations",
        sa.Column(
            "workspace_rules_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("organisations", "workspace_rules_json")
