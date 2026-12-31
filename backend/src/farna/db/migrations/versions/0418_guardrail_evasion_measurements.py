"""Guardrail adversarial-evasion measurements.

Adds the org-scoped ``guardrail_evasion_measurements`` table with strict
organisation-isolation row level security. Each row stores one pipeline
measurement: aggregate counts/rate plus value-free per-guardrail details in
``details_json``. The sufficiency CHECK enforces that a rate exists iff the
tested-variant count reached the sample minimum.

Revision ID: 0418_guardrail_evasion_measurements
Revises: 0417_run_trace_refs
Create Date: 2026-12-31
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0418_guardrail_evasion_measurements"
down_revision: str | None = "0417_run_trace_refs"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "guardrail_evasion_measurements"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.guardrail_evasion_measurements TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.guardrail_evasion_measurements OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.guardrail_evasion_measurements FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"

_SUFFICIENCY_SQL = "(sufficient AND tested_variants >= sample_minimum AND evasion_rate IS NOT NULL) OR (NOT sufficient AND tested_variants < sample_minimum AND evasion_rate IS NULL)"

_DESC_INDEX_SQL = "CREATE INDEX IF NOT EXISTS ix_guardrail_evasion_measurements_org_pipeline_measured ON public.guardrail_evasion_measurements (organisation_id, pipeline_id, measured_at DESC)"


def _base_columns() -> list[Any]:
    return [
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="guardrail_evasion_measurements_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="guardrail_evasion_measurements_organisation_id_fkey"),
    ]


def upgrade() -> None:
    op.create_table(
        _TABLE,
        *_base_columns(),
        sa.Column("pipeline_id", sa.Uuid(), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("corpus_version", sa.String(length=32), nullable=False),
        sa.Column("envelope_version", sa.String(length=32), nullable=False),
        sa.Column("baseline_detected", sa.Integer(), nullable=False),
        sa.Column("tested_variants", sa.Integer(), nullable=False),
        sa.Column("evaded_variants", sa.Integer(), nullable=False),
        sa.Column("evasion_rate", sa.Float(), nullable=True),
        sa.Column("sample_minimum", sa.Integer(), nullable=False),
        sa.Column("sufficient", sa.Boolean(), nullable=False),
        sa.Column("details_json", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.ForeignKeyConstraint(["pipeline_id"], ["pipelines.id"], ondelete="CASCADE", name="guardrail_evasion_measurements_pipeline_id_fkey"),
        sa.CheckConstraint("baseline_detected >= 0", name="ck_guardrail_evasion_baseline_non_negative"),
        sa.CheckConstraint("tested_variants >= 0", name="ck_guardrail_evasion_tested_non_negative"),
        sa.CheckConstraint("evaded_variants >= 0", name="ck_guardrail_evasion_evaded_non_negative"),
        sa.CheckConstraint("evaded_variants <= tested_variants", name="ck_guardrail_evasion_evaded_within_tested"),
        sa.CheckConstraint("sample_minimum >= 1", name="ck_guardrail_evasion_sample_minimum_positive"),
        sa.CheckConstraint("evasion_rate IS NULL OR (evasion_rate >= 0 AND evasion_rate <= 1)", name="ck_guardrail_evasion_rate_range"),
        sa.CheckConstraint(_SUFFICIENCY_SQL, name="ck_guardrail_evasion_sufficiency"),
    )
    op.create_index("ix_guardrail_evasion_measurements_organisation_id", _TABLE, ["organisation_id"])
    if op.get_bind().dialect.name != "postgresql":
        return
    # migration-gate: additive-sql
    op.execute(_DESC_INDEX_SQL)
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.guardrail_evasion_measurements ENABLE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.guardrail_evasion_measurements FORCE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL)


def downgrade() -> None:
    op.drop_table(_TABLE)
