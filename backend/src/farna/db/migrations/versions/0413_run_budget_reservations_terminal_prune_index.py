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
