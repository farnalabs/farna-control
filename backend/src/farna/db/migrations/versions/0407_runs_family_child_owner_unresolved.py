"""ADR 070 Phase 1B PR1 - legacy-unowned marker on the three flipping child tables.

Adds nullable ``owner_unresolved`` (boolean, no server default) to the three
runs-family child tables Phase 1B flips - ``run_attempts``, ``run_node_outputs``
and ``run_evidence`` - the same LEGACY-UNOWNED distinction ``runs`` already
carries (migration 0365), and backfills it from the parent run for legacy rows
only.

Why
---
The Phase 1B team predicate must be answerable from each child row itself (ADR
070 rejects a policy subquery into ``runs``). Without the marker, the child of a
legacy-unowned run (``runs.owner_unresolved = TRUE``) is indistinguishable from
the child of a proven org-level run: both have ``owner_team_id IS NULL``. This
migration adds and fills the marker; it changes NO policy and no tenant-scope
registry entry, so it is inert on its own.

Backfill
--------
Bounded by parent runs, idempotent and index-served by ``run_id``. Each batch
drives from the parent ``runs`` rows that are legacy-unowned
(``owner_unresolved IS TRUE`` AND ``owner_team_id IS NULL`` - a row whose parent
has a team is never matched) and still have unmarked children, ordered by
``runs.id`` with a keyset cursor (``id > :after_id``) and ``LIMIT :batch``
(parent runs). The batch UPDATE marks exactly those children whose
``owner_unresolved`` is still NULL, so a repeat pass changes nothing and the
loop terminates; the child lookup is served by each table's ``run_id`` index
(``run_attempts`` unique ``(run_id, attempt_index)``, ``run_node_outputs`` and
``run_evidence`` primary keys).

The batches run on the Alembic migration connection (``op.get_bind()``), never a
side autocommit connection: a fresh install runs the whole chain in one
transaction, so a second connection cannot see the tables created earlier in
the chain, and migration rehearsal refuses a side connection (see
``backend/src/farna/db/migrations/README.md``, which documents this exception
branch and notes that this repository has no side-connection migration). The
whole upgrade is therefore one transaction: the ``ADD COLUMN`` ACCESS EXCLUSIVE
locks are held on the three child tables until the backfill commits, there is no
mid-way resume, and a rolled-back upgrade marks nothing - the next attempt
recomputes from the start with already-marked rows skipped (idempotent).

Cost
----
``ADD COLUMN`` is nullable with no server default, so it is metadata-only on
Postgres - no table rewrite even on ``run_node_outputs``.

Downgrade
---------
Drops the three columns, restoring the pre-0407 shape. The backfill derives only
from ``runs.owner_unresolved``, so a re-upgrade rebuilds it.

Revision ID: 0407_runs_family_child_owner_unresolved
Revises: 0406_break_glass_function_ownership
Create Date: 2026-12-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0407_runs_family_child_owner_unresolved"
down_revision: str | None = "0406_break_glass_function_ownership"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHILD_TABLES: tuple[str, ...] = ("run_attempts", "run_node_outputs", "run_evidence")

_BATCH_SIZE = 500

_MIN_UUID = "00000000-0000-0000-0000-000000000000"

_BACKFILL_SQL_TEMPLATE = """
WITH batch AS (
    SELECT r.id
    FROM public.runs AS r
    WHERE r.id > CAST(:after_id AS uuid)
      AND r.owner_unresolved IS TRUE
      AND r.owner_team_id IS NULL
      AND EXISTS (
          SELECT 1
          FROM public.{table} AS c
          WHERE c.run_id = r.id
            AND c.owner_unresolved IS NULL
      )
    ORDER BY r.id
    LIMIT CAST(:batch AS integer)
)
UPDATE public.{table} AS c
SET owner_unresolved = TRUE
FROM batch
WHERE c.run_id = batch.id
  AND c.owner_unresolved IS NULL
RETURNING c.run_id
"""


def _backfill_table(bind: sa.Connection, table: str) -> int:
    """Mark the legacy-parent children of one child table in bounded batches.

    Returns the number of child rows marked. The keyset cursor advances on the
    returned ``run_id`` values, so the loop is forward-only and ends on a batch
    that returns no rows. A repeat call skips rows already marked (the
    ``owner_unresolved IS NULL`` filters), so it is idempotent.
    """
    statement = sa.text(_BACKFILL_SQL_TEMPLATE.format(table=table))
    total = 0
    after_id = _MIN_UUID
    while True:
        rows = bind.execute(statement, {"after_id": after_id, "batch": _BATCH_SIZE}).all()  # migration-gate: data-only
        if not rows:
            break
        total += len(rows)
        after_id = str(max(row[0] for row in rows))
    return total


def upgrade() -> None:
    for table in CHILD_TABLES:
        op.add_column(table, sa.Column("owner_unresolved", sa.Boolean(), nullable=True))

    bind = op.get_bind()
    marked = {table: _backfill_table(bind, table) for table in CHILD_TABLES}
    total = sum(marked.values())
    print(  # noqa: T201 - migrations signal progress via stdout; the structured logger does not render in fly logs
        f"0407_runs_family_child_owner_unresolved: marked {total} legacy child row(s) across {len(marked)} child tables"
    )


def downgrade() -> None:
    for table in reversed(CHILD_TABLES):
        op.drop_column(table, "owner_unresolved")
