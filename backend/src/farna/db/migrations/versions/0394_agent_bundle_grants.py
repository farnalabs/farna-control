"""Agent bundle-fetch grants: dedicated credential table and lookup.

Adds ``agent_bundle_grants`` on top of ``0393_snapshot_agent_pins``:

* a first-class per-attempt credential table binding organisation, run,
  snapshot, node, dispatch attempt, agent version, exact bundle digest and
  audience, with hashed secret storage and no refresh path;
* same-organisation composite FKs to immutable ``agent_versions`` (RESTRICT)
  and ``pipeline_snapshots`` (CASCADE), plus the run FK;
* a SECURITY DEFINER prefix lookup so the dedicated-grant endpoint can resolve
  the organisation before entering its RLS context;
* database RLS org-isolation policy, role grants and tenant-scope coverage.

Revision ID: 0394_agent_bundle_grants
Revises: 0393_snapshot_agent_pins
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0394_agent_bundle_grants"
down_revision: str | None = "0393_snapshot_agent_pins"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_UUID_DEFAULT_SQL = "gen_random_uuid()"
_TABLE = "agent_bundle_grants"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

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

_LOOKUP_FUNCTION_SQL = """
CREATE FUNCTION public.lookup_agent_bundle_grant_org(lookup_prefix_value text) RETURNS uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$ SELECT organisation_id FROM agent_bundle_grants WHERE lookup_prefix = lookup_prefix_value LIMIT 1 $$;
"""

_GRANT_FUNCTION_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.lookup_agent_bundle_grant_org(text) TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_FUNCTION_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER FUNCTION public.lookup_agent_bundle_grant_org(text) OWNER TO farna_control_migrate';
    END IF;
END $$;
"""


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def _create_agent_bundle_grants() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.String(length=255), nullable=False),
        sa.Column("agent_version_id", sa.Uuid(), nullable=False),
        sa.Column("bundle_digest", sa.String(length=64), nullable=False),
        sa.Column("audience", sa.String(length=64), server_default="agent-bundle-fetch", nullable=False),
        sa.Column("lookup_prefix", sa.String(length=8), nullable=False),
        sa.Column("hashed_secret", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(length=32), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_bundle_grants"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="agent_bundle_grants_organisation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_agent_bundle_grants_run",
        ),
        sa.ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            ["agent_versions.id", "agent_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_bundle_grants_agent_version",
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "organisation_id"],
            ["pipeline_snapshots.id", "pipeline_snapshots.organisation_id"],
            ondelete="CASCADE",
            name="fk_agent_bundle_grants_snapshot",
        ),
        sa.UniqueConstraint("lookup_prefix", name="uq_agent_bundle_grants_lookup_prefix"),
        sa.CheckConstraint("length(bundle_digest) = 64", name="ck_agent_bundle_grants_bundle_digest_len"),
        sa.CheckConstraint("length(lookup_prefix) = 8", name="ck_agent_bundle_grants_lookup_prefix_len"),
        sa.CheckConstraint("length(hashed_secret) = 64", name="ck_agent_bundle_grants_hashed_secret_len"),
        sa.CheckConstraint("attempt_id <> ''", name="ck_agent_bundle_grants_attempt_id_not_empty"),
        sa.CheckConstraint("audience <> ''", name="ck_agent_bundle_grants_audience_not_empty"),
        sa.CheckConstraint(
            "revoked_reason IS NULL OR revoked_reason IN ('node_completed', 'run_teardown', 'sweep', 'superseded')",
            name="ck_agent_bundle_grants_revoked_reason",
        ),
    )
    op.create_index("ix_agent_bundle_grants_organisation_id", _TABLE, ["organisation_id"])
    op.create_index(
        "uq_agent_bundle_grants_live_attempt",
        _TABLE,
        ["organisation_id", "run_id", "node_id", "attempt_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_agent_bundle_grants_live_run",
        _TABLE,
        ["organisation_id", "run_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index("ix_agent_bundle_grants_node", _TABLE, ["organisation_id", "run_id", "node_id"])


def _install_lookup_function() -> None:
    # migration-gate: additive-sql
    op.execute(_LOOKUP_FUNCTION_SQL)
    # migration-gate: additive-sql
    op.execute(_OWNER_FUNCTION_SQL)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_FUNCTION_SQL.replace("__ROLE__", role))


def _install_rls_and_grants() -> None:
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", _TABLE))
    _grant(_TABLE)
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL.replace("__TABLE__", _TABLE))


def upgrade() -> None:
    _create_agent_bundle_grants()
    _install_lookup_function()
    _install_rls_and_grants()


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS public.lookup_agent_bundle_grant_org(text)")
    op.drop_table(_TABLE)
