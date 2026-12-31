from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0417_unattributed_preauth_errors"
down_revision: str | None = "0416_run_budget_reservations_terminal_prune_index"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "error_events"
_AGGREGATE_TABLE = "unattributed_error_aggregates"
_INDEX_NAME = "ix_error_events_unattributed_created_at"

_ADD_ATTRIBUTION_COLUMN_SQL = "ALTER TABLE public.error_events ADD COLUMN IF NOT EXISTS attribution character varying(20)"
_DROP_ORG_NOT_NULL_SQL = "ALTER TABLE public.error_events ALTER COLUMN organisation_id DROP NOT NULL"
_CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} ON public.error_events USING btree (created_at) WHERE attribution = 'unattributed' AND organisation_id IS NULL"

_ADD_ATTRIBUTION_CHECK_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'ck_error_events_attribution'
           AND conrelid = 'public.error_events'::regclass
    ) THEN
        ALTER TABLE public.error_events
            ADD CONSTRAINT ck_error_events_attribution
            CHECK (attribution IN ('organisation', 'unattributed')) NOT VALID;
    END IF;
END $$;
"""

_ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'ck_error_events_attribution_consistent'
           AND conrelid = 'public.error_events'::regclass
    ) THEN
        ALTER TABLE public.error_events
            ADD CONSTRAINT ck_error_events_attribution_consistent
            CHECK (
                (organisation_id IS NULL AND attribution IS NOT NULL AND attribution = 'unattributed') OR
                (organisation_id IS NOT NULL AND (attribution IS NULL OR attribution = 'organisation'))
            ) NOT VALID;
    END IF;
END $$;
"""

_VALIDATE_ATTRIBUTION_CHECK_SQL = "ALTER TABLE public.error_events VALIDATE CONSTRAINT ck_error_events_attribution"
_VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL = "ALTER TABLE public.error_events VALIDATE CONSTRAINT ck_error_events_attribution_consistent"

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.__TABLE__ OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,UPDATE,DELETE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_ENABLE_AGGREGATE_RLS_SQL = "ALTER TABLE public." + _AGGREGATE_TABLE + " ENABLE ROW LEVEL SECURITY"

_DROP_ATTRIBUTION_CHECK_SQL = "ALTER TABLE public.error_events DROP CONSTRAINT IF EXISTS ck_error_events_attribution"
_DROP_ATTRIBUTION_CONSISTENT_CHECK_SQL = "ALTER TABLE public.error_events DROP CONSTRAINT IF EXISTS ck_error_events_attribution_consistent"
_DROP_ATTRIBUTION_COLUMN_SQL = "ALTER TABLE public.error_events DROP COLUMN IF EXISTS attribution"
_DROP_INDEX_SQL = f"DROP INDEX IF EXISTS public.{_INDEX_NAME}"
_RESTORE_ORG_NOT_NULL_SQL = "ALTER TABLE public.error_events ALTER COLUMN organisation_id SET NOT NULL"
_DISABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL = "ALTER TABLE public.error_events DISABLE TRIGGER error_events_no_delete"
_ENABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL = "ALTER TABLE public.error_events ENABLE TRIGGER error_events_no_delete"


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _table_exists(name: str) -> bool:
    # migration-gate: data-only
    return op.get_bind().execute(sa.text("SELECT to_regclass(:name)::text"), {"name": f"public.{name}"}).scalar() is not None


def upgrade() -> None:
    if not _is_postgres():
        return

    # migration-gate: additive-sql
    op.execute(_DROP_ORG_NOT_NULL_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_COLUMN_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_VALIDATE_ATTRIBUTION_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_CREATE_INDEX_SQL)

    if not _table_exists(_AGGREGATE_TABLE):
        op.create_table(
            _AGGREGATE_TABLE,
            sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
            sa.Column("dedupe_key", sa.String(length=64), nullable=False),
            sa.Column("route", sa.String(length=512), nullable=False),
            sa.Column("method", sa.String(length=16), nullable=True),
            sa.Column("status_code", sa.Integer(), nullable=False),
            sa.Column("error_class", sa.String(length=255), nullable=False),
            sa.Column("level", sa.String(length=16), server_default=sa.text("'error'"), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=True),
            sa.Column("environment", sa.String(length=64), nullable=True),
            sa.Column("version", sa.String(length=64), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("stacktrace", sa.Text(), nullable=True),
            sa.Column("context_json", postgresql.JSONB(), nullable=True),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("occurrence_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
            sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id", name="unattributed_error_aggregates_pkey"),
            sa.UniqueConstraint("dedupe_key", name="uq_unattributed_error_aggregates_dedupe_key"),
        )
        op.create_index("ix_unattributed_error_aggregates_last_seen", _AGGREGATE_TABLE, ["last_seen"])

    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", _AGGREGATE_TABLE))
    for role in ("farna_control_system",):
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", _AGGREGATE_TABLE))
    # migration-gate: additive-sql
    op.execute(_ENABLE_AGGREGATE_RLS_SQL)


def downgrade() -> None:
    if not _is_postgres():
        return

    if _table_exists(_AGGREGATE_TABLE):
        op.drop_table(_AGGREGATE_TABLE)
    # migration-gate: data-only
    op.execute(_DISABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL)
    try:
        # migration-gate: data-only
        op.execute("DELETE FROM public.error_events WHERE organisation_id IS NULL")
    finally:
        # migration-gate: additive-sql
        op.execute(_ENABLE_ERROR_EVENTS_DELETE_TRIGGER_SQL)
    # migration-gate: additive-sql
    op.execute(_DROP_INDEX_SQL)
    # migration-gate: additive-sql
    op.execute(_DROP_ATTRIBUTION_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_DROP_ATTRIBUTION_CONSISTENT_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_DROP_ATTRIBUTION_COLUMN_SQL)
    # migration-gate: additive-sql
    op.execute(_RESTORE_ORG_NOT_NULL_SQL)
