"""Run budget reservations: admission-time daily spend reservations.

Adds ``run_budget_reservations`` (one row per run and reserved scope) and
``daily_budget_reservations`` (the per-organisation/scope/day reserved total
used for atomic admission checks) on top of
``0408_runs_reconcile_candidate_page_index``.

Revision ID: 0409_run_budget_reservations
Revises: 0408_runs_reconcile_candidate_page_index
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0409_run_budget_reservations"
down_revision: str | None = "0408_runs_reconcile_candidate_page_index"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_UUID_DEFAULT_SQL = "gen_random_uuid()"
_RUN_RESERVATION_TABLE = "run_budget_reservations"
_DAILY_RESERVATION_TABLE = "daily_budget_reservations"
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


def _install_rls_and_grants(table: str) -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", table))
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", table))
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL.replace("__TABLE__", table))
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL.replace("__TABLE__", table))


def _create_run_budget_reservations() -> None:
    op.create_table(
        _RUN_RESERVATION_TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("scope_key", sa.String(length=80), nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("estimated_usd", sa.Numeric(precision=14, scale=6), nullable=False),
        sa.Column("state", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("settled_usd", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_run_budget_reservations"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="run_budget_reservations_organisation_id_fkey",
        ),
        sa.UniqueConstraint("run_id", "scope_key", name="uq_run_budget_reservations_run_scope"),
        sa.CheckConstraint("state IN ('active', 'settled', 'released')", name="ck_run_budget_reservations_state"),
        sa.CheckConstraint("estimated_usd >= 0", name="ck_run_budget_reservations_estimated_usd"),
        sa.CheckConstraint("settled_usd IS NULL OR settled_usd >= 0", name="ck_run_budget_reservations_settled_usd"),
    )
    op.create_index("ix_run_budget_reservations_organisation_id", _RUN_RESERVATION_TABLE, ["organisation_id"])
    op.create_index("ix_run_budget_reservations_run_id", _RUN_RESERVATION_TABLE, ["run_id"])
    op.create_index(
        "ix_run_budget_reservations_org_day_state",
        _RUN_RESERVATION_TABLE,
        ["organisation_id", "run_date", "state"],
    )


def _create_daily_budget_reservations() -> None:
    op.create_table(
        _DAILY_RESERVATION_TABLE,
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("scope_key", sa.String(length=80), nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("reserved_usd", sa.Numeric(precision=14, scale=6), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("organisation_id", "scope_key", "run_date", name="pk_daily_budget_reservations"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="daily_budget_reservations_organisation_id_fkey",
        ),
        sa.CheckConstraint("reserved_usd >= 0", name="ck_daily_budget_reservations_reserved_usd"),
    )


def upgrade() -> None:
    _create_run_budget_reservations()
    _create_daily_budget_reservations()
    _install_rls_and_grants(_RUN_RESERVATION_TABLE)
    _install_rls_and_grants(_DAILY_RESERVATION_TABLE)


def downgrade() -> None:
    op.drop_table(_DAILY_RESERVATION_TABLE)
    op.drop_table(_RUN_RESERVATION_TABLE)
