"""Durable run-event store and broker write-behind (FAR-3134).

These are the executable form of the continuity invariant: a run's events are
replayable from durable storage after the producing process is gone, the cursor
is meaningful across processes, and an expired cursor is an explicit signal.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.core.pipeline_engine.event_broker import BrokerRegistry, RunEventBroker
from farna.core.pipeline_engine.event_store import RunEvent, RunEventStore
from farna.db.crud.run import batch_delete_old_terminal_runs
from farna.db.crud.run_events import RUN_EVENT_RETENTION_DAYS, purge_expired_run_events
from farna.db.models.base import Base
from farna.db.models.run import Run
from farna.db.models.run_event import RunEventRecord


def _db_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'run_events.db'}"


async def _close_and_wait(broker: RunEventBroker) -> None:
    """Close a write-behind broker and await its drained writer task."""
    broker.close()
    task = broker._writer_task
    if task is not None:
        await task


async def _create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Run.__table__, RunEventRecord.__table__]))


async def _insert_run(engine: AsyncEngine, *, status: str, created_at: datetime | None = None) -> uuid.UUID:
    """Insert the minimal runs row the retention join needs."""
    run_id = uuid.uuid4()
    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        session.add(
            Run(
                id=run_id,
                organisation_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                snapshot_id=uuid.uuid4(),
                trigger_type="manual",
                status=status,
                run_number=1,
                input_hash="a" * 64,
                langgraph_thread_id=f"org:run-{run_id}",
                created_at=created_at or datetime.now(UTC),
            )
        )
    return run_id


def _event(run_id: uuid.UUID, seq: int, payload: dict | None = None) -> RunEvent:
    return RunEvent(seq=seq, event_type="node.stdout_chunk", run_id=run_id, payload=payload or {"node_id": "n1", "chunk": str(seq)})


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncEngine:
    eng = create_async_engine(_db_url(tmp_path))
    await _create_schema(eng)
    yield eng
    await eng.dispose()


@pytest.fixture
def store(engine: AsyncEngine) -> RunEventStore:
    return RunEventStore(async_sessionmaker(engine, expire_on_commit=False))


# ---------------------------------------------------------------------------
# Durable replay survives the process
# ---------------------------------------------------------------------------


async def test_replay_after_process_death_returns_same_sequence_and_payloads(tmp_path: Path) -> None:
    """Write through the producing broker, drop everything in memory, re-read."""
    url = _db_url(tmp_path)
    first_engine = create_async_engine(url)
    await _create_schema(first_engine)
    first_store = RunEventStore(async_sessionmaker(first_engine, expire_on_commit=False))
    run_id = uuid.uuid4()

    broker = RunEventBroker(run_id, event_store=first_store)
    for i in range(1, 6):
        broker.publish("node.stdout_chunk", {"node_id": "n1", "chunk": f"chunk-{i}"})
    await broker.flush()
    await _close_and_wait(broker)

    # Simulated process death: the engine (and every in-memory broker) is gone.
    await first_engine.dispose()

    second_engine = create_async_engine(url)
    try:
        second_store = RunEventStore(async_sessionmaker(second_engine, expire_on_commit=False))
        page = await second_store.read_since(run_id, 0)
    finally:
        await second_engine.dispose()

    assert not page.cursor_expired
    assert [event.seq for event in page.events] == [1, 2, 3, 4, 5]
    assert [event.payload["chunk"] for event in page.events] == [f"chunk-{i}" for i in range(1, 6)]
    assert all(event.event_type == "node.stdout_chunk" for event in page.events)


async def test_replay_since_cursor_returns_only_newer_events(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, seq) for seq in range(1, 5)])

    page = await store.read_since(run_id, 2)

    assert [event.seq for event in page.events] == [3, 4]
    assert not page.cursor_expired


# ---------------------------------------------------------------------------
# Cursor expiry is an explicit signal, not an empty success
# ---------------------------------------------------------------------------


async def test_cursor_older_than_retention_reports_expired(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    # Retention kept only seq 5..8; the client last saw seq 3.
    await store.append_batch([_event(run_id, seq) for seq in range(5, 9)])

    page = await store.read_since(run_id, 3)

    assert page.cursor_expired
    assert page.oldest_seq == 5
    assert [event.seq for event in page.events] == [5, 6, 7, 8]


async def test_cursor_at_oldest_retained_is_not_expired(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, seq) for seq in range(5, 9)])

    page = await store.read_since(run_id, 4)

    assert not page.cursor_expired
    assert [event.seq for event in page.events] == [5, 6, 7, 8]


async def test_expired_entirely_for_a_client_with_a_cursor(store: RunEventStore) -> None:
    """No retained rows + a non-zero cursor means retention removed them all."""
    page = await store.read_since(uuid.uuid4(), 9)

    assert page.cursor_expired
    assert page.oldest_seq is None
    assert not page.events


async def test_first_connection_with_no_events_is_not_expired(store: RunEventStore) -> None:
    page = await store.read_since(uuid.uuid4(), 0)

    assert not page.cursor_expired
    assert not page.events


async def test_empty_event_type_filter_cannot_mask_an_expired_cursor(store: RunEventStore) -> None:
    """A filtered read still reports a pre-retention gap (docstring contract).

    The empty-``event_types`` early return used to hard-code
    ``cursor_expired=False``; expiry is now judged from the WHOLE retained
    stream before the filter narrows the rows.
    """
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, 12)])

    page = await store.read_since(run_id, 3, event_types=())

    assert page.cursor_expired
    assert page.oldest_seq == 12
    assert not page.events


# ---------------------------------------------------------------------------
# Ordering under concurrent publishes
# ---------------------------------------------------------------------------


async def test_concurrent_publishes_are_monotonic_and_unique(engine: AsyncEngine, store: RunEventStore) -> None:
    """One writer per run: concurrent publish calls still yield 1..N once each."""
    run_id = uuid.uuid4()
    broker = RunEventBroker(run_id, event_store=store)

    async def _publish(i: int) -> None:
        broker.publish("node.stdout_chunk", {"node_id": "n1", "chunk": f"c-{i}"})
        await asyncio.sleep(0)

    await asyncio.gather(*(_publish(i) for i in range(40)))
    await broker.flush()

    page = await store.read_since(run_id, 0, limit=1000)
    seqs = [event.seq for event in page.events]
    assert seqs == list(range(1, 41))
    assert len(set(seqs)) == len(seqs)


async def test_resumed_writer_continues_the_cursor(store: RunEventStore) -> None:
    """A restarted writer seeds from MAX(seq) instead of resetting to 1."""
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, seq) for seq in range(1, 4)])

    start_seq = await store.max_seq(run_id)
    resumed = RunEventBroker(run_id, event_store=store, start_seq=start_seq)
    resumed.publish("node.stdout_chunk", {"node_id": "n1", "chunk": "after-restart"})
    await resumed.flush()
    await _close_and_wait(resumed)

    page = await store.read_since(run_id, 0)
    assert [event.seq for event in page.events] == [1, 2, 3, 4]
    assert page.events[-1].payload["chunk"] == "after-restart"


# ---------------------------------------------------------------------------
# Delivery and failure surfaces
# ---------------------------------------------------------------------------


async def test_subscriber_receives_event_after_it_is_persisted(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    broker = RunEventBroker(run_id, event_store=store)
    queue = broker.subscribe()

    broker.publish("node_started", {"node_id": "n1"})
    received = await asyncio.wait_for(queue.get(), timeout=2.0)

    assert received.event_type == "node_started"
    page = await store.read_since(run_id, 0)
    assert [event.seq for event in page.events] == [received.seq]
    await _close_and_wait(broker)


async def test_write_failure_is_surfaced_and_does_not_kill_delivery(engine: AsyncEngine, caplog: pytest.LogCaptureFixture) -> None:
    class _FailingStore(RunEventStore):
        async def append_batch(self, events):  # type: ignore[override]
            raise RuntimeError("db down")

    run_id = uuid.uuid4()
    broker = RunEventBroker(run_id, event_store=_FailingStore(async_sessionmaker(engine, expire_on_commit=False)))
    queue = broker.subscribe()

    with caplog.at_level("ERROR", logger="farna.core.pipeline_engine.event_broker"):
        broker.publish("node_started", {"node_id": "n1"})
        received = await asyncio.wait_for(queue.get(), timeout=2.0)
        await _close_and_wait(broker)

    assert received.seq == 1
    messages = [record.message for record in caplog.records]
    assert "event_broker.persistence_failed" in messages
    assert "event_broker.closed_with_write_failures" in messages


async def test_registry_keeps_the_write_side_store(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    registry = BrokerRegistry()
    writer_broker = registry.get_or_create(run_id, event_store=store, start_seq=5)
    reader_broker = registry.get_or_create(run_id)

    assert reader_broker is writer_broker
    assert writer_broker.publish("node_started", {"node_id": "n1"}).seq == 6
    await writer_broker.flush()
    await _close_and_wait(writer_broker)


async def test_registry_upgrades_reader_first_broker_to_write_side(store: RunEventStore) -> None:
    """Reader-first ordering must not permanently disable durability (FAR-3134).

    A WebSocket handler can create the run's broker before the executor (e.g. a
    HITL resume inside the API process). The reader creates it live-only with no
    store and ``start_seq=0``; when the executor later asks for the same run's
    broker it must gain the store and continue from the persisted cursor — not
    stay live-only (so ``publish`` never persists) and not restart at 1.
    """
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, 1), _event(run_id, 2)])

    registry = BrokerRegistry()
    reader_broker = registry.get_or_create(run_id)
    assert reader_broker._event_store is None

    writer_broker = registry.get_or_create(run_id, event_store=store, start_seq=await store.max_seq(run_id))

    assert writer_broker is reader_broker
    assert reader_broker._event_store is store
    published = reader_broker.publish("node_started", {"node_id": "n1"})
    assert published.seq == 3
    await reader_broker.flush()
    page = await store.read_since(run_id, 2)
    assert [event.seq for event in page.events] == [3]
    await _close_and_wait(reader_broker)


async def test_registry_never_lowers_an_advanced_cursor(store: RunEventStore) -> None:
    """A later write-side attach never rewinds a broker whose ``seq`` advanced."""
    run_id = uuid.uuid4()
    registry = BrokerRegistry()
    broker = registry.get_or_create(run_id)
    broker.publish("node_started", {"node_id": "n1"})
    assert broker._seq == 1

    registry.get_or_create(run_id, event_store=store, start_seq=0)

    assert broker._seq == 1
    await _close_and_wait(broker)


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def test_purge_removes_only_old_terminal_run_events(engine: AsyncEngine, store: RunEventStore) -> None:
    old = datetime.now(UTC) - timedelta(days=RUN_EVENT_RETENTION_DAYS + 1)
    terminal_run = await _insert_run(engine, status="complete", created_at=old)
    running_run = await _insert_run(engine, status="running", created_at=old)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        session.add_all(
            [
                RunEventRecord(run_id=terminal_run, seq=1, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
                RunEventRecord(run_id=running_run, seq=1, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
            ]
        )

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        deleted = await purge_expired_run_events(session)

    assert deleted == 1
    terminal_page = await store.read_since(terminal_run, 0)
    running_page = await store.read_since(running_run, 0)
    assert not terminal_page.events
    assert [event.seq for event in running_page.events] == [1]


# ---------------------------------------------------------------------------
# Store guard/defensive branches (changed-lines coverage, FAR-3134)
# ---------------------------------------------------------------------------


async def test_append_batch_with_no_events_is_a_noop(store: RunEventStore) -> None:
    """An empty batch must not open a transaction or insert anything."""
    await store.append_batch([])
    run_id = uuid.uuid4()
    assert not (await store.read_since(run_id, 0)).events


async def test_read_since_filters_by_event_type(store: RunEventStore) -> None:
    """A non-empty ``event_types`` narrows the returned rows via the IN filter."""
    run_id = uuid.uuid4()
    await store.append_batch(
        [
            RunEvent(seq=1, event_type="node_started", run_id=run_id, payload={"node_id": "n1"}),
            RunEvent(seq=2, event_type="node_completed", run_id=run_id, payload={"node_id": "n1"}),
        ]
    )

    page = await store.read_since(run_id, 0, event_types=["node_completed"])

    assert [event.seq for event in page.events] == [2]
    assert not page.cursor_expired


async def test_read_since_filters_by_node_id(store: RunEventStore) -> None:
    """A ``node_id`` filter reads the JSON payload path and returns only matches."""
    run_id = uuid.uuid4()
    await store.append_batch(
        [
            RunEvent(seq=1, event_type="node_started", run_id=run_id, payload={"node_id": "n1"}),
            RunEvent(seq=2, event_type="node_started", run_id=run_id, payload={"node_id": "n2"}),
        ]
    )

    page = await store.read_since(run_id, 0, node_id="n2")

    assert [event.seq for event in page.events] == [2]


# ---------------------------------------------------------------------------
# Retention sweep paging + the run-purge callsite (FAR-3134)
# ---------------------------------------------------------------------------


async def test_purge_expired_run_events_returns_zero_on_empty_table(engine: AsyncEngine) -> None:
    """An empty sweep takes the ``if not ids`` exit, not the batch-size exit."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        deleted = await purge_expired_run_events(session)

    assert deleted == 0


async def test_purge_expired_run_events_pages_until_the_table_is_empty(engine: AsyncEngine) -> None:
    """A full batch (len == batch_size) loops again instead of stopping early."""
    old = datetime.now(UTC) - timedelta(days=RUN_EVENT_RETENTION_DAYS + 1)
    run_id = await _insert_run(engine, status="complete", created_at=old)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        session.add_all(
            [
                RunEventRecord(run_id=run_id, seq=1, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
                RunEventRecord(run_id=run_id, seq=2, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
            ]
        )

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        deleted = await purge_expired_run_events(session, batch_size=1)

    assert deleted == 2
    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        assert await purge_expired_run_events(session) == 0


async def test_batch_delete_old_terminal_runs_sweeps_events_and_swallows_a_purge_failure(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run purge always reaches the event sweep; a sweep failure is logged, not raised."""
    old = datetime.now(UTC) - timedelta(days=200)
    run_id = await _insert_run(engine, status="complete", created_at=old)

    async def _boom(_session: object) -> int:
        raise RuntimeError("event sweep down")

    monkeypatch.setattr("farna.db.crud.run_events.purge_expired_run_events", _boom)

    with caplog.at_level("ERROR", logger="farna.db.crud.run"):
        async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
            deleted = await batch_delete_old_terminal_runs(session, max_age_days=90)

    assert deleted == 1
    assert any("run_retention.event_purge_failed" in record.message for record in caplog.records)

    # The terminal run itself was deleted before the (failed) sweep.
    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        assert await session.get(Run, run_id) is None
