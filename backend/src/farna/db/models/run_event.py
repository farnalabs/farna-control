"""run_events — the durable per-run event log (FAR-3134).

This is the storage half of run-event continuity. Before it, run events lived
only in an in-process ``RunEventBroker`` ring buffer, so a client could replay
them only if it was connected to the same process that executed the run — which
is never the case in a real deployment (the run executes in the SAQ ``runs``
worker, the socket is served by the web process). A reconnect to another
instance, or to the next release after a rolling upgrade, lost every event in
the gap.

The invariant this table carries
--------------------------------
**A run's events are replayable from durable storage for at least the reconnect
window, and the cursor (``seq``) is meaningful across processes and instances.**

Consequences of the invariant:

* ``seq`` is per run, monotonic and allocated by the single writer that owns the
  run's execution. It is the cursor a client sends back as ``since_event_seq`` /
  ``since_seq``. Because it is stored, it survives a process restart: a resumed
  run seeds its allocator from ``MAX(seq)`` for that run (see
  ``farna.core.pipeline_engine.event_store``).
* ``(run_id, seq)`` is UNIQUE, so a duplicate or reset allocator is rejected by
  the database rather than silently reordering history.
* The table is the ONE authoritative source of event ORDER and HISTORY. The
  in-process broker is live fan-out only; Redis, when configured, is optional
  live fan-out. Neither is a source of truth for replay.

Tenancy
-------
No ``organisation_id`` of its own. ``run_events`` is an aggregate child of the
org-scoped ``runs`` row (the same shape as ``continuous_improvement_findings``):
every read resolves the parent run under the caller's organisation context first
and only then filters by ``run_id``, so there is no direct by-id read that could
cross a tenant boundary.

Retention
---------
Bounded on purpose, in two tiers:

* **On the run** — ``run_id`` is ``ON DELETE CASCADE``, so the age-based
  run-retention purge (and org deletion) removes a run's events with the run.
* **Faster than the run** — events are observability data, not the run record.
  The hourly retention cron (via ``crud.run.batch_delete_old_terminal_runs``)
  deletes events of TERMINAL runs older than
  ``crud.run_events.RUN_EVENT_RETENTION_DAYS`` (7 days). A live run's events are
  never purged by age, so retention can never punch a hole in a running stream.

When a client asks to resume from a cursor older than what retention kept, the
transport answers with the explicit cursor-expired signal instead of an empty
success — see ``docs/operations/run-event-continuity.md``.

This table is deliberately NOT part of the evidence pack or any signed
artefact. Folding run events into signed evidence is a separate decision.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base

#: The maximum number of events a single replay read returns unless the caller
#: narrows or widens it. Keeps one request bounded even for a run that streamed
#: tens of thousands of chunks.
DEFAULT_REPLAY_LIMIT = 1000


class RunEventRecord(Base):
    """One persisted run event (see the module docstring)."""

    __tablename__ = "run_events"
    __table_args__ = (
        # The cursor. Doubles as the replay index: its btree serves
        # ``WHERE run_id = ? AND seq > ? ORDER BY seq`` via the leftmost prefix
        # and the ordering, so a separate non-unique (run_id, seq) index would
        # be redundant.
        UniqueConstraint("run_id", "seq", name="uq_run_events_run_seq"),
        # seq is 1-based; 0 is the "send me everything" cursor, never a row.
        CheckConstraint("seq >= 1", name="ck_run_events_seq_positive"),
        # Retention drives its sweep from this column (terminal runs only).
        Index("ix_run_events_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(UUID_DEFAULT_SQL),
    )
    # Aggregate child: the run is the tenant anchor (RLS resolves it), and the
    # cascade is the run-retention path for these rows.
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="CASCADE", name="fk_run_events_run_id"),
        nullable=False,
    )
    # Per-run, monotonic, 1-based. See the module docstring.
    seq: Mapped[int] = mapped_column(Integer(), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # The event payload exactly as the broker published it (already redacted by
    # the publish site; see event_broker._deliver and run_ws._sanitize_event).
    payload: Mapped[Any] = mapped_column(JSONB_COL, nullable=False, default=dict)
    # The broker's event timestamp, not the insert time: a replay must reproduce
    # the original ordering information the live stream carried.
    event_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Insert time. Retention keys on this so a clock skew in event_timestamp can
    # never keep an ancient row alive.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )
