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
