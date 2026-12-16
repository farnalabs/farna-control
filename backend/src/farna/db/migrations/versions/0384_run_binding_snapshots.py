"""SNAP-01 - immutable run binding snapshots.

Adds ``run_binding_snapshots``: one immutable row per closed port slot for a
run, recording contract version, adapter identity/version/digest, manifest
digest, resolved capabilities and deltas, model identity provenance and the
frozen dispatch binding configuration. A BEFORE UPDATE trigger rejects every
update after mint; DELETE remains available for the run cascade.

Revision ID: 0384_run_binding_snapshots
Revises: 0383_observation_captures
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0384_run_binding_snapshots"
down_revision: str | None = "0383_observation_captures"
branch_labels = None
depends_on = None

_SLOTS = (
    "agent_runtime",
    "model_endpoint",
    "execution_environment",
    "rules_projection",
    "policy_decision",
    "policy_enforcement",
    "tracker",
    "source_host",
)
_PROVENANCE_CLASSES = ("observed", "derived", "reported", "unavailable")
_SLOT_CHECK = "slot IN (" + ", ".join(f"'{value}'" for value in _SLOTS) + ")"
_PROVENANCE_CHECK = "model_identity_provenance_class IN (" + ", ".join(f"'{value}'" for value in _PROVENANCE_CLASSES) + ")"

_GRANT_READ_WRITE = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_IMMUTABILITY_FUNCTION = """
CREATE OR REPLACE FUNCTION public.run_binding_snapshots_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'run_binding_snapshots are immutable after mint: UPDATE is not permitted';
END;
$$;
"""


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_READ_WRITE.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "run_binding_snapshots",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("slot", sa.String(length=64), nullable=False),
        sa.Column("contract_version", sa.String(length=32), nullable=False),
        sa.Column("adapter_identifier", sa.String(length=255), nullable=False),
        sa.Column("adapter_version", sa.String(length=128), nullable=False),
        sa.Column("adapter_digest", sa.String(length=128), nullable=False),
        sa.Column("manifest_digest", sa.String(length=128), nullable=False),
        sa.Column("resolved_capabilities", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("capability_deltas", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("model_requested_class", sa.String(length=255), nullable=True),
        sa.Column("model_requested_identity", sa.String(length=255), nullable=True),
        sa.Column("model_served_identity", sa.String(length=255), nullable=True),
        sa.Column("model_identity_origin", sa.String(length=128), nullable=True),
        sa.Column("model_identity_provenance_class", sa.String(length=32), nullable=False),
        sa.Column("model_identity_provenance_method", sa.String(length=255), nullable=True),
        sa.Column("model_identity_provenance_author", sa.String(length=255), nullable=True),
        sa.Column("model_identity_provenance_reason", sa.Text(), nullable=True),
        sa.Column("binding_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_run_binding_snapshots"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_run_binding_snapshots_run_id",
        ),
        sa.UniqueConstraint("run_id", "slot", name="uq_run_binding_snapshots_run_slot"),
        sa.CheckConstraint(_SLOT_CHECK, name="ck_run_binding_snapshots_slot"),
        sa.CheckConstraint(_PROVENANCE_CHECK, name="ck_run_binding_snapshots_model_identity_provenance_class"),
    )
    op.create_index("ix_run_binding_snapshots_run_id", "run_binding_snapshots", ["run_id"])
    # migration-gate: additive-sql
    op.execute(_IMMUTABILITY_FUNCTION)
    # migration-gate: additive-sql
    op.execute("CREATE TRIGGER run_binding_snapshots_no_update BEFORE UPDATE ON public.run_binding_snapshots FOR EACH ROW EXECUTE FUNCTION public.run_binding_snapshots_immutable();")
    _grant("run_binding_snapshots")


def downgrade() -> None:
    # migration-gate: additive-sql
    op.execute("DROP TRIGGER IF EXISTS run_binding_snapshots_no_update ON public.run_binding_snapshots;")
    # migration-gate: additive-sql
    op.execute("DROP FUNCTION IF EXISTS public.run_binding_snapshots_immutable();")
    op.drop_index("ix_run_binding_snapshots_run_id", table_name="run_binding_snapshots")
    op.drop_table("run_binding_snapshots")
