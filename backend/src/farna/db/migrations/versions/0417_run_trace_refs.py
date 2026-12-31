"""Run trace references — per-node pointers to external traces.

Adds the org-scoped ``run_trace_refs`` table with strict organisation-isolation
row level security. The row stores only the small pointer (host, project,
tags, observed session id and an optional outbound link), never trace content.

Revision ID: 0417_run_trace_refs
Revises: 0416_run_budget_reservations_terminal_prune_index
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0417_run_trace_refs"
down_revision: str | None = "0416_run_budget_reservations_terminal_prune_index"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "run_trace_refs"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.run_trace_refs TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.run_trace_refs OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.run_trace_refs FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Text(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("host", sa.String(length=512), nullable=True),
        sa.Column("project_id", sa.String(length=255), nullable=True),
        sa.Column("run_tag", sa.String(length=255), nullable=False),
        sa.Column("node_tag", sa.String(length=512), nullable=False),
        sa.Column("attempt_tag", sa.String(length=64), nullable=False),
        sa.Column("session_id", sa.String(length=255), nullable=True),
        sa.Column("link", sa.Text(), nullable=True),
        sa.Column("link_kind", sa.String(length=16), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provenance", postgresql.JSONB(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="run_trace_refs_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="run_trace_refs_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE", name="run_trace_refs_run_id_fkey"),
        sa.UniqueConstraint("run_id", "node_id", "attempt", "provider", name="uq_run_trace_refs_run_node_attempt_provider"),
        sa.CheckConstraint("attempt >= 0", name="ck_run_trace_refs_attempt_non_negative"),
        sa.CheckConstraint("status IN ('configured', 'session_seen', 'confirmed', 'pending', 'stale', 'absent', 'unverifiable')", name="ck_run_trace_refs_status"),
        sa.CheckConstraint("link_kind IS NULL OR link_kind IN ('session', 'trace')", name="ck_run_trace_refs_link_kind"),
    )
    op.create_index("ix_run_trace_refs_organisation_id", _TABLE, ["organisation_id"])
    op.create_index("ix_run_trace_refs_organisation_run", _TABLE, ["organisation_id", "run_id"])
    if op.get_bind().dialect.name != "postgresql":
        return
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.run_trace_refs ENABLE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.run_trace_refs FORCE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL)


def downgrade() -> None:
    op.drop_table(_TABLE)
