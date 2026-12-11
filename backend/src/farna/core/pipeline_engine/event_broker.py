"""Per-run live event fan-out, backed by a durable event log (FAR-3134).

Architecture after FAR-3134
---------------------------
- One ``RunEventBroker`` per active run, keyed by run_id in ``BrokerRegistry``.
- The executor publishes events through ``broker.publish()``.
- WebSocket handlers subscribe through ``broker.subscribe()`` for LIVE delivery.
- **History and order come from the durable store** (``event_store.RunEventStore``
  / the ``run_events`` table), never from this process. A broker created by the
  write side carries an ``event_store``: ``publish`` enqueues, and a per-broker
  writer task persists each ordered batch BEFORE delivering it to subscribers.
  The executor is never blocked on a slow consumer, and anything a subscriber
  has already seen is replayable from Postgres.
- A broker created by a reader (the WebSocket handler on an instance that is not
  executing the run) is live-only; the transport reads history from the store and
  polls it for cross-process delivery.

Retired by FAR-3134: the in-process ``deque(maxlen=100)`` ring buffer and
``BrokerRegistry.replay_since`` were the only working replay path and were
per-process, so a client connected to a different instance — or a client that
reconnected to the next release — got nothing. They are gone; the durable store
replaces them. Redis, when configured, remains optional LIVE fan-out only and is
never a source of history.

Subscribers are held as weak references so a disconnected WebSocket handler that
drops its queue reference is cleaned up automatically.
"""

import asyncio
import logging
import time
import uuid
import weakref
from typing import Any

from farna.core.events.redis_broker import RedisEventBroker
from farna.core.pipeline_engine.event_store import RunEvent, RunEventStore

_log = logging.getLogger(__name__)

#: Maximum events coalesced into one durable INSERT batch. Bounds one write and
#: keeps the durability lag low under a burst of stdout chunks.
_WRITER_BATCH_SIZE = 50

#: Queue marker: drain everything already enqueued, then finish the subscribers.
_SENTINEL: object = object()


def _log_redis_error(task: asyncio.Task[Any]) -> None:
    """Log any exception from a fire-and-forget Redis task."""
    try:
        exc = task.exception()
        if exc is not None:
            _log.warning("redis.publish_failed", exc_info=exc)
    except asyncio.CancelledError:
        pass


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the running event loop, or ``None`` when called with no loop.

    ``publish``/``close`` are sync methods that may be invoked from threads or
    during shutdown where no event loop is running. ``asyncio.create_task``
    would raise ``RuntimeError`` there, so the caller must fall back to a no-op
    (best-effort persistence/Redis broadcast fails open with a log).
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class RunEventBroker:
    """Live fan-out for a single run, with write-behind durable persistence.

    ``event_store`` is present only on the broker created by the WRITE side (the
    executor). It is what makes persisted history authoritative: events are
    queued, persisted in order, and only then delivered to live subscribers.
    """

    def __init__(
        self,
        run_id: uuid.UUID,
        redis_broker: RedisEventBroker | None = None,
        event_store: RunEventStore | None = None,
        start_seq: int = 0,
    ) -> None:
        self._run_id = run_id
        self._seq = start_seq
        self._subscribers: weakref.WeakSet[asyncio.Queue[RunEvent | None]] = weakref.WeakSet()
        self._closed = False
        self._created_at = time.monotonic()
        self._redis_broker = redis_broker
        self._event_store = event_store
        self._write_queue: asyncio.Queue[RunEvent | object] = asyncio.Queue()
        self._writer_task: asyncio.Task[None] | None = None
        self._pending = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._write_failures = 0

    @property
    def run_id(self) -> uuid.UUID:
        return self._run_id

    def publish(self, event_type: str, payload: dict[str, Any]) -> RunEvent:
        """Emit an event; persist it durably (when configured), then fan out.

        Returns immediately: the executor is never blocked on the durable write
        or on a slow subscriber. With an ``event_store`` the event is delivered
        to live subscribers by the writer task AFTER its row is committed. With
        no store (reader-side brokers and unit tests) delivery is synchronous.
        """
        if self._closed:
            raise RuntimeError(f"Broker for run {self._run_id} is closed")
        self._seq += 1
        event = RunEvent(seq=self._seq, event_type=event_type, run_id=self._run_id, payload=payload)
        if self._event_store is not None:
            if self._ensure_writer():
                self._pending += 1
                self._idle.clear()
                self._write_queue.put_nowait(event)
                return event
            # No event loop to run the writer task on: persistence cannot be
            # attempted. Fail open with a loud log, then still fan out live.
            _log.warning(
                "event_broker.persistence_skipped",
                extra={"run_id": str(self._run_id)},
            )
        self._deliver(event)
        return event

    async def flush(self) -> None:
        """Wait until every event published so far has been persisted/delivered.

        Used at run finalisation so the terminal event is durably stored before
        the process can move on, and in tests to observe the write-behind.
        """
        if self._event_store is None or self._writer_task is None:
            return
        while not self._idle.is_set():
            await self._idle.wait()

    def subscribe(self) -> asyncio.Queue[RunEvent | None]:
        """Return a Queue that receives future events. Caller must unsubscribe."""
        if self._closed:
            raise RuntimeError(f"Broker for run {self._run_id} is closed")
        q: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[RunEvent | None]) -> None:
        self._subscribers.discard(q)

    def attach_store(self, event_store: RunEventStore, start_seq: int) -> None:
        """Upgrade a reader-side broker to the write side in place.

        A WebSocket reader can create a run's broker before the executor does.
        When the write side arrives it must gain the durable store and continue
        the run's sequence from the persisted ``MAX(seq)`` — never remain
        live-only (which would stop ``publish`` from persisting) and never
        restart the cursor at 1. An allocator that has already advanced past
        ``start_seq`` is never lowered.
        """
        if self._event_store is None:
            self._event_store = event_store
        self._seq = max(self._seq, start_seq)

    def close(self) -> None:
        """Signal the run is done once queued events are persisted and delivered.

        With a writer task the sentinel is queued behind the pending events, so
        subscribers receive every event before the terminal ``None`` sentinel.
        """
        self._closed = True
        if self._write_failures:
            # Surfaced again at close: the per-batch ERROR is easy to lose in a
            # busy worker log, and this is the run's final durability verdict.
            _log.error(
                "event_broker.closed_with_write_failures",
                extra={"run_id": str(self._run_id), "count": self._write_failures},
            )
        if self._writer_task is not None and not self._writer_task.done():
            self._write_queue.put_nowait(_SENTINEL)
        else:
            self._finish_subscribers()
        self._close_redis()

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _ensure_writer(self) -> bool:
        """Start the writer task when a loop is running. False when there is none."""
        loop = _running_loop()
        if loop is None:
            return False
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = loop.create_task(self._writer_loop())
        return True

    def _deliver(self, event: RunEvent) -> None:
        """Fan one event out to live subscribers and optional Redis broadcast."""
        for q in self._subscribers:
            q.put_nowait(event)
        if self._redis_broker is not None:
            loop = _running_loop()
            if loop is None:
                _log.warning(
                    "event_broker.redis_broadcast_skipped",
                    extra={"run_id": str(self._run_id)},
                )
            else:
                task = loop.create_task(self._redis_broker.publish(str(self._run_id), event.to_json()))
                task.add_done_callback(_log_redis_error)

    async def _persist_batch(self, batch: list[RunEvent]) -> None:
        """Persist one ordered batch; a failure is logged, never silently dropped."""
        assert self._event_store is not None
        try:
            await self._event_store.append_batch(batch)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._write_failures += len(batch)
            _log.exception(
                "event_broker.persistence_failed",
                extra={
                    "run_id": str(self._run_id),
                    "count": len(batch),
                    "first_seq": batch[0].seq,
                    "last_seq": batch[-1].seq,
                },
            )

    async def _writer_loop(self) -> None:
        """Drain the write queue in order: persist each batch, then deliver it."""
        sentinel_pending = False
        try:
            while not sentinel_pending:
                item = await self._write_queue.get()
                if item is _SENTINEL:
                    break
                batch, sentinel_pending = self._drain_write_batch(item)  # type: ignore[arg-type]
                await self._persist_batch(batch)
                for event in batch:
                    self._deliver(event)
                self._pending -= len(batch)
                if self._pending <= 0:
                    self._pending = 0
                    self._idle.set()
        finally:
            self._pending = 0
            self._idle.set()
            # Only a CLOSED broker signals the terminal sentinel. A writer task
            # cancelled by an event-loop shutdown (e.g. a short-lived loop) must
            # never end a still-running stream early.
            if self._closed:
                self._finish_subscribers()

    def _drain_write_batch(self, first: RunEvent) -> tuple[list[RunEvent], bool]:
        """Coalesce queued events behind *first* into one durable batch.

        Returns ``(batch, sentinel_pending)``. Draining stops at
        ``_WRITER_BATCH_SIZE`` or when an empty queue is reached; a terminal
        sentinel encountered while draining is reported so the caller can stop
        after persisting and delivering the batch already collected.
        """
        batch: list[RunEvent] = [first]
        sentinel_pending = False
        while len(batch) < _WRITER_BATCH_SIZE:
            try:
                nxt = self._write_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if nxt is _SENTINEL:
                sentinel_pending = True
                break
            batch.append(nxt)  # type: ignore[arg-type]
        return batch, sentinel_pending

    def _finish_subscribers(self) -> None:
        """Send the terminal sentinel to every subscriber and clear the set."""
        for q in self._subscribers:
            q.put_nowait(None)
        self._subscribers.clear()

    def _close_redis(self) -> None:
        if self._redis_broker is None:
            return
        loop = _running_loop()
        if loop is None:
            _log.warning(
                "event_broker.redis_close_skipped",
                extra={"run_id": str(self._run_id)},
            )
            return
        task = loop.create_task(self._redis_broker.close())
        task.add_done_callback(_log_redis_error)


class BrokerRegistry:
    """Global registry of per-run brokers. One instance per process.

    If *redis_broker* is provided, every new RunEventBroker created by
    :meth:`get_or_create` will receive it for optional live cross-worker
    broadcasting (never for replay).
    """

    def __init__(self, redis_broker: RedisEventBroker | None = None) -> None:
        self._brokers: dict[uuid.UUID, RunEventBroker] = {}
        self._redis_broker = redis_broker

    def get_or_create(
        self,
        run_id: uuid.UUID,
        event_store: RunEventStore | None = None,
        start_seq: int = 0,
    ) -> RunEventBroker:
        """Return the run's broker, upgrading it to the write side when known.

        A reader (the WebSocket handler) may create the broker first with no
        store; the executor then asks for the same run's broker carrying a
        store and a seed. Upgrading in place means the reader-first ordering
        cannot permanently disable durability or restart the cursor at 1: the
        store is attached and the allocator is seeded without ever lowering an
        already-advanced ``seq``. A broker that already has a store is never
        re-seeded by a later reader call (which passes neither argument).
        """
        broker = self._brokers.get(run_id)
        if broker is None:
            broker = RunEventBroker(
                run_id,
                redis_broker=self._redis_broker,
                event_store=event_store,
                start_seq=start_seq,
            )
            self._brokers[run_id] = broker
        elif event_store is not None:
            broker.attach_store(event_store, start_seq)
        return broker

    def get(self, run_id: uuid.UUID) -> RunEventBroker | None:
        return self._brokers.get(run_id)

    def close(self, run_id: uuid.UUID) -> None:
        broker = self._brokers.pop(run_id, None)
        if broker is not None:
            broker.close()

    def cleanup_stale(self, max_age_seconds: int = 3600) -> None:
        """Remove brokers that have been closed or are older than max_age_seconds."""
        now = time.monotonic()
        stale = [run_id for run_id, broker in self._brokers.items() if not broker.is_closed and now - broker._created_at > max_age_seconds]
        for run_id in stale:
            self.close(run_id)

    @property
    def active_run_count(self) -> int:
        return len(self._brokers)


# Module-level singleton — shared by executor and WebSocket handler
_registry = BrokerRegistry()


def get_registry() -> BrokerRegistry:
    return _registry


def configure_registry(redis_broker: RedisEventBroker | None = None) -> None:
    """Set the optional Redis live-fan-out broker on the registry.

    Redis carries live fan-out only; it is never a source of run-event history.
    There is no production caller today — the durable store is the replay path.
    """
    _registry._redis_broker = redis_broker
