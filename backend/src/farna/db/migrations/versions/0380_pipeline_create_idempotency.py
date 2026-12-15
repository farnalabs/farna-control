"""FAR-3291 - idempotency key for pipeline creation.

``POST /api/v1/pipelines`` had no idempotency protection: if the create
committed but the response was lost, the client's retry created a second
pipeline. This adds a nullable ``idempotency_key`` column on ``pipelines``
(String(128), no server default) plus a partial unique index
``uq_pipelines_idempotency`` on ``(organisation_id, idempotency_key) WHERE
idempotency_key IS NOT NULL AND deleted_at IS NULL`` - live keyed rows only,
the same convention as ``uq_pipelines_org_name``.

Semantics
---------
The route stores the client-supplied ``Idempotency-Key`` header on the created
row. A replay of the same key within the TTL (24h,
``PIPELINE_CREATE_IDEMPOTENCY_TTL`` in ``db.crud.pipeline``) returns the
original pipeline instead of creating a second one; an entry older than the TTL
is not replayed, and the route clears its key before creating a new row. NULL
keys are excluded from the unique index, so callers that send no header keep
their historical create-every-time behaviour. Soft-deleting a pipeline clears
its key and removes it from the partial index, so a deleted pipeline can never
wedge the key.

The partial unique index is the concurrency backstop: two simultaneous creates
with the same key race on it, and the loser re-reads the winner inside its
savepoint rather than surfacing a duplicate.

Cost / safety
-------------
Nullable with no server default, so ``ADD COLUMN`` is metadata-only on Postgres
(no table rewrite). The index is partial and built transactionally by the
migration's single transaction - no ``CONCURRENTLY`` (the migration environment
runs the whole chain in one transaction and rehearsal mode refuses an
autocommit escape hatch). ``pipelines`` is small and the predicate omits every
row without a key.

Downgrade
---------
Drops the index and the column, restoring the pre-0380 shape. Any idempotency
keys stored since are lost (they only guard a 24h replay window).

Revision ID: 0380_pipeline_create_idempotency
Revises: 0379_schema_release_identity
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0380_pipeline_create_idempotency"
down_revision: str | None = "0379_schema_release_identity"
branch_labels = None
depends_on = None


_IDEMPOTENCY_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_pipelines_idempotency
ON pipelines (organisation_id, idempotency_key)
WHERE idempotency_key IS NOT NULL AND deleted_at IS NULL
"""


def upgrade() -> None:
    # Nullable, no server default -> metadata-only ADD COLUMN (no table rewrite).
    op.add_column(
        "pipelines",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    # Partial unique index: the migration gate rejects a non-concurrent
    # op.create_index on an existing table, and the single-transaction migration
    # environment cannot use CONCURRENTLY. Raw additive SQL, same shape as 0378.
    op.execute(_IDEMPOTENCY_INDEX)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index("uq_pipelines_idempotency", table_name="pipelines")
    op.drop_column("pipelines", "idempotency_key")
