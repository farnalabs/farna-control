"""Rejected SCIM writes: the record behind the "possibly out of sync" warning.

Adds ``scim_rejected_writes`` (FAR-3656): one coalesced row per organisation,
resource and method for a SCIM write that was answered with an error, with
org-isolation RLS and the application role grants.

Revision ID: 0409_scim_rejected_writes
Revises: 0408_runs_reconcile_candidate_page_index
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0409_scim_rejected_writes"
down_revision: str | None = "0408_runs_reconcile_candidate_page_index"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "scim_rejected_writes"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.scim_rejected_writes TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.scim_rejected_writes OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ENABLE_RLS_SQL = "ALTER TABLE public.scim_rejected_writes ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.scim_rejected_writes FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.scim_rejected_writes FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("resource_type", sa.String(length=10), nullable=False),
        sa.Column("resource_key", sa.String(length=300), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=True),
        sa.Column("user_name", sa.String(length=320), nullable=True),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("method", sa.String(length=6), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("scim_type", sa.String(length=40), nullable=True),
        sa.Column("detail", sa.String(length=500), nullable=False),
        sa.Column("failure_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_scim_rejected_writes"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="scim_rejected_writes_organisation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["acknowledged_by"],
            ["accounts.id"],
            ondelete="SET NULL",
            name="scim_rejected_writes_acknowledged_by_fkey",
        ),
        sa.UniqueConstraint("organisation_id", "resource_type", "resource_key", "method", name="uq_scim_rejected_writes_target"),
        sa.CheckConstraint("resource_type IN ('User', 'Group', 'Directory')", name="ck_scim_rejected_writes_resource_type"),
        sa.CheckConstraint("method IN ('POST', 'PUT', 'PATCH', 'DELETE', 'ANY')", name="ck_scim_rejected_writes_method"),
    )
    op.create_index("ix_scim_rejected_writes_organisation_id", _TABLE, ["organisation_id"])
    op.create_index("ix_scim_rejected_writes_org_open", _TABLE, ["organisation_id", "acknowledged_at", "last_failed_at"])
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL)


def downgrade() -> None:
    op.drop_table(_TABLE)
