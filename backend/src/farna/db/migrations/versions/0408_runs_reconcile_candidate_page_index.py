"""0408 - partial index for the dispatcher_reconcile per-org candidate page.

The 60s ``dispatcher_reconcile`` tick scans each organisation's reconcilable
rows in bounded keyset pages: the candidate-page query filters
``organisation_id`` and ``status IN (REDISPATCHABLE_STATUSES)``, orders by
``(created_at, id)`` and applies a keyset predicate plus a limit. This migration
adds the partial index ``ix_runs_reconcile_candidate_page`` on
``public.runs (organisation_id, created_at, id)`` with that status predicate,
so the page is served from an index range scan instead of scanning the ``runs``
table per organisation per tick.

The index is built non-concurrently (a plain ``CREATE INDEX``): the
single-transaction Alembic migration environment cannot run ``CONCURRENTLY``
(it cannot execute inside a transaction block, and the upgrade runs as one
transaction). A concurrent/online build was considered and is not possible in
this environment.

The plain build takes a SHARE lock on ``runs`` for the duration of the build,
briefly blocking writes to the table inside the release-command upgrade. That
window is accepted because the index is PARTIAL over the active-status set: only
rows matching the ``REDISPATCHABLE_STATUSES`` predicate enter the index, so the
build touches the active-row fraction of ``runs`` rather than the whole table,
and it is a one-time cost inside the upgrade rather than a recurring one.

Revision ID: 0408_runs_reconcile_candidate_page_index
Revises: 0407_runs_family_child_owner_unresolved
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from farna.lifecycle import REDISPATCHABLE_STATUSES
from farna.vocab_compat import storage_status_sql_in_list

revision: str = "0408_runs_reconcile_candidate_page_index"
down_revision: str | None = "0407_runs_family_child_owner_unresolved"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_runs_reconcile_candidate_page"
STATUS_PREDICATE_SQL = f"status IN ({storage_status_sql_in_list(REDISPATCHABLE_STATUSES)})"
CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON public.runs (organisation_id, created_at, id) WHERE {STATUS_PREDICATE_SQL}"


def upgrade() -> None:
    op.execute(CREATE_INDEX_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="runs")
