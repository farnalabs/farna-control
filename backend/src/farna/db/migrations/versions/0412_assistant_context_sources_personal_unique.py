"""Prevent duplicate personal assistant context-source rows (FAR-2947).

``assistant_context_sources`` carries ``UNIQUE (organisation_id, account_id,
source_key)``. PostgreSQL treats NULL values as distinct, so the constraint does
not cover personal rows (``organisation_id IS NULL`` and ``account_id`` set).
Two concurrent first writes can therefore insert duplicate personal rows, and
later writes fail. This migration:

1. resolves existing duplicate personal rows by keeping the newest row per
   ``(account_id, source_key)`` (ordered by ``created_at``, then ``updated_at``
   and ``id`` as deterministic tie-breakers) and deleting the older duplicates;
2. adds the partial unique index ``uq_assistant_context_sources_personal_key``
   on ``(account_id, source_key) WHERE organisation_id IS NULL``.

Organisation-scoped rows and the existing full unique constraint are left
untouched. The index is built non-concurrently because the single-transaction
Alembic migration environment cannot run ``CREATE INDEX CONCURRENTLY``.

Downgrade drops the partial index only; deleted duplicate rows are not restored.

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
INDEX_NAME = "uq_assistant_context_sources_personal_key"
_POSTGRES_TABLE = f"public.{TABLE_NAME}"
_PERSONAL_PREDICATE = "organisation_id IS NULL"

_DEDUPE_SQL = """
DELETE FROM {table}
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            row_number() OVER (
                PARTITION BY account_id, source_key
                ORDER BY created_at DESC, updated_at DESC, id DESC
            ) AS row_num
        FROM {table}
        WHERE {predicate}
    ) AS ranked
    WHERE ranked.row_num > 1
)
"""

_CREATE_INDEX_SQL = f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} ON {{table}} (account_id, source_key) WHERE {_PERSONAL_PREDICATE}"


def _target_table() -> str:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        return _POSTGRES_TABLE
    return TABLE_NAME


def upgrade() -> None:
    table = _target_table()
    op.execute(_DEDUPE_SQL.format(table=table, predicate=_PERSONAL_PREDICATE))  # migration-gate: data-only
    op.execute(_CREATE_INDEX_SQL.format(table=table))  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
