"""0409 - backfill legacy ``reported`` provenance to ``agent`` (FAR-794 item 9).

The legacy ``reported`` source marker is accepted on read paths and normalised
to ``agent`` at intake/merge boundaries, so the closed persisted vocabulary is
``caller`` / ``derived`` / ``agent``. This migration repairs the rows already
on disk:

* ``runs.work_item_refs`` - every array entry whose ``source`` is ``reported``
  is rewritten to ``agent`` (array order preserved);
* ``journeys.provenance`` / ``journeys.first_seen_source`` /
  ``journeys.latest_provenance`` - any ``reported`` value is rewritten to
  ``agent``.

Both rewrites run in bounded, keyset-paginated batches (id > :after_id, LIMIT
:batch) on the alembic migration connection (``op.get_bind()``), never a side
autocommit connection: a fresh install applies the whole chain in one
transaction (so a second connection cannot see the tables) and rehearsal mode
refuses side connections. The batches therefore share that single transaction
(row locks held for its duration, no mid-way resume), which fits a bounded
legacy dataset; if the table is large, run the rewrite as an explicit one-off
script instead. The rewrite is idempotent (a rewritten row no longer matches
the predicate) and the keyset cursor advances on the returned ids, so a second
run selects nothing.

The ``runs`` pre-filter pairs JSONB containment
(``work_item_refs @> '[{"source": "reported"}]'::jsonb``) with the partial index
predicate ``jsonb_array_length(work_item_refs) > 0``, so the existing partial
GIN index ``ix_runs_work_item_refs_gin`` is eligible; no new index is added.
``journeys`` is a one-time scan with no recurring reader, so no index is added
there either. ``runs.input_payload`` is not rewritten: read paths normalise the
embedded carrier through ``validate_ref_entry``.

Downgrade is a documented no-op: re-introducing the rejected vocabulary would
reverse the invariant this migration establishes. SQLite (test-only) never runs
migrations, so ``upgrade`` no-ops on a non-PostgreSQL dialect.

Revision ID: 0409_work_item_refs_reported_backfill
Revises: 0408_runs_reconcile_candidate_page_index
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0409_work_item_refs_reported_backfill"
down_revision: str | None = "0408_runs_reconcile_candidate_page_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_MIN_UUID = "00000000-0000-0000-0000-000000000000"
_LEGACY_SOURCE = "reported"
_AGENT_SOURCE = "agent"
_REPORTED_ENTRY_TEMPLATE = '[{"source": "reported"}]'

_RUNS_BATCH_SQL = """
WITH batch AS (
    SELECT id
    FROM public.runs
    WHERE id > CAST(:after_id AS uuid)
      AND work_item_refs IS NOT NULL
      AND jsonb_array_length(work_item_refs) > 0
      AND work_item_refs @> CAST(:reported_entry AS jsonb)
    ORDER BY id
    LIMIT CAST(:batch AS integer)
)
UPDATE public.runs AS r
SET work_item_refs = (
    SELECT COALESCE(
        jsonb_agg(
            CASE
                WHEN element->>'source' = :legacy_source
                    THEN jsonb_set(element, '{source}', '"agent"'::jsonb, true)
                ELSE element
            END
            ORDER BY ordinality
        ),
        '[]'::jsonb
    )
    FROM jsonb_array_elements(r.work_item_refs) WITH ORDINALITY AS t(element, ordinality)
)
FROM batch
WHERE r.id = batch.id
RETURNING r.id
"""

_JOURNEYS_BATCH_SQL = """
WITH batch AS (
    SELECT id
    FROM public.journeys
    WHERE id > CAST(:after_id AS uuid)
      AND (
            provenance = :legacy_source
         OR first_seen_source = :legacy_source
         OR latest_provenance = :legacy_source
      )
    ORDER BY id
    LIMIT CAST(:batch AS integer)
)
UPDATE public.journeys AS j
SET provenance = CASE WHEN j.provenance = :legacy_source THEN :agent_source ELSE j.provenance END,
    first_seen_source = CASE WHEN j.first_seen_source = :legacy_source THEN :agent_source ELSE j.first_seen_source END,
    latest_provenance = CASE WHEN j.latest_provenance = :legacy_source THEN :agent_source ELSE j.latest_provenance END
FROM batch
WHERE j.id = batch.id
RETURNING j.id
"""

_RUNS_BATCH_STATEMENT = sa.text(_RUNS_BATCH_SQL)
_JOURNEYS_BATCH_STATEMENT = sa.text(_JOURNEYS_BATCH_SQL)


def _rewrite_batches(bind: sa.Connection, statement: sa.TextClause, params: dict[str, object]) -> int:
    total = 0
    after_id = _MIN_UUID
    while True:
        rows = bind.execute(statement, {**params, "after_id": after_id}).all()  # migration-gate: data-only
        if not rows:
            break
        total += len(rows)
        after_id = str(max(row[0] for row in rows))
    return total


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    run_params: dict[str, object] = {
        "legacy_source": _LEGACY_SOURCE,
        "reported_entry": _REPORTED_ENTRY_TEMPLATE,
        "batch": _BATCH_SIZE,
    }
    journey_params: dict[str, object] = {
        "legacy_source": _LEGACY_SOURCE,
        "agent_source": _AGENT_SOURCE,
        "batch": _BATCH_SIZE,
    }
    runs_changed = _rewrite_batches(bind, _RUNS_BATCH_STATEMENT, run_params)
    journeys_changed = _rewrite_batches(bind, _JOURNEYS_BATCH_STATEMENT, journey_params)
    print(  # noqa: T201 - migrations signal progress via stdout; the structured logger does not render in fly logs
        f"0409_work_item_refs_reported_backfill: rewrote {runs_changed} run(s) and {journeys_changed} journey row(s)"
    )


def downgrade() -> None:
    return
