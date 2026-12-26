"""AGT-02 - immutable "based on" provenance for Agents catalogue copies.

Adds a nullable ``catalogue_source`` JSONB column to ``agents``. It records the
source bundle identifier, version, content digest and provenance class for an
Agent copy created from the Agents catalogue; it is written only at copy time
and no Agent update route exposes it. A copy that has never been edited keeps
matching the recorded digest, and re-hashing its live configuration is how the
API reports divergence after the first edit.

Tenancy
-------
``agents`` already carries its organisation RLS policy and table-level role
grants; adding one nullable column needs no new grant or policy.

Cost / safety
-------------
Nullable with no server default, so ``ADD COLUMN`` is metadata-only on Postgres
(no table rewrite, no backfill). Existing Agent rows keep a NULL source.

Downgrade
---------
Drops ``catalogue_source``, restoring the exact pre-0392 shape. **DATA LOSS**
for every catalogue provenance recorded after this migration. The filename
prefix was moved to 0393 to keep a unique numeric slot while the shipped
revision id stays ``0392_agent_catalogue_source``.

Revision ID: 0392_agent_catalogue_source
Revises: 0392_node_environment_profile_pins
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0392_agent_catalogue_source"
down_revision: str | None = "0392_node_environment_profile_pins"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("catalogue_source", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agents", "catalogue_source")
