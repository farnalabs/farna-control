"""Prevent duplicate assistant context-source rows (FAR-2947).

``assistant_context_sources`` carries ``UNIQUE (organisation_id, account_id,
source_key)``, but ``ck_assistant_context_sources_owner`` forces every valid row
into exactly one owner shape: ``(organisation_id NOT NULL, account_id NULL)`` or
``(organisation_id NULL, account_id NOT NULL)``. PostgreSQL treats NULL values as
distinct, so the constraint enforces uniqueness for neither shape: personal rows
(``organisation_id IS NULL``) and org-default rows (``account_id IS NULL``) are
both uncovered. Two concurrent first writes can therefore insert duplicates for
either owner shape, and later writes fail. This migration:

1. resolves existing duplicate personal rows by keeping the newest row per
   ``(account_id, source_key)`` and existing duplicate org-default rows by
   keeping the newest row per ``(organisation_id, source_key)`` (ordered by
   ``created_at``, then ``updated_at`` and ``id`` as deterministic
   tie-breakers), deleting the older duplicates;
2. adds the partial unique index ``uq_assistant_context_sources_personal_key``
   on ``(account_id, source_key) WHERE organisation_id IS NULL`` for personal
   rows;
3. adds the partial unique index ``uq_assistant_context_sources_org_key`` on
   ``(organisation_id, source_key) WHERE account_id IS NULL`` for org-default
   rows.

The existing full unique constraint is retained. The indexes are built
non-concurrently because the single-transaction Alembic migration environment
cannot run ``CREATE INDEX CONCURRENTLY``.

Downgrade drops the partial indexes only; deleted duplicate rows are not
restored.

Revision ID: 0412_assistant_context_sources_personal_unique
Revises: 0411_account_sso_provider_key
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0412_assistant_context_sources_personal_unique"
down_revision: str | None = "0411_account_sso_provider_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE_NAME = "assistant_context_sources"
PERSONAL_INDEX_NAME = "uq_assistant_context_sources_personal_key"
ORG_INDEX_NAME = "uq_assistant_context_sources_org_key"
_POSTGRES_TABLE = f"public.{TABLE_NAME}"
_PERSONAL_PREDICATE = "organisation_id IS NULL"
_ORG_PREDICATE = "account_id IS NULL"

_DEDUPE_SQL = """
DELETE FROM {table}
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            row_number() OVER (
                PARTITION BY {partition_columns}
                ORDER BY created_at DESC, updated_at DESC, id DESC
            ) AS row_num
        FROM {table}
        WHERE {predicate}
    ) AS ranked
    WHERE ranked.row_num > 1
)
"""

_CREATE_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {table} ({index_columns}) WHERE {predicate}"


def _target_table() -> str:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        return _POSTGRES_TABLE
    return TABLE_NAME


def upgrade() -> None:
    table = _target_table()
    personal_dedupe = _DEDUPE_SQL.format(table=table, partition_columns="account_id, source_key", predicate=_PERSONAL_PREDICATE)
    org_dedupe = _DEDUPE_SQL.format(table=table, partition_columns="organisation_id, source_key", predicate=_ORG_PREDICATE)
    personal_index = _CREATE_INDEX_SQL.format(index_name=PERSONAL_INDEX_NAME, table=table, index_columns="account_id, source_key", predicate=_PERSONAL_PREDICATE)
    org_index = _CREATE_INDEX_SQL.format(index_name=ORG_INDEX_NAME, table=table, index_columns="organisation_id, source_key", predicate=_ORG_PREDICATE)
    op.execute(personal_dedupe)  # migration-gate: data-only
    op.execute(org_dedupe)  # migration-gate: data-only
    op.execute(personal_index)  # migration-gate: additive-sql
    op.execute(org_index)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index(ORG_INDEX_NAME, table_name=TABLE_NAME)
    op.drop_index(PERSONAL_INDEX_NAME, table_name=TABLE_NAME)
