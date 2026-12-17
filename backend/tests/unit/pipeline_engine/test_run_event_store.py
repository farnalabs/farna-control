"""Durable run-event store and broker write-behind (FAR-3134).

These are the executable form of the continuity invariant: a run's events are
replayable from durable storage after the producing process is gone, the cursor
is meaningful across processes, and an expired cursor is an explicit signal.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.pipeline_engine.event_broker import BrokerRegistry, RunEventBroker
from farna.core.pipeline_engine.event_store import RunEvent, RunEventStore
from farna.credential_redaction import REDACTED_VALUE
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


@pytest.fixture
def autobegin_false_store(engine: AsyncEngine) -> RunEventStore:
    """Store on a session factory matching production (``autobegin=False``)."""
    return RunEventStore(async_sessionmaker(engine, expire_on_commit=False, autobegin=False))


async def test_autobegin_false_factory_runs_append_max_seq_and_read_since(autobegin_false_store: RunEventStore) -> None:
    """Regression FAR-3445: the API/executor factories are ``autobegin=False``."""
    run_id = uuid.uuid4()
    await autobegin_false_store.append_batch([_event(run_id, 1), _event(run_id, 2)])

    assert await autobegin_false_store.max_seq(run_id) == 2
    page = await autobegin_false_store.read_since(run_id, 1)

    assert [event.seq for event in page.events] == [2]
    assert not page.cursor_expired


async def test_autobegin_false_factory_max_seq_starts_a_transaction(autobegin_false_store: RunEventStore) -> None:
    """``max_seq`` on an empty run must not raise outside a transaction."""
    run_id = uuid.uuid4()
    await autobegin_false_store.append_batch([_event(run_id, 1)])

    assert await autobegin_false_store.max_seq(run_id) == 1


async def test_autobegin_false_factory_read_since_empty_starts_a_transaction(autobegin_false_store: RunEventStore) -> None:
    """An empty first read still executes SQL, so it needs its own transaction."""
    page = await autobegin_false_store.read_since(uuid.uuid4(), 0)

    assert not page.events
    assert not page.cursor_expired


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
# Store read filters and the empty-batch guard
# ---------------------------------------------------------------------------


async def test_append_empty_batch_does_not_open_a_session() -> None:
    """The writer can hand over an empty batch; it must not touch the database."""

    class _ExplodingFactory:
        def __call__(self) -> None:
            raise AssertionError("append_batch([]) must not open a session")

    store = RunEventStore(cast("async_sessionmaker[AsyncSession]", _ExplodingFactory()))

    await store.append_batch([])


async def test_append_batch_scrubs_credentials_from_payload(store: RunEventStore) -> None:
    """OBS-02: the durable run-event payload is credential-scrubbed at the
    append_batch choke point before the row is inserted."""
    run_id = uuid.uuid4()
    seeded = "ghp_" + ("a" * 40)
    await store.append_batch(
        [
            RunEvent(
                seq=1,
                event_type="node_failed",
                run_id=run_id,
                payload={"error": f"failed with {seeded}", "api_key": "opaque-api-secret"},
            )
        ]
    )
    page = await store.read_since(run_id, 0)
    assert len(page.events) == 1
    payload = page.events[0].payload
    assert seeded not in str(payload)
    assert "opaque-api-secret" not in str(payload)
    assert payload["api_key"] == REDACTED_VALUE


async def test_event_type_filter_narrows_rows(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    await store.append_batch(
        [
            RunEvent(seq=1, event_type="node_started", run_id=run_id, payload={"node_id": "n1"}),
            RunEvent(seq=2, event_type="node.stdout_chunk", run_id=run_id, payload={"node_id": "n1", "chunk": "x"}),
        ]
    )

    page = await store.read_since(run_id, 0, event_types=("node_started",))

    assert [event.seq for event in page.events] == [1]
    assert [event.event_type for event in page.events] == ["node_started"]


async def test_node_id_filter_narrows_rows(store: RunEventStore) -> None:
    run_id = uuid.uuid4()
    await store.append_batch(
        [
            RunEvent(seq=1, event_type="node.stdout_chunk", run_id=run_id, payload={"node_id": "n1", "chunk": "a"}),
            RunEvent(seq=2, event_type="node.stdout_chunk", run_id=run_id, payload={"node_id": "n2", "chunk": "b"}),
        ]
    )

    page = await store.read_since(run_id, 0, node_id="n2")

    assert [event.seq for event in page.events] == [2]
    assert page.events[0].payload["node_id"] == "n2"


async def test_empty_event_type_filter_preserves_cursor_expiry(store: RunEventStore) -> None:
    """An empty filter returns no rows but must not hide an expired cursor."""
    run_id = uuid.uuid4()
    await store.append_batch([_event(run_id, seq) for seq in range(5, 8)])

    page = await store.read_since(run_id, 3, event_types=())

    assert not page.events
    assert page.cursor_expired is True
    assert page.oldest_seq == 5


async def test_purge_expired_run_events_drains_multiple_batches(engine: AsyncEngine, store: RunEventStore) -> None:
    """A full batch continues the loop; the following empty read stops it."""
    old = datetime.now(UTC) - timedelta(days=RUN_EVENT_RETENTION_DAYS + 1)
    terminal_run = await _insert_run(engine, status="complete", created_at=old)
    running_run = await _insert_run(engine, status="running", created_at=old)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        session.add_all(
            [
                RunEventRecord(run_id=terminal_run, seq=1, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
                RunEventRecord(run_id=terminal_run, seq=2, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
                RunEventRecord(run_id=running_run, seq=1, event_type="node_started", payload={}, event_timestamp=old, created_at=old),
            ]
        )

    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        deleted = await purge_expired_run_events(session, batch_size=1)

    assert deleted == 2
    assert not (await store.read_since(terminal_run, 0)).events
    assert [event.seq for event in (await store.read_since(running_run, 0)).events] == [1]


# ---------------------------------------------------------------------------
# Retention wiring: the hourly run purge enforces the event window
# ---------------------------------------------------------------------------


def _empty_run_purge_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=result)
    return session


async def test_batch_delete_terminal_runs_invokes_event_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run-retention sweep is the enforcement point for the event window."""
    session = _empty_run_purge_session()
    purge = AsyncMock(return_value=0)
    monkeypatch.setattr("farna.db.crud.run_events.purge_expired_run_events", purge)

    deleted = await batch_delete_old_terminal_runs(session)

    assert deleted == 0
    purge.assert_awaited_once_with(session)


async def test_batch_delete_terminal_runs_survives_event_purge_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A secondary event-purge failure must not fail or roll back the run purge."""
    session = _empty_run_purge_session()
    monkeypatch.setattr(
        "farna.db.crud.run_events.purge_expired_run_events",
        AsyncMock(side_effect=RuntimeError("db down")),
    )

    with caplog.at_level(logging.ERROR, logger="farna.db.crud.run"):
        deleted = await batch_delete_old_terminal_runs(session)

    assert deleted == 0
    assert any("run_retention.event_purge_failed" in record.message for record in caplog.records)
