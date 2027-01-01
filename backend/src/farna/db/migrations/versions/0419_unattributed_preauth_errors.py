"""Unattributed pre-auth error capture.

Adds the nullable ``error_events.attribution`` column, relaxes
``error_events.organisation_id`` to nullable for failures that never carried an
organisation, and creates the bounded ``unattributed_error_aggregates`` table
that holds pre-auth and unhandled no-organisation failures.

Expand-only shape
-----------------
``error_events.attribution`` is added NULLABLE and both attribution CHECK
constraints are added ``NOT VALID`` and validated in separate statements, so the
table-wide validation scan does not run under an exclusive lock. The partial
index ``ix_error_events_unattributed_created_at`` is built non-concurrently
because the single-transaction upgrade cannot run ``CONCURRENTLY``; the plain
build holds a SHARE lock on ``public.error_events`` (blocking
INSERT/UPDATE/DELETE on the error path) for one full heap scan plus the B-tree
build. The attribution column is added in this same migration, so the partial
predicate matches no existing row and no index entries are written, and the
build follows the same accepted house pattern as migrations 0378, 0380, 0408,
0413 and 0416.

Downgrade
---------
Deletes every unattributed ``error_events`` row (the append-only delete trigger
is disabled for the delete and restored afterwards), then drops the index, the
constraints, the column and the aggregate table. **DATA LOSS**: every
unattributed error row written by this shape is discarded.

Revision ID: 0419_unattributed_preauth_errors
Revises: 0418_guardrail_evasion_measurements
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0419_unattributed_preauth_errors"
down_revision: str | None = "0418_guardrail_evasion_measurements"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "error_events"
_AGGREGATE_TABLE = "unattributed_error_aggregates"
_INDEX_NAME = "ix_error_events_unattributed_created_at"
_ATTRIBUTION_CHECK = "ck_error_events_attribution"
_ATTRIBUTION_CONSISTENT_CHECK = "ck_error_events_attribution_consistent"

_ADD_ATTRIBUTION_COLUMN_SQL = "ALTER TABLE public.error_events ADD COLUMN IF NOT EXISTS attribution character varying(20)"
_DROP_ORG_NOT_NULL_SQL = "ALTER TABLE public.error_events ALTER COLUMN organisation_id DROP NOT NULL"
_CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} ON public.error_events USING btree (created_at) WHERE attribution = 'unattributed' AND organisation_id IS NULL"

_ADD_ATTRIBUTION_CHECK_SQL = "ALTER TABLE public.error_events ADD CONSTRAINT ck_error_events_attribution CHECK (attribution IN ('organisation', 'unattributed')) NOT VALID"

_ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL = (
    "ALTER TABLE public.error_events ADD CONSTRAINT ck_error_events_attribution_consistent CHECK ((organisation_id IS NULL AND attribution IS NOT NULL AND attribution = 'unattributed') OR (organisation_id IS NOT NULL AND (attribution IS NULL OR attribution = 'organisation'))) NOT VALID"
)

_VALIDATE_ATTRIBUTION_CHECK_SQL = "ALTER TABLE public.error_events VALIDATE CONSTRAINT ck_error_events_attribution"
_VALIDATE_ATTRIBUTION_CONSISTENT_CHECK_SQL = "ALTER TABLE public.error_events VALIDATE CONSTRAINT ck_error_events_attribution_consistent"

_CONSTRAINT_EXISTS_SQL = sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = to_regclass(:table)")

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


def _constraint_exists(name: str) -> bool:
    # migration-gate: data-only
    return op.get_bind().execute(_CONSTRAINT_EXISTS_SQL, {"name": name, "table": f"public.{_TABLE}"}).scalar() is not None


def _add_constraint_if_absent(name: str, statement: str) -> None:
    if _constraint_exists(name):
        return
    # migration-gate: additive-sql
    op.execute(statement)


def upgrade() -> None:
    if not _is_postgres():
        return

    # migration-gate: additive-sql
    op.execute(_DROP_ORG_NOT_NULL_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_COLUMN_SQL)
    _add_constraint_if_absent(_ATTRIBUTION_CHECK, _ADD_ATTRIBUTION_CHECK_SQL)
    _add_constraint_if_absent(_ATTRIBUTION_CONSISTENT_CHECK, _ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL)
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
