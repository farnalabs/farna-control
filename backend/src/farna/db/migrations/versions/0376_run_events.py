"""FAR-3134 - the durable per-run event log behind run-event continuity.

Adds ``run_events``: one row per event a run published, keyed by
``(run_id, seq)``. It exists so a client that disconnects and reconnects to a
DIFFERENT instance — or to the next release after a rolling upgrade — can replay
the run's events from durable storage instead of an in-process ring buffer that
never held them in the first place.

Shape
-----
* ``run_id`` FK -> ``runs.id`` ``ON DELETE CASCADE``: the run is the tenant
  anchor and the run-retention purge removes the events with the run.
* ``seq`` per run, 1-based, ``UNIQUE (run_id, seq)``: the client's cursor. The
  unique constraint is the hard backstop against a reset allocator.
* ``payload`` is ``jsonb`` (matches ``JSONB_COL`` in the ORM model).
* ``created_at`` is the insert instant and carries the retention sweep's index;
  ``event_timestamp`` preserves the producer's timestamp for a faithful replay.

Tenancy
-------
Deliberately no ``organisation_id`` and no RLS policy, the same aggregate-child
shape as ``continuous_improvement_findings`` (0374): the only supported read
resolves the parent run under the caller's organisation context first and then
filters by ``run_id``. There is no direct by-id read.

Cost / safety
-------------
One new table and two indexes. No existing table is touched, no row rewrite, no
backfill.

Downgrade
---------
Drops ``run_events``. **DATA LOSS** for every event written after this
migration (observability history only; the run record and its outputs are
unaffected).

Revision ID: 0376_run_events
Revises: 0375_eval_collection_pins
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0376_run_events"
down_revision: str | None = "0375_eval_collection_pins"
branch_labels = None
depends_on = None

# Role-guarded grant, the same shape as 0352/0373/0374. __ROLE__ is a fixed,
# code-owned role name, never external input.
_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

# Re-declared locally rather than imported from farna.db.models.base: a shipped
# migration is a frozen snapshot and must not depend on live application code.
_UUID_DEFAULT_SQL = "gen_random_uuid()"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        # Adding privileges to a role that already exists is additive; the gate
        # cannot infer that from the DO block's SQL text.
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "run_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("event_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_run_events"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_run_events_run_id",
        ),
        sa.UniqueConstraint("run_id", "seq", name="uq_run_events_run_seq"),
        sa.CheckConstraint("seq >= 1", name="ck_run_events_seq_positive"),
    )
    # Retention sweep index (terminal runs older than the event window).
    op.create_index("ix_run_events_created_at", "run_events", ["created_at"])
    _grant("run_events")


def downgrade() -> None:
    op.drop_index("ix_run_events_created_at", table_name="run_events")
    op.drop_table("run_events")
