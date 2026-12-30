"""Release sign-off decisions and stored release evidence packs.

Adds the org-scoped, append-only ``release_evidence_records`` table with strict
org-isolation RLS. Application roles get SELECT and INSERT only (plus DELETE so
an organisation's cascade erasure works); no UPDATE, so a recorded refusal or a
stored pack cannot be rewritten by the application.

Revision ID: 0412_release_evidence_records
Revises: 0412_assistant_context_sources_personal_unique
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0412_release_evidence_records"
down_revision: str | None = "0412_assistant_context_sources_personal_unique"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "release_evidence_records"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'REVOKE UPDATE ON TABLE public.release_evidence_records FROM __ROLE__';
        EXECUTE 'GRANT SELECT,INSERT,DELETE ON TABLE public.release_evidence_records TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.release_evidence_records OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("from_ref", sa.String(length=255), nullable=False),
        sa.Column("to_ref", sa.String(length=255), nullable=False),
        sa.Column("head_sha", sa.String(length=64), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("policy", sa.String(length=32), nullable=False),
        sa.Column("signer_identity", sa.String(length=255), nullable=False),
        sa.Column("signer_email", sa.Text(), nullable=True),
        sa.Column("second_approver_identity", sa.String(length=255), nullable=True),
        sa.Column("second_approver_email", sa.Text(), nullable=True),
        sa.Column("commit_shas", postgresql.JSONB(), nullable=False),
        sa.Column("tickets", postgresql.JSONB(), nullable=False),
        sa.Column("run_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pack_size", sa.Integer(), nullable=True),
        sa.Column("pack_zip", sa.LargeBinary(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_release_evidence_records"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"], ondelete="CASCADE", name="release_evidence_records_organisation_id_fkey"),
        sa.CheckConstraint("outcome IN ('signed', 'refused')", name="ck_release_evidence_records_outcome"),
        sa.CheckConstraint("(outcome = 'signed') = (pack_zip IS NOT NULL)", name="ck_release_evidence_records_pack"),
    )
    op.create_index("ix_release_evidence_records_org_created_at", _TABLE, ["organisation_id", "created_at"])
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role))
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.release_evidence_records ENABLE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute("ALTER TABLE public.release_evidence_records FORCE ROW LEVEL SECURITY")
    # migration-gate: additive-sql
    op.execute("CREATE POLICY rls_org_isolation ON public.release_evidence_records FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")")


def downgrade() -> None:
    op.drop_table(_TABLE)
