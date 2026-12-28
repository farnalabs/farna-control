"""ADR 070 Phase 1B PR1 - owner_unresolved marker on the three flipping child tables.

The Phase 1B team predicate (PR3, FAR-3669) must distinguish a genuinely
org-level run from a LEGACY-UNOWNED row on the row itself. ``runs`` already
carries the tri-state marker (``owner_unresolved``: TRUE = legacy-unowned, NULL
= not legacy; migration 0365), and the three child tables that flip with it -
``run_attempts``, ``run_node_outputs`` and ``run_evidence`` - need the same
distinction because a policy subquery against ``runs`` is rejected (ADR 070
section 2). This migration is additive and inert: no policy, registry or reader
changes here.

What it adds
------------
1. ``owner_unresolved boolean NULL`` on ``run_attempts``, ``run_node_outputs``
   and ``run_evidence``. Nullable with no server default, so ``ADD COLUMN`` is
   metadata-only on Postgres (no table rewrite); ``FALSE`` is deliberately not
   written, matching ``runs.owner_unresolved``.
2. A backfill from the PARENT RUN for legacy rows only. A child whose parent has
   ``owner_unresolved = TRUE`` (a legacy-unowned run) is marked TRUE. Rows whose
   parent has a team are never touched, and a child of a proven org-level run
   keeps NULL.

Backfill shape
--------------
The backfill mirrors the ``runs`` writer's legacy marker from 0365 and stays
bounded and resumable:

* It selects parent runs with ``owner_team_id IS NULL`` AND
  ``owner_unresolved IS TRUE`` in batches keyed on ``runs.id`` (the primary key
  serves the forward keyset range and ordering), ``LIMIT 500``.
* Each batch updates the three children by ``run_id``, which is the leading
  column of every child's primary key / unique index, so the child lookup is
  index-served.
* The child predicate is ``owner_unresolved IS NULL``, so the rewrite stops
  matching its own output: a second run changes nothing and the loop is
  idempotent.
* It runs on the migration connection (``op.get_bind()``), not a side
  autocommit connection: a fresh install runs the whole chain in one
  transaction, so a second connection could not see the tables created earlier
  in the same upgrade (see ``backend/src/farna/db/migrations/README.md``).

Downgrade
---------
Drops the three ``owner_unresolved`` columns, restoring the pre-0407 shape.
**DATA LOSS** for any ownership marker written by this migration or by a post-
0407 child writer; the marker is derivable again only by re-running 0407 on a
database whose ``runs.owner_unresolved`` state is still intact.

Revision ID: 0407_runs_family_child_owner_unresolved
Revises: 0406_break_glass_function_ownership
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0407_runs_family_child_owner_unresolved"
down_revision: str | None = "0406_break_glass_function_ownership"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

#: The three runs-family child tables that carry the legacy marker.
CHILD_TABLES: tuple[str, ...] = (
    "run_attempts",
    "run_evidence",
    "run_node_outputs",
)

#: Rows per bounded backfill batch. Small enough that row locks and WAL release
#: quickly, large enough to keep the loop's round-trips low.
_BATCH_SIZE = 500

#: The lowest possible UUID, used as the initial keyset cursor so the first batch
#: starts at the beginning of ``runs``.
_MIN_UUID = "00000000-0000-0000-0000-000000000000"

#: One bounded, keyset-paginated legacy-parent batch. Only runs whose parent has
#: NO team and carries the legacy marker are selected - a run whose parent has a
#: team is never touched. Ordered by the primary key so the cursor is forward-only.
_LEGACY_RUN_BATCH_SQL = sa.text(
    """
    SELECT id
    FROM public.runs
    WHERE id > CAST(:after_id AS uuid)
      AND owner_team_id IS NULL
      AND owner_unresolved IS TRUE
    ORDER BY id
    LIMIT CAST(:batch AS integer)
    """
)

#: Per-child marker update for one batch of legacy parent run ids. ``run_id`` is
#: the leading column of every child's primary key / unique constraint, so the
#: lookup is index-served; ``owner_unresolved IS NULL`` makes a re-run a no-op.
#: The three statements are spelled out (no table-name interpolation) so the
#: migration SQL stays a plain literal the classifier can read.
_MARK_RUN_ATTEMPTS_SQL = sa.text(
    """
    UPDATE public.run_attempts
    SET owner_unresolved = TRUE
    WHERE run_id = ANY(string_to_array(:run_ids, ',')::uuid[])
      AND owner_unresolved IS NULL
    """
)

_MARK_RUN_EVIDENCE_SQL = sa.text(
    """
    UPDATE public.run_evidence
    SET owner_unresolved = TRUE
    WHERE run_id = ANY(string_to_array(:run_ids, ',')::uuid[])
      AND owner_unresolved IS NULL
    """
)

_MARK_RUN_NODE_OUTPUTS_SQL = sa.text(
    """
    UPDATE public.run_node_outputs
    SET owner_unresolved = TRUE
    WHERE run_id = ANY(string_to_array(:run_ids, ',')::uuid[])
      AND owner_unresolved IS NULL
    """
)

_MARK_CHILD_STATEMENTS: tuple[tuple[str, sa.TextClause], ...] = (
    ("run_attempts", _MARK_RUN_ATTEMPTS_SQL),
    ("run_evidence", _MARK_RUN_EVIDENCE_SQL),
    ("run_node_outputs", _MARK_RUN_NODE_OUTPUTS_SQL),
)


def _backfill_legacy_children(bind: sa.Connection) -> dict[str, int]:
    """Mark children of legacy-unowned runs in bounded keyset batches.

    Returns the per-table count of rows stamped TRUE. Runs on the migration
    connection (see the module docstring).
    """
    counts: dict[str, int] = dict.fromkeys(CHILD_TABLES, 0)
    after_id = _MIN_UUID
    while True:
        # migration-gate: data-only
        rows = bind.execute(_LEGACY_RUN_BATCH_SQL, {"after_id": after_id, "batch": _BATCH_SIZE}).all()
        if not rows:
            break
        run_ids = [str(row[0]) for row in rows]
        after_id = run_ids[-1]
        joined = ",".join(run_ids)
        for table, statement in _MARK_CHILD_STATEMENTS:
            # migration-gate: data-only
            result = bind.execute(statement, {"run_ids": joined})
            counts[table] += result.rowcount or 0
    return counts


def upgrade() -> None:
    for table in CHILD_TABLES:
        op.add_column(table, sa.Column("owner_unresolved", sa.Boolean(), nullable=True))

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # Migrations never run on the SQLite test backend (ADR 068); the
        # Postgres-only array/keyset backfill is a no-op there.
        return
    counts = _backfill_legacy_children(bind)
    print(  # noqa: T201 - migrations signal progress via stdout; the structured logger does not render in fly logs
        f"0407_runs_family_child_owner_unresolved: marked legacy owner_unresolved on {sum(counts.values())} child row(s) {counts}"
    )


def downgrade() -> None:
    for table in reversed(CHILD_TABLES):
        op.drop_column(table, "owner_unresolved")
