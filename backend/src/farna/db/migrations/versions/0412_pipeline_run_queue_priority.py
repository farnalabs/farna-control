"""0412 - pipeline and run queue priority for the capacity queue.

Adds ``queue_priority`` (integer 0..9, NOT NULL, default 5, lower runs sooner)
to ``pipelines`` and ``runs`` with named CHECK constraints, and replaces the
dispatcher_reconcile candidate-page index ``ix_runs_reconcile_candidate_page``
with the priority-first four-column key
``(organisation_id, queue_priority, created_at, id)`` under the same
``REDISPATCHABLE_STATUSES`` partial predicate. The replacement is an atomic
same-name index replacement: both statements run in the migration transaction,
so the previous release never observes the index missing. Non-concurrent per
the house pattern (the single-transaction Alembic environment cannot run
``CONCURRENTLY``; migrations 0378, 0380, 0381 and 0408 carry the same note).

Existing rows take the server default 5 (no data rewrite on PostgreSQL 11+);
no backfill is needed. No new table, so RLS is inherited unchanged.

Revision ID: 0412_pipeline_run_queue_priority
Revises: 0411_account_sso_provider_key
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from farna.lifecycle import REDISPATCHABLE_STATUSES
from farna.queue_priority import QUEUE_PRIORITY_DEFAULT, QUEUE_PRIORITY_MAX, QUEUE_PRIORITY_MIN
from farna.vocab_compat import storage_status_sql_in_list

revision: str = "0412_pipeline_run_queue_priority"
down_revision: str | None = "0411_account_sso_provider_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PIPELINES_TABLE = "pipelines"
RUNS_TABLE = "runs"
PIPELINE_PRIORITY_CONSTRAINT = "ck_pipelines_queue_priority"
RUN_PRIORITY_CONSTRAINT = "ck_runs_queue_priority"
QUEUE_PRIORITY_CHECK_SQL = f"queue_priority BETWEEN {QUEUE_PRIORITY_MIN} AND {QUEUE_PRIORITY_MAX}"
QUEUE_PRIORITY_SERVER_DEFAULT = str(QUEUE_PRIORITY_DEFAULT)

INDEX_NAME = "ix_runs_reconcile_candidate_page"
STATUS_PREDICATE_SQL = f"status IN ({storage_status_sql_in_list(REDISPATCHABLE_STATUSES)})"
CREATE_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON public.runs (organisation_id, queue_priority, created_at, id) WHERE {STATUS_PREDICATE_SQL}"
CREATE_PREVIOUS_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON public.runs (organisation_id, created_at, id) WHERE {STATUS_PREDICATE_SQL}"


def upgrade() -> None:
    for table, constraint in (
        (PIPELINES_TABLE, PIPELINE_PRIORITY_CONSTRAINT),
        (RUNS_TABLE, RUN_PRIORITY_CONSTRAINT),
    ):
        op.add_column(
            table,
            sa.Column(
                "queue_priority",
                sa.Integer(),
                nullable=False,
                server_default=QUEUE_PRIORITY_SERVER_DEFAULT,
            ),
        )
        op.create_check_constraint(
            constraint,
            table,
            QUEUE_PRIORITY_CHECK_SQL,
            postgresql_not_valid=True,
        )
    op.execute("ALTER TABLE public.pipelines VALIDATE CONSTRAINT ck_pipelines_queue_priority")  # migration-gate: additive-sql
    op.execute("ALTER TABLE public.runs VALIDATE CONSTRAINT ck_runs_queue_priority")  # migration-gate: additive-sql
    op.drop_index(INDEX_NAME, table_name=RUNS_TABLE)
    op.execute(CREATE_INDEX_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_runs_reconcile_candidate_page")
    op.execute(CREATE_PREVIOUS_INDEX_SQL)
    for table, constraint in (
        (RUNS_TABLE, RUN_PRIORITY_CONSTRAINT),
        (PIPELINES_TABLE, PIPELINE_PRIORITY_CONSTRAINT),
    ):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "queue_priority")
