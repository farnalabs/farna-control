"""0399_workspace_rules - read-only workspace rules state on the organisation row.

Adds the nullable ``organisations.workspace_rules_json`` JSONB column: one
organisation-scoped document holding the repository rule source, the compiled
rule artefact, its canonical digest and the pinned digest. The compiled
artefact is never editable in the product: the read API is GET-only and an ORM
update that changes a recorded compiled artefact field raises.

Tenancy
-------
``organisations`` is the organisation root table; it already carries its
table-level role grants and needs no org-isolation RLS policy.

Cost / safety
-------------
Adds one nullable JSONB column, which is expand-only: existing rows keep NULL
and no table rewrite or backfill runs. A NULL value is read as the
source-missing state.

Downgrade
---------
Drops ``organisations.workspace_rules_json``. **DATA LOSS** for every workspace
rules state recorded after this migration.

Revision ID: 0399_workspace_rules
Revises: 0398_pipeline_config_json
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0399_workspace_rules"
down_revision: str | None = "0398_pipeline_config_json"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "organisations",
        sa.Column(
            "workspace_rules_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("organisations", "workspace_rules_json")
