"""0410 - dedupe personal assistant context sources and add a partial unique index.

``assistant_context_sources`` has ``UniqueConstraint(organisation_id, account_id,
source_key)``. PostgreSQL treats NULLs as distinct, so personal rows
(``organisation_id IS NULL``, ``account_id`` set) were not constrained at all: two
concurrent first writes could insert the same ``(account_id, source_key)`` twice,
and subsequent writes then failed against the duplicate.

This migration first deletes existing duplicate personal rows, keeping the newest
row per ``(account_id, source_key)`` (ordered by ``created_at DESC``, with ``id
DESC`` as a deterministic tie-break), then adds the partial unique index
``uq_assistant_context_sources_personal_key`` on ``(account_id, source_key)``
where ``organisation_id IS NULL``. The existing table constraint is kept: it
still enforces uniqueness for organisation-scoped rows.

The dedupe is one bounded DELETE statement (the duplicate set on a personal
config table is small); the index is built non-concurrently because the
single-transaction Alembic migration environment cannot run ``CONCURRENTLY``,
matching migrations 0378/0380/0381/0408. The matching index is declared on the
SQLAlchemy model.

Revision ID: 0410_assistant_context_sources_personal_unique_index
Revises: 0409_work_item_refs_reported_backfill
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0410_assistant_context_sources_personal_unique_index"
down_revision: str | None = "0409_work_item_refs_reported_backfill"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_assistant_context_sources_personal_key"

DELETE_DUPLICATE_PERSONAL_ROWS_SQL = """
DELETE FROM public.assistant_context_sources
WHERE id IN (
    SELECT id
    FROM (
        SELECT
            id,
            row_number() OVER (
                PARTITION BY account_id, source_key
                ORDER BY created_at DESC, id DESC
            ) AS duplicate_rank
        FROM public.assistant_context_sources
        WHERE organisation_id IS NULL
    ) AS ranked
    WHERE duplicate_rank > 1
)
"""

CREATE_UNIQUE_INDEX_SQL = f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} ON public.assistant_context_sources (account_id, source_key) WHERE organisation_id IS NULL"


def upgrade() -> None:
    op.execute(DELETE_DUPLICATE_PERSONAL_ROWS_SQL)  # migration-gate: data-only
    op.execute(CREATE_UNIQUE_INDEX_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="assistant_context_sources")
