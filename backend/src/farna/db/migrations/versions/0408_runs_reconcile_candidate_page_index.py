"""0408 - partial index for the dispatcher_reconcile per-org candidate page.

The 60s ``dispatcher_reconcile`` tick scans each organisation's reconcilable
rows in bounded keyset pages: the candidate-page query filters
``organisation_id`` and ``status IN (REDISPATCHABLE_STATUSES)``, orders by
``(created_at, id)`` and applies a keyset predicate plus a limit. This migration
adds the partial index ``ix_runs_reconcile_candidate_page`` on
``public.runs (organisation_id, created_at, id)`` with that status predicate,
so the page is served from an index range scan instead of scanning the ``runs``
table per organisation per tick.

The index is built non-concurrently (a plain ``CREATE INDEX``) because the
single-transaction Alembic migration environment cannot run ``CONCURRENTLY``
(it cannot execute inside a transaction block, and the upgrade runs as one
transaction); a concurrent/online build was considered and is not possible in
this environment. The plain build holds a SHARE lock on ``runs`` (blocking
INSERT/UPDATE/DELETE on the table) for the duration of one full heap scan of
``runs`` plus the B-tree build of the rows matching the status predicate. The
partial predicate limits what is written into the index (smaller index, less
write amplification); it does not reduce the build scan, which reads the whole
heap and evaluates the predicate per row. The same constraint is recorded by
migrations 0378, 0380 and 0381.

No production table-size or build-time measurement was taken for this change.
The one-time lock window coincides with the release-command upgrade and follows
the same accepted house pattern as 0378/0380; it should be revisited with an
online build path if ``runs`` grows enough for the lock window to matter.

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
