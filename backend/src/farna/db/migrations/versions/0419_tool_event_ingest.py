"""Authenticated runtime tool-event ingest storage.

Adds the org-scoped ``run_tool_events`` accepted-event table and the
``run_tool_event_streams`` per-run ordering/rejection state table, both with
strict org-isolation RLS and application role grants.

Revision ID: 0419_tool_event_ingest
Revises: 0418_guardrail_evasion_measurements
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0419_tool_event_ingest"
down_revision: str | None = "0418_guardrail_evasion_measurements"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_EVENTS_TABLE = "run_tool_events"
_STREAMS_TABLE = "run_tool_event_streams"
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
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.__TABLE__ FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"
_ENABLE_RLS_SQL = "ALTER TABLE public.__TABLE__ ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.__TABLE__ FORCE ROW LEVEL SECURITY"


def _create_run_tool_events() -> None:
    op.create_table(
        _EVENTS_TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("call_id", sa.String(length=128), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("seam", sa.String(length=32), nullable=False),
        sa.Column("runtime", sa.String(length=128), nullable=False),
        sa.Column("tool", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("args_json", postgresql.JSONB(), nullable=False),
        sa.Column("provenance", sa.String(length=16), server_default="reported", nullable=False),
        sa.Column("witnessed_via", sa.String(length=255), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_run_tool_events"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="run_tool_events_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE", name="run_tool_events_run_id_fkey"),
        sa.UniqueConstraint("run_id", "call_id", "direction", name="uq_run_tool_events_call_direction"),
        sa.CheckConstraint("direction IN ('before', 'after')", name="ck_run_tool_events_direction"),
        sa.CheckConstraint("kind IN ('command', 'tool')", name="ck_run_tool_events_kind"),
        sa.CheckConstraint("seam IN ('loop', 'ingestion_edge', 'node_output_edge')", name="ck_run_tool_events_seam"),
        sa.CheckConstraint("provenance = 'reported'", name="ck_run_tool_events_provenance_reported"),
        sa.CheckConstraint("seq > 0", name="ck_run_tool_events_seq_positive"),
    )
    op.create_index("ix_run_tool_events_organisation_id", _EVENTS_TABLE, ["organisation_id"])
    op.create_index("ix_run_tool_events_run_seq", _EVENTS_TABLE, ["organisation_id", "run_id", "seq"])


def _create_run_tool_event_streams() -> None:
    op.create_table(
        _STREAMS_TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("last_seq", sa.Integer(), server_default="0", nullable=False),
        sa.Column("accepted_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("rejected_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("unavailable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("unavailable_reason", sa.String(length=64), nullable=True),
        sa.Column("unavailable_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_run_tool_event_streams"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="run_tool_event_streams_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE", name="run_tool_event_streams_run_id_fkey"),
        sa.UniqueConstraint("run_id", name="uq_run_tool_event_streams_run"),
        sa.CheckConstraint("last_seq >= 0", name="ck_run_tool_event_streams_last_seq"),
        sa.CheckConstraint("accepted_count >= 0", name="ck_run_tool_event_streams_accepted_count"),
        sa.CheckConstraint("rejected_count >= 0", name="ck_run_tool_event_streams_rejected_count"),
    )
    op.create_index("ix_run_tool_event_streams_organisation_id", _STREAMS_TABLE, ["organisation_id"])


def _install_rls_and_grants(table: str) -> None:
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


def upgrade() -> None:
    _create_run_tool_events()
    _create_run_tool_event_streams()
    if op.get_bind().dialect.name != "postgresql":
        return
    _install_rls_and_grants(_EVENTS_TABLE)
    _install_rls_and_grants(_STREAMS_TABLE)


def downgrade() -> None:
    op.drop_table(_STREAMS_TABLE)
    op.drop_table(_EVENTS_TABLE)
