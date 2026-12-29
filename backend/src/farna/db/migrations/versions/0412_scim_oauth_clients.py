"""SCIM OAuth 2.0 client-credentials clients (FAR-3657).

Adds ``scim_oauth_clients`` with strict (fail-closed) organisation-isolation row
level security. There is no pre-auth bootstrap arm: the token endpoint and the
``/scim/v2`` bearer check scope to the configured SCIM target organisation
before reading a row.

Revision ID: 0412_scim_oauth_clients
Revises: 0412_assistant_context_sources_personal_unique
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0412_scim_oauth_clients"
down_revision: str | None = "0412_assistant_context_sources_personal_unique"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "scim_oauth_clients"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.scim_oauth_clients TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.scim_oauth_clients OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.scim_oauth_clients FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("client_secret_hash", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("generation", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("secret_rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_token_issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="scim_oauth_clients_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="scim_oauth_clients_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL", name="scim_oauth_clients_account_id_fkey"),
        comment="OAuth 2.0 client credentials for SCIM provisioning",
    )
    op.create_index("ix_scim_oauth_clients_client_id", _TABLE, ["client_id"], unique=True)
    op.create_index("ix_scim_oauth_clients_organisation_id", _TABLE, ["organisation_id"])
    op.create_index("ix_scim_oauth_clients_account_id", _TABLE, ["account_id"])
    if op.get_bind().dialect.name != "postgresql":
        return
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.scim_oauth_clients ENABLE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.scim_oauth_clients FORCE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL)


def downgrade() -> None:
    op.drop_table(_TABLE)
