"""FAR-3351 - policy decision point and enforcement point split (FLOOR-01).

Adds ``policy_decisions``: the control-plane record of a policy decision,
carrying the decision point identity, the action and subject, the
resolved outcome, the evidence payload, and the policy bundle identity,
version and canonical digest the decision was evaluated against. The thin
policy enforcement point in the runtime or runner consumes a read-only or
baked bundle and owns no decision record.

Tenancy
-------
``policy_decisions`` carries ``organisation_id`` and an org-isolation RLS
policy (the plain two-argument NULLIF equality shape). Policy decisions are
org-wide governance evidence read by operators and export paths, so the table
is declared ``org_global`` in ``farna.db.tenant_scope``.

Cost / safety
-------------
One new table and its indexes. No existing table is touched, no row rewrite
and no backfill.

Downgrade
---------
Drops ``policy_decisions``. **DATA LOSS** for every policy decision recorded
after this migration.

Revision ID: 0381_policy_decisions
Revises: 0380_pipeline_create_idempotency
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0381_policy_decisions"
down_revision: str | None = "0380_pipeline_create_idempotency"
branch_labels = None
depends_on = None

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_UUID_DEFAULT_SQL = "gen_random_uuid()"

_RLS_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.policy_decisions USING ((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid))"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "policy_decisions",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("decision_point", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=512), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("policy_bundle_id", sa.String(length=128), nullable=False),
        sa.Column("policy_bundle_version", sa.String(length=64), nullable=False),
        sa.Column("policy_bundle_digest", sa.String(length=64), nullable=False),
        sa.Column("evidence_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_policy_decisions"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="fk_policy_decisions_organisation_id",
        ),
        sa.CheckConstraint("outcome IN ('allow', 'deny')", name="ck_policy_decisions_outcome"),
        sa.CheckConstraint("decision_point = 'control_plane'", name="ck_policy_decisions_decision_point"),
    )
    op.create_index("ix_policy_decisions_org_created", "policy_decisions", ["organisation_id", "created_at"])
    _grant("policy_decisions")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE public.policy_decisions ENABLE ROW LEVEL SECURITY")  # migration-gate: additive-sql
        op.execute("ALTER TABLE public.policy_decisions FORCE ROW LEVEL SECURITY")  # migration-gate: additive-sql
        # migration-gate: additive-sql
        op.execute(_RLS_POLICY_SQL)


def downgrade() -> None:
    op.drop_table("policy_decisions")
