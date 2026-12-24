"""FAR-3570 - add pipelines.config_json.

Adds a non-null ``jsonb`` pipeline-configuration column holding optional
pipeline-level declarations (currently the ``onboarding_job`` safety contract).
The value is frozen verbatim onto ``pipeline_snapshots.config_json`` at
snapshot creation and validated by ``GraphValidator`` on save and run.

Shape
-----
One nullable column with a constant ``'{}'::jsonb`` server default, so the
``ADD COLUMN`` is metadata-only and expand-only on PostgreSQL 11+ (no table
rewrite, no backfill). Legacy NULL rows read as the empty declaration, a no-op
for pipelines without an onboarding job policy; the application always writes
an object.

Tenancy
-------
``pipelines`` already carries its organisation RLS policy and role grants;
adding a column needs no new grant or policy.

Downgrade
---------
Drops the column, restoring the pre-0396 shape. **DATA LOSS** for any stored
``config_json`` declarations.

Revision ID: 0396_pipeline_config_json
Revises: 0393_ticket_to_pr_deliveries
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0396_pipeline_config_json"
down_revision: str | None = "0393_ticket_to_pr_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipelines",
        sa.Column(
            "config_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("pipelines", "config_json")
