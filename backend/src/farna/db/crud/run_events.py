"""Run-event retention (FAR-3134).

Run events are observability history, not the run record, so they age out much
sooner than the ``runs`` row they belong to. Two tiers bound the table:

* ``run_events.run_id`` is ``ON DELETE CASCADE`` to ``runs`` — deleting a run
  (the 90-day run-retention purge, org deletion) removes its events.
* :func:`purge_expired_run_events` removes events of TERMINAL runs older than
  :data:`RUN_EVENT_RETENTION_DAYS`, called from the hourly retention cron via
  ``crud.run.batch_delete_old_terminal_runs``. A LIVE run's events are never
  removed by age, so retention can never punch a hole in a running stream.

The cursor-expiry contract in the transport is derived from this window: a
client asking to resume from older than the retained rows gets the explicit
``cursor_expired`` signal instead of a silently truncated list.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.run import TERMINAL_STATUSES, Run
from farna.db.models.run_event import RunEventRecord

__all__ = ["RUN_EVENT_RETENTION_DAYS", "purge_expired_run_events"]

#: How long a terminal run's events are kept for replay. Seven days covers the
#: reconnect/upgrade window comfortably while keeping the table bounded; chunk
#: events are the noisiest per-run rows in the database.
RUN_EVENT_RETENTION_DAYS = 7

_DEFAULT_BATCH_SIZE = 500


async def purge_expired_run_events(
    session: AsyncSession,
    *,
    retention_days: int = RUN_EVENT_RETENTION_DAYS,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> int:
    """Delete events of terminal runs older than *retention_days*.

    Batched so one tick never holds a long lock over a large table. Returns the
    number of rows deleted. The caller owns the transaction (the hourly retention
    cron supplies a system-scoped one).
    """
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    deleted_total = 0
    while True:
        ids = list(
            (
                await session.execute(
                    select(RunEventRecord.id)
                    .join(Run, Run.id == RunEventRecord.run_id)
                    .where(
                        Run.status.in_(TERMINAL_STATUSES),
                        RunEventRecord.created_at < cutoff,
                    )
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        await session.execute(delete(RunEventRecord).where(RunEventRecord.id.in_(ids)))
        deleted_total += len(ids)
        if len(ids) < batch_size:
            break
    return deleted_total
