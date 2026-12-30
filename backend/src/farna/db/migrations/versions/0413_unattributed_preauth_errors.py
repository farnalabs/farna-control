"""Unattributed (pre-auth) error events: nullable organisation + attribution marker.

Pre-auth failures (login, refresh, SSO/SAML, invite accept, first-run setup,
demo) have no organisation context. ``error_events.organisation_id`` is NOT
NULL, so :class:`farna.core.logging_config.ErrorTrackingLogHandler` dropped
every one of them. This migration makes the absence of an organisation an
EXPLICIT, queryable fact rather than a dropped record or a borrowed sentinel:

* ``error_events.organisation_id`` becomes nullable (catalog-only
  ``DROP NOT NULL`` — metadata-only, no table rewrite, idempotent);
* a nullable ``error_events.attribution`` column records ``'organisation'`` or
  ``'unattributed'`` (metadata-only ``ADD COLUMN IF NOT EXISTS``, no rewrite);
* a NOT VALID consistency CHECK ties the marker to the organisation column so a
  row can never be both org-attributed and organisation-less;
* a partial index on the exact unattributed read predicate
  (``attribution = 'unattributed' AND organisation_id IS NULL``) supports the
  system-admin unattributed read;
* ``unattributed_error_aggregates`` holds the bounded dedupe counters (one row
  per normalised ``dedupe_key``) with ``occurrence_count`` and ``first_seen`` /
  ``last_seen`` so internet noise cannot fill the table. It is
  instance-global (no ``organisation_id``, no tenant RLS policy) and is only
  written/read with the system (BYPASSRLS) role; RLS is ENABLED with no policy
  so the tenant app role is denied every row (fail closed). One aggregate row
  is kept per normalised dedupe key and a hard cap bounds the table; the error
  event is created once per distinct key.

Metadata safety
----------------
Column and constraint changes on the already-populated ``error_events`` table
are additive/metadata-only and idempotent: no ``ALTER COLUMN TYPE``, no table
rewrite, no backfill. ``ADD COLUMN IF NOT EXISTS`` and ``DROP NOT NULL`` are
catalog updates; the CHECK constraints are added ``NOT VALID`` (enforced for new
rows without scanning existing ones). The partial index is created non-concurrently
and therefore takes a SHARE lock on the table for its build. Downgrade disables
the append-only delete trigger only for its own data-loss delete and restores it
in a finally block.

Revision ID: 0413_unattributed_preauth_errors
Revises: 0412_scim_oauth_clients
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0413_unattributed_preauth_errors"
down_revision: str | None = "0412_scim_oauth_clients"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "error_events"
_AGGREGATE_TABLE = "unattributed_error_aggregates"
_INDEX_NAME = "ix_error_events_unattributed_created_at"

#: The one predicate shared by the ORM model index and the read path.
UNATTRIBUTED_EVENT_PREDICATE = "attribution = 'unattributed' AND organisation_id IS NULL"

_ADD_ATTRIBUTION_COLUMN_SQL = "ALTER TABLE public.error_events ADD COLUMN IF NOT EXISTS attribution character varying(20)"
_DROP_ORG_NOT_NULL_SQL = "ALTER TABLE public.error_events ALTER COLUMN organisation_id DROP NOT NULL"
_CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} ON public.error_events USING btree (created_at) WHERE {UNATTRIBUTED_EVENT_PREDICATE}"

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
                attribution IS NULL OR
                ((attribution = 'unattributed' AND organisation_id IS NULL) OR
                 (attribution = 'organisation' AND organisation_id IS NOT NULL))
            ) NOT VALID;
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
    """RLS / Postgres catalog DDL is PostgreSQL-only; SQLite tests use metadata."""
    return op.get_bind().dialect.name == "postgresql"


def _table_exists(name: str) -> bool:
    # migration-gate: data-only
    return op.get_bind().execute(sa.text("SELECT to_regclass(:name)::text"), {"name": f"public.{name}"}).scalar() is not None


def upgrade() -> None:
    if not _is_postgres():
        return

    # error_events: additive, metadata-only, idempotent.
    # migration-gate: additive-sql
    op.execute(_DROP_ORG_NOT_NULL_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_COLUMN_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_ADD_ATTRIBUTION_CONSISTENT_CHECK_SQL)
    # migration-gate: additive-sql
    op.execute(_CREATE_INDEX_SQL)

    if not _table_exists(_AGGREGATE_TABLE):
        op.create_table(
            _AGGREGATE_TABLE,
            sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
            sa.Column("dedupe_key", sa.String(length=64), nullable=False),
            sa.Column("route", sa.String(length=512), nullable=False),
            sa.Column("status_code", sa.Integer(), nullable=False),
            sa.Column("error_class", sa.String(length=255), nullable=False),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("occurrence_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
            sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
            sa.Column("event_id", sa.Uuid(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
            sa.PrimaryKeyConstraint("id", name="unattributed_error_aggregates_pkey"),
            sa.UniqueConstraint("dedupe_key", name="uq_unattributed_error_aggregates_dedupe_key"),
            sa.ForeignKeyConstraint(["event_id"], ["error_events.id"], ondelete="SET NULL", name="unattributed_error_aggregates_event_id_fkey"),
        )
        op.create_index("ix_unattributed_error_aggregates_event_id", _AGGREGATE_TABLE, ["event_id"])
        op.create_index("ix_unattributed_error_aggregates_last_seen", _AGGREGATE_TABLE, ["last_seen"])

    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", _AGGREGATE_TABLE))
    # Only the system (BYPASSRLS) role needs access; RLS enabled with no policy
    # denies the tenant app role every row (fail closed).
    for role in ("farna_control_system",):
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", _AGGREGATE_TABLE))
    # migration-gate: additive-sql
    op.execute(_ENABLE_AGGREGATE_RLS_SQL)


def downgrade() -> None:
    """Reverse the additive schema.

    DATA LOSS: unattributed (``organisation_id IS NULL``) rows cannot satisfy the
    restored organisation trigger and must be deleted before ``SET NOT NULL``.
    The downgrade removes them explicitly rather than failing on the constraint.
    """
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
