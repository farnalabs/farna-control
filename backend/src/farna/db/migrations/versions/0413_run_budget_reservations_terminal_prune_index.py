"""Partial index for the terminal run-budget reservation retention sweep.

The dispatcher reconcile sweep prunes terminal (``settled``/``released``)
``run_budget_reservations`` rows older than a 90-day retention window
(``RUN_BUDGET_RESERVATION_RETENTION_DAYS``, aligned with the run-retention and
trigger-event cleanup windows). This adds the expression partial index
``ix_run_budget_reservations_terminal_prune`` on
``public.run_budget_reservations (COALESCE(settled_at, created_at))`` with the
terminal-state predicate matching the sweep, so each tick scans only terminal
rows past the window instead of the whole table.

``run_id`` deliberately stays a plain UUID keyed to ``runs.id`` with no foreign
key: an admission reservation is flushed before its run row is inserted, and
the reconciliation sweep treats a reservation whose run is missing as a
releasable orphan rather than an integrity violation. Deleting a run therefore
releases any active reservation and removes its reservation rows explicitly in
the run-purge paths, and the age-based prune bounds the terminal rows left
behind by other deletion paths; an ``ON DELETE CASCADE`` foreign key would
delete an active row without decrementing the daily reserved counter.

The index is built non-concurrently (a plain ``CREATE INDEX``) because the
single-transaction Alembic migration environment cannot run ``CONCURRENTLY``
(it cannot execute inside a transaction block, and the upgrade runs as one
transaction); a concurrent/online build was considered and is not possible in
this environment. The plain build holds a SHARE lock on
``public.run_budget_reservations`` (blocking INSERT/UPDATE/DELETE on the
admission hot path) for the duration of one full heap scan of the table plus
the B-tree build of the rows matching the partial predicate. Migration 0412
already shipped the table, so it is not empty on upgrade; the partial predicate
indexes only terminal (``settled``/``released``) rows, which the 90-day prune
bounds, so only that subset is written into the index (the build scan still
reads the whole heap). No production table-size or build-time measurement was
taken for this change. The one-time lock window coincides with the
release-command upgrade and follows the same accepted house pattern as
migrations 0378, 0380, 0381, 0408 and 0412; it should be revisited with an
online build path if ``run_budget_reservations`` grows enough for the lock
window to matter.

Revision ID: 0413_run_budget_reservations_terminal_prune_index
Revises: 0412_scim_oauth_clients
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0413_run_budget_reservations_terminal_prune_index"
down_revision: str | None = "0412_scim_oauth_clients"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_run_budget_reservations_terminal_prune"
CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON public.run_budget_reservations (COALESCE(settled_at, created_at)) WHERE state IN ('settled', 'released')"


def upgrade() -> None:
    op.execute(CREATE_INDEX_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="run_budget_reservations")
