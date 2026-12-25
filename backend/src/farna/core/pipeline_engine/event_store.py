"""Durable run-event store (FAR-3134).

The ONE authoritative source of run-event order and history. The in-process
broker (``event_broker``) is live fan-out only; this module is what a client
replays from when it reconnects — to the same process, another process, or the
next release after a rolling upgrade.

Invariant
---------
A run's events are replayable from durable storage for at least the reconnect
window, and the cursor (``seq``) is meaningful across processes and instances.

* ``seq`` is allocated by the single writer that owns the run's execution and
  is unique per run (``uq_run_events_run_seq``). A resumed run seeds the
  allocator from :meth:`RunEventStore.max_seq` so the cursor continues instead
  of resetting to 1.
* Writes are queued and drained by a per-broker writer task, so the executor is
  never blocked on a slow consumer; delivery to live subscribers happens AFTER
  the row is committed, so anything a client has already seen is replayable.
* Retention is enforced by ``crud.run_events.purge_expired_run_events`` (the
  hourly retention cron); a read that predates the retained window reports
  ``cursor_expired`` rather than returning a silently truncated list.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.credential_redaction import REDACTED_VALUE, scrub_credentials
from farna.db.models.run_event import DEFAULT_REPLAY_LIMIT, RunEventRecord

__all__ = ["DEFAULT_REPLAY_LIMIT", "ReplayPage", "RunEvent", "RunEventStore"]


@dataclass
class RunEvent:
    """One run event. ``to_json`` is the WebSocket/REST wire shape."""

    seq: int
    event_type: str
    run_id: uuid.UUID
    payload: dict[str, Any]
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "type": self.event_type,
            "run_id": str(self.run_id),
            "payload": self.payload,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True)
class ReplayPage:
    """The result of one replay read.

    ``cursor_expired`` means the requested cursor is OLDER than what the durable
    store still holds (retention removed it). The caller must signal the client
    to refetch run state; the returned ``events`` (if any) start at
    ``oldest_seq`` and are still safe to apply.
    """

    events: list[RunEvent]
    cursor_expired: bool
    oldest_seq: int | None
    has_more: bool


class RunEventStore:
    """Read/write the durable run-event log through a session factory."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def max_seq(self, run_id: uuid.UUID) -> int:
        """Return the highest persisted ``seq`` for *run_id* (0 when none).

        The executor seeds a resumed run's broker with this so its allocator
        continues the cursor instead of colliding with the rows already stored.
        """
        # Explicit transaction: the API DI session factory is ``autobegin=False``
        # (and so is the executor's), so a query before ``begin()`` raises.
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(select(func.max(RunEventRecord.seq)).where(RunEventRecord.run_id == run_id))
        return int(value or 0)

    async def append_batch(self, events: Sequence[RunEvent]) -> None:
        """Persist one ordered batch of events for the same run.

        Called only from the broker's writer task, after which delivery to live
        subscribers happens. A raised exception means the batch was NOT stored;
        the caller logs it loudly (durability failure is surfaced, never silent).
        """
        if not events:
            return
        rows = []
        for event in events:
            scrubbed_payload, _changed = scrub_credentials(event.payload, sentinel=REDACTED_VALUE, scrub_keys=True)
            rows.append(
                {
                    "run_id": event.run_id,
                    "seq": event.seq,
                    "event_type": event.event_type,
                    "payload": scrubbed_payload,
                    "event_timestamp": event.timestamp,
                }
            )
        async with self._session_factory() as session, session.begin():
            await session.execute(insert(RunEventRecord), rows)

    async def read_since(
        self,
        run_id: uuid.UUID,
        since_seq: int,
        *,
        limit: int = DEFAULT_REPLAY_LIMIT,
        event_types: Collection[str] | None = None,
        node_id: str | None = None,
    ) -> ReplayPage:
        """Return events with ``seq > since_seq``, oldest first.

        ``cursor_expired`` is true when the requested cursor is older than the
        retained window:

        * a gap before the first retained row (``oldest_seq > since_seq + 1``), or
        * the run has no retained events at all AND the client claims to have
          seen some (``since_seq > 0``).

        A first-ever connection (``since_seq == 0``) with no rows is a normal
        empty page, not an expiry: the run may not have published yet.

        ``event_types`` / ``node_id`` narrow the returned rows (and therefore
        what the ``limit`` applies to); the expiry check always considers the
        run's WHOLE retained stream, so a filtered read cannot mask a gap.
        """
        # Explicit transaction: the API DI session factory is ``autobegin=False``,
        # so a read before ``begin()`` raises (HTTP 500 on the events routes).
        async with self._session_factory() as session, session.begin():
            oldest_seq = await session.scalar(select(func.min(RunEventRecord.seq)).where(RunEventRecord.run_id == run_id))
            # Expiry is judged from the run's WHOLE retained stream, before any
            # filter narrows the rows, so a filtered read cannot mask a gap —
            # including the empty-filter early return below.
            oldest = _optional_int(oldest_seq)
            cursor_expired = oldest > since_seq + 1 if oldest is not None else since_seq > 0
            stmt = select(RunEventRecord).where(RunEventRecord.run_id == run_id, RunEventRecord.seq > since_seq)
            if event_types is not None:
                types = tuple(event_types)
                if not types:
                    return ReplayPage(events=[], cursor_expired=cursor_expired, oldest_seq=oldest, has_more=False)
                stmt = stmt.where(RunEventRecord.event_type.in_(types))
            if node_id is not None:
                stmt = stmt.where(RunEventRecord.payload["node_id"].as_string() == node_id)
            rows = (await session.execute(stmt.order_by(RunEventRecord.seq).limit(limit))).scalars().all()

        events = [
            RunEvent(
                seq=row.seq,
                event_type=row.event_type,
                run_id=row.run_id,
                payload=dict(row.payload or {}),
                timestamp=row.event_timestamp,
            )
            for row in rows
        ]
        return ReplayPage(
            events=events,
            cursor_expired=cursor_expired,
            oldest_seq=oldest,
            has_more=len(events) == limit,
        )


def _optional_int(value: Any) -> int | None:
    """Normalise a SQL ``MIN()`` result to ``int | None`` for mypy strict."""
    if value is None:
        return None
    return int(value)
