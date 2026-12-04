"""FAR-2939 - continuous-improvement dedupe store and coverage records.

Adds the two append-only records the ``improve-codebase`` and ``bug-hunter``
entries need:

``continuous_improvement_findings``
    The dedupe store: one row per finding, carrying a stable fingerprint and,
    when the finding opened an artefact, the artefact kind (``pull_request`` or
    ``issue``), its reference and whether it is still open.
``continuous_improvement_coverage``
    One row per run, including a run that found nothing, so the negative
    evidence of what was checked survives.

Tenancy
-------
Neither table carries ``organisation_id``. They are children of the org-scoped
``pipelines`` row (and optionally a ``runs`` row), the same aggregate-child
shape as the licence-gate records (migration 0373). Every application read
resolves the pipeline under the caller's organisation context first, then
filters by ``pipeline_id``; there is no direct by-id child read. This keeps them
out of the RLS tenant census without weakening it — there is no tenant column to
bypass, because the only supported path is through the scoped parent.

Cost / safety
-------------
Two new tables and their indexes only; no existing table is touched, no row
rewrite and no backfill.

Downgrade
---------
Drops both tables. **DATA LOSS** for every finding and coverage row written
after this migration.

Revision ID: 0374_continuous_improvement
Revises: 0373_licence_gate
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0374_continuous_improvement"
down_revision: str | None = "0373_licence_gate"
branch_labels = None
depends_on = None

# Role-guarded grant, same shape as 0352_baseline_privileges / 0373. __ROLE__ is
# a fixed, code-owned role name, never external input.
_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

# Re-declared locally rather than imported from ``farna.db.models.base``:
# Alembic migration files are frozen historical snapshots and are excluded from
# the duplicate-constant gate, so each migration keeps its own copy and never
# depends on a model module that may move or change after this revision ships.
_UUID_DEFAULT_SQL = "gen_random_uuid()"
_ARTEFACT_KIND_CHECK = "artefact_kind IS NULL OR artefact_kind IN ('pull_request', 'issue')"
_COVERAGE_OUTCOME_CHECK = "outcome IN ('found', 'nothing_found', 'duplicate_suppressed')"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "continuous_improvement_findings",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("pipeline_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("entry_slug", sa.String(length=64), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("path", sa.String(length=1024), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=True),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("artefact_kind", sa.String(length=20), nullable=True),
        sa.Column("artefact_ref", sa.String(length=512), nullable=True),
        sa.Column("is_open", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_continuous_improvement_findings"),
        sa.ForeignKeyConstraint(
            ["pipeline_id"],
            ["pipelines.id"],
            ondelete="CASCADE",
            name="fk_ci_findings_pipeline_id",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="SET NULL",
            name="fk_ci_findings_run_id",
        ),
        sa.CheckConstraint(_ARTEFACT_KIND_CHECK, name="ck_ci_findings_artefact_kind"),
    )
    op.create_index("ix_continuous_improvement_findings_pipeline_id", "continuous_improvement_findings", ["pipeline_id"])
    op.create_index("ix_continuous_improvement_findings_run_id", "continuous_improvement_findings", ["run_id"])
    op.create_index("ix_ci_findings_pipeline_fingerprint", "continuous_improvement_findings", ["pipeline_id", "fingerprint"])
    op.create_index("ix_ci_findings_pipeline_created", "continuous_improvement_findings", ["pipeline_id", "created_at"])
    _grant("continuous_improvement_findings")

    op.create_table(
        "continuous_improvement_coverage",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("pipeline_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("entry_slug", sa.String(length=64), nullable=False),
        sa.Column("checked", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("findings_found", sa.Integer(), nullable=False),
        sa.Column("emitted", sa.Integer(), nullable=False),
        sa.Column("suppressed", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=30), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_continuous_improvement_coverage"),
        sa.ForeignKeyConstraint(
            ["pipeline_id"],
            ["pipelines.id"],
            ondelete="CASCADE",
            name="fk_ci_coverage_pipeline_id",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="SET NULL",
            name="fk_ci_coverage_run_id",
        ),
        sa.CheckConstraint(_COVERAGE_OUTCOME_CHECK, name="ck_ci_coverage_outcome"),
    )
    op.create_index("ix_continuous_improvement_coverage_pipeline_id", "continuous_improvement_coverage", ["pipeline_id"])
    op.create_index("ix_continuous_improvement_coverage_run_id", "continuous_improvement_coverage", ["run_id"])
    op.create_index("ix_ci_coverage_pipeline_created", "continuous_improvement_coverage", ["pipeline_id", "created_at"])
    _grant("continuous_improvement_coverage")


def downgrade() -> None:
    op.drop_table("continuous_improvement_coverage")
    op.drop_table("continuous_improvement_findings")
