"""Deduplicate personal assistant context sources and add a partial unique index.

Personal rows (``organisation_id IS NULL`` and ``account_id`` set) were not
covered by ``uq_assistant_context_sources_key`` because PostgreSQL treats NULL
values as distinct, so concurrent first writes could insert duplicates. This
migration keeps the newest row per ``(account_id, source_key)`` personal pair,
deletes the older duplicates, and then adds the partial unique index
``uq_assistant_context_sources_personal_key`` on ``(account_id, source_key)
WHERE organisation_id IS NULL``.

Downgrade drops the partial index; the deleted duplicate rows are not restored.

Revision ID: 0412_assistant_context_source_personal_unique
Revises: 0411_account_sso_provider_key
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0412_assistant_context_source_personal_unique"
down_revision: str | None = "0411_account_sso_provider_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_assistant_context_sources_personal_key"
PERSONAL_PREDICATE_SQL = "organisation_id IS NULL"

_DEDUPE_SQL = """
DELETE FROM assistant_context_sources
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            ROW_NUMBER() OVER (
                PARTITION BY account_id, source_key
                ORDER BY created_at DESC, updated_at DESC, id DESC
            ) AS rn
        FROM assistant_context_sources
        WHERE organisation_id IS NULL
    ) AS ranked
    WHERE ranked.rn > 1
)
"""

_CREATE_INDEX_SQL = f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} ON assistant_context_sources (account_id, source_key) WHERE {PERSONAL_PREDICATE_SQL}"


def upgrade() -> None:
    # migration-gate: data-only
    op.execute(_DEDUPE_SQL)
    # migration-gate: additive-sql
    op.execute(_CREATE_INDEX_SQL)


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="assistant_context_sources")
