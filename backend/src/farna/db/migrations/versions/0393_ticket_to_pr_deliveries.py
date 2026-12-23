"""TRK-03 - ticket-to-PR idempotency and provenance evidence.

Adds ``ticket_to_pr_deliveries``: one row per
``(organisation_id, ticket_ref, repository)`` recording the single branch and
pull request the governed ticket-to-PR loop created, the per-field provenance
evidence for the ticket linkage and pull request, the policy decisions that
authorised the writes, the durable per-step write intents and the delivery
lease. The per-trigger dedupe outcome is derived and recorded in the run
evidence store, not on this row. The unique constraint on
``(organisation_id, ticket_ref, repository)`` is the idempotency backstop for a
repeated trigger for the same ticket; the per-step intent flags let a resume
reconcile a write whose completion marker was not recorded before retrying.

Tenancy
-------
``ticket_to_pr_deliveries`` carries ``organisation_id`` and an org-isolation RLS
policy (the plain two-argument NULLIF equality shape). Delivery and linkage
evidence are org-wide governance evidence read by operators, auditors and export
paths, so the table is declared ``org_global`` in ``farna.db.tenant_scope``.

Cost / safety
-------------
One new table and its indexes. No existing table is touched, no row rewrite and
no backfill.

Downgrade
---------
Drops ``ticket_to_pr_deliveries``. **DATA LOSS** for every delivery record
written after this migration.

Revision ID: 0393_ticket_to_pr_deliveries
Revises: 0392_node_environment_profile_pins
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0393_ticket_to_pr_deliveries"
down_revision: str | None = "0392_node_environment_profile_pins"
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

_RLS_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.ticket_to_pr_deliveries USING ((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid))"

_STATUS_VALUES: tuple[str, ...] = ("pending", "completed")
_STATUS_CHECK = "status IN (" + ", ".join(f"'{value}'" for value in _STATUS_VALUES) + ")"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "ticket_to_pr_deliveries",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("ticket_ref", sa.String(length=255), nullable=False),
        sa.Column("repository", sa.String(length=255), nullable=False),
        sa.Column("base_branch", sa.String(length=64), server_default=sa.text("'main'"), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("branch_name", sa.String(length=255), nullable=False),
        sa.Column("branch_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("branch_created", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("branch_ref", sa.String(length=255), nullable=True),
        sa.Column("pull_request_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("pull_request_url", sa.String(length=2048), nullable=True),
        sa.Column("pull_request_number", sa.Integer(), nullable=True),
        sa.Column("ticket_link_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("ticket_linked", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_run_id", sa.Uuid(), nullable=True),
        sa.Column("ticket_linkage_evidence", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("pull_request_evidence", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("policy_decision_ids", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_ticket_to_pr_deliveries"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="fk_ticket_to_pr_deliveries_organisation_id",
        ),
        sa.ForeignKeyConstraint(
            ["first_run_id"],
            ["runs.id"],
            ondelete="SET NULL",
            name="fk_ticket_to_pr_deliveries_first_run_id",
        ),
        sa.UniqueConstraint(
            "organisation_id",
            "ticket_ref",
            "repository",
            name="uq_ticket_to_pr_deliveries_org_ticket_repo",
        ),
        sa.CheckConstraint(_STATUS_CHECK, name="ck_ticket_to_pr_deliveries_status"),
    )
    op.create_index("ix_ticket_to_pr_deliveries_org_created", "ticket_to_pr_deliveries", ["organisation_id", "created_at"])
    _grant("ticket_to_pr_deliveries")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE public.ticket_to_pr_deliveries ENABLE ROW LEVEL SECURITY")  # migration-gate: additive-sql
        op.execute("ALTER TABLE public.ticket_to_pr_deliveries FORCE ROW LEVEL SECURITY")  # migration-gate: additive-sql
        # migration-gate: additive-sql
        op.execute(_RLS_POLICY_SQL)


def downgrade() -> None:
    op.drop_index("ix_ticket_to_pr_deliveries_org_created", table_name="ticket_to_pr_deliveries")
    op.drop_table("ticket_to_pr_deliveries")


__all__ = ["downgrade", "revision", "upgrade"]
