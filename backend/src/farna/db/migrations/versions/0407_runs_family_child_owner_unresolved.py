from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision: str = "0407_runs_family_child_owner_unresolved"
down_revision: str | None = "0406_break_glass_function_ownership"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

CHILD_TABLES: tuple[str, ...] = (
    "run_attempts",
    "run_evidence",
    "run_node_outputs",
)

_BATCH_SIZE = 500
_MIN_UUID = "00000000-0000-0000-0000-000000000000"
_REHEARSAL_ENV_VAR = "ALEMBIC_REHEARSAL"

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

_ADD_COLUMN_SQL: dict[str, sa.TextClause] = {table: sa.text(f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS owner_unresolved boolean") for table in CHILD_TABLES}


@contextmanager
def _backfill_connection(bind: sa.Connection) -> Iterator[sa.Connection]:
    if os.environ.get(_REHEARSAL_ENV_VAR) == "1":
        yield bind
        return
    engine = getattr(bind, "engine", None)
    if engine is None:
        yield bind
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as side:
        if side.execute(sa.text("SELECT to_regclass('public.run_attempts')")).scalar() is None:
            yield bind
            return
        yield side


def _ensure_columns(bind: sa.Connection, connection: sa.Connection) -> None:
    if connection is bind:
        for table in CHILD_TABLES:
            op.add_column(table, sa.Column("owner_unresolved", sa.Boolean(), nullable=True))
        return
    for table in CHILD_TABLES:
        # migration-gate: additive-sql
        connection.execute(_ADD_COLUMN_SQL[table])


def _backfill_legacy_children(bind: sa.Connection) -> dict[str, int]:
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
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        for table in CHILD_TABLES:
            op.add_column(table, sa.Column("owner_unresolved", sa.Boolean(), nullable=True))
        return
    with _backfill_connection(bind) as connection:
        _ensure_columns(bind, connection)
        counts = _backfill_legacy_children(connection)
    print(  # noqa: T201 - migrations signal progress via stdout; the structured logger does not render in fly logs
        f"0407_runs_family_child_owner_unresolved: marked legacy owner_unresolved on {sum(counts.values())} child row(s) {counts}"
    )


def downgrade() -> None:
    for table in reversed(CHILD_TABLES):
        op.drop_column(table, "owner_unresolved")
