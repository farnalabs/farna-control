"""Directory membership checks: connection, team-to-group links and check runs.

Adds ``directory_connections``, ``directory_group_links`` and
``directory_check_runs``, each with org-isolation RLS (FORCE) and the
application role grants.

Revision ID: 0415_directory_checks
Revises: 0414_pipeline_run_queue_priority
Create Date: 2026-12-29
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0415_directory_checks"
down_revision: str | None = "0414_pipeline_run_queue_priority"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLES: tuple[str, ...] = ("directory_connections", "directory_group_links", "directory_check_runs")
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")
_RUNNING = "status = 'running'"

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.__TABLE__ OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ENABLE_RLS_SQL = "ALTER TABLE public.__TABLE__ ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.__TABLE__ FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.__TABLE__ FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"


def _base_columns(table: str) -> list[Any]:
    return [
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=f"pk_{table}"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name=f"{table}_organisation_id_fkey"),
    ]


def upgrade() -> None:
    op.create_table(
        "directory_connections",
        *_base_columns("directory_connections"),
        sa.Column("provider", sa.String(length=10), nullable=False),
        sa.Column("domain", sa.String(length=253), nullable=True),
        sa.Column("tenant_id", sa.String(length=36), nullable=True),
        sa.Column("client_id", sa.String(length=255), nullable=False),
        sa.Column("key_id", sa.String(length=255), nullable=True),
        sa.Column("credential_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("match_attribute", sa.String(length=20), nullable=False),
        sa.UniqueConstraint("organisation_id", name="uq_directory_connections_organisation"),
        sa.CheckConstraint("provider IN ('okta', 'entra')", name="ck_directory_connections_provider"),
        sa.CheckConstraint("match_attribute IN ('id', 'mail_nickname')", name="ck_directory_connections_match_attribute"),
    )
    op.create_table(
        "directory_group_links",
        *_base_columns("directory_group_links"),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.String(length=100), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE", name="directory_group_links_team_id_fkey"),
        sa.UniqueConstraint("organisation_id", "team_id", "group_id", name="uq_directory_group_links_team_group"),
    )
    op.create_table(
        "directory_check_runs",
        *_base_columns("directory_check_runs"),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("counts_json", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("findings_json", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("truncated", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["requested_by"], ["accounts.id"], ondelete="SET NULL", name="directory_check_runs_requested_by_fkey"),
        sa.CheckConstraint("status IN ('running', 'succeeded', 'failed')", name="ck_directory_check_runs_status"),
    )
    for table in _TABLES:
        op.create_index(f"ix_{table}_organisation_id", table, ["organisation_id"])
    op.create_index("ix_directory_group_links_team_id", "directory_group_links", ["team_id"])
    op.create_index("ix_directory_check_runs_org_started", "directory_check_runs", ["organisation_id", "started_at"])
    op.create_index("uq_directory_check_runs_one_running", "directory_check_runs", ["organisation_id"], unique=True, postgresql_where=sa.text(_RUNNING), sqlite_where=sa.text(_RUNNING))
    for table in _TABLES:
        # migration-gate: additive-sql
        op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", table))
        for role in _APP_ROLES:
            # migration-gate: additive-sql
            op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))
        # migration-gate: additive-sql
        op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", table))
        # migration-gate: additive-sql
        op.execute(_FORCE_RLS_SQL.replace("__TABLE__", table))
        # migration-gate: additive-sql
        op.execute(_ORG_POLICY_SQL.replace("__TABLE__", table))


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_table(table)
