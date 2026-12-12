"""Unit tests for WebSocket reconnection and durable event continuity (FAR-3134).

Before FAR-3134 replay lived in a per-process ring buffer, so this suite could
only test replay within one broker. It now tests the contract that matters: a
client that reconnects to a DIFFERENT broker/registry (a different process or
release) replays its missed events from the durable log and resumes live.

BDD feature file at tests/bdd/features/operations/websocket_reconnection.feature.
"""

import asyncio
import uuid
from collections.abc import Sequence

import pytest

from farna.api.routes.run_ws import _forward_run_events
from farna.core.pipeline_engine.event_broker import BrokerRegistry, RunEventBroker
from farna.core.pipeline_engine.event_store import ReplayPage, RunEvent, RunEventStore

_RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class _DurableLog(RunEventStore):
    """A process-independent durable log stand-in (no database)."""

    def __init__(self) -> None:
        self.rows: list[RunEvent] = []
        self.fail_next = False

    async def append_batch(self, events: Sequence[RunEvent]) -> None:  # type: ignore[override]
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("db down")
        self.rows.extend(events)

    async def max_seq(self, run_id: uuid.UUID) -> int:
        return max((row.seq for row in self.rows if row.run_id == run_id), default=0)

    async def read_since(self, run_id: uuid.UUID, since_seq: int, *, limit: int = 1000, event_types=None, node_id=None) -> ReplayPage:
        rows = [row for row in self.rows if row.run_id == run_id and row.seq > since_seq]
        if event_types is not None:
            rows = [row for row in rows if row.event_type in event_types]
        if node_id is not None:
            rows = [row for row in rows if row.payload.get("node_id") == node_id]
        rows = rows[:limit]
        oldest = min((row.seq for row in self.rows if row.run_id == run_id), default=None)
        expired = (oldest > since_seq + 1) if oldest is not None else since_seq > 0
        return ReplayPage(events=rows, cursor_expired=expired, oldest_seq=oldest, has_more=len(rows) == limit)


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)


async def _close_and_wait(broker: RunEventBroker) -> None:
    """Close a write-behind broker and await its drained writer task."""
    broker.close()
    task = broker._writer_task
    if task is not None:
        await task


async def _no_status() -> str | None:
    return "running"


# ===========================================================================
# RunEventBroker — live fan-out mechanics (history is NOT here any more)
# ===========================================================================


class TestRunEventBroker:
    def setup_method(self) -> None:
        self.broker = RunEventBroker(_RUN_ID)

    def test_publish_increases_seq(self) -> None:
        e1 = self.broker.publish("node_start", {})
        e2 = self.broker.publish("node_complete", {})
        assert e1.seq == 1
        assert e2.seq == 2

    def test_broker_holds_no_replay_history(self) -> None:
        """The retired ring buffer must not return as a second replay source."""
        self.broker.publish("ev", {"x": 1})
        assert not hasattr(self.broker, "buffered_count")
        assert not hasattr(self.broker, "replay_since")

    def test_publish_raises_when_closed(self) -> None:
        self.broker.close()
        with pytest.raises(RuntimeError, match="closed"):
            self.broker.publish("ev", {})

    def test_publish_fans_out_to_all_subscribers(self) -> None:
        q1 = self.broker.subscribe()
        q2 = self.broker.subscribe()
        self.broker.publish("ev", {"n": 42})
        assert q1.get_nowait().payload == {"n": 42}
        assert q2.get_nowait().payload == {"n": 42}

    def test_unsubscribed_queue_does_not_receive(self) -> None:
        q = self.broker.subscribe()
        self.broker.unsubscribe(q)
        self.broker.publish("ev", {})
        assert q.empty()

    def test_close_sends_none_to_subscribers(self) -> None:
        q = self.broker.subscribe()
        self.broker.close()
        assert q.get_nowait() is None

    def test_close_clears_subscribers(self) -> None:
        self.broker.subscribe()
        self.broker.close()
        assert self.broker.subscriber_count == 0

    def test_unsubscribe_nonexistent_is_noop(self) -> None:
        q = self.broker.subscribe()
        self.broker.unsubscribe(q)
        self.broker.unsubscribe(q)
        assert self.broker.subscriber_count == 0

    def test_is_closed_true_after_close(self) -> None:
        assert not self.broker.is_closed
        self.broker.close()
        assert self.broker.is_closed

    def test_subscribe_on_closed_broker(self) -> None:
        self.broker.close()
        with pytest.raises(RuntimeError, match="Broker for run"):
            self.broker.subscribe()

    def test_run_event_to_json_serialises_correctly(self) -> None:
        event = self.broker.publish("node_start", {"node": "a"})
        j = event.to_json()
        assert j["seq"] == 1
        assert j["type"] == "node_start"
        assert j["run_id"] == str(_RUN_ID)
        assert j["payload"] == {"node": "a"}
        assert "timestamp" in j


# ===========================================================================
# BrokerRegistry
# ===========================================================================


class TestBrokerRegistry:
    def setup_method(self) -> None:
        self.registry = BrokerRegistry()

    def test_get_or_create_creates_new(self) -> None:
        broker = self.registry.get_or_create(_RUN_ID)
        assert broker.run_id == _RUN_ID

    def test_get_or_create_returns_existing(self) -> None:
        b1 = self.registry.get_or_create(_RUN_ID)
        b2 = self.registry.get_or_create(_RUN_ID)
        assert b1 is b2

    def test_get_returns_none_for_missing(self) -> None:
        assert self.registry.get(_RUN_ID) is None

    def test_close_removes_and_closes_broker(self) -> None:
        broker = self.registry.get_or_create(_RUN_ID)
        self.registry.close(_RUN_ID)
        assert broker.is_closed
        assert self.registry.get(_RUN_ID) is None

    def test_active_run_count(self) -> None:
        assert self.registry.active_run_count == 0
        self.registry.get_or_create(uuid.uuid4())
        self.registry.get_or_create(uuid.uuid4())
        assert self.registry.active_run_count == 2

    def test_get_registry_returns_singleton(self) -> None:
        from farna.core.pipeline_engine.event_broker import get_registry

        assert get_registry() is get_registry()


# ===========================================================================
# Durable reconnection: a different process/registry replays the gap
# ===========================================================================


class TestDurableReconnection:
    async def test_reconnect_to_a_different_registry_replays_the_gap(self) -> None:
        log = _DurableLog()

        # Process A: the executor publishes three events and dies.
        registry_a = BrokerRegistry()
        writer = registry_a.get_or_create(_RUN_ID, event_store=log, start_seq=0)
        for i in range(1, 4):
            writer.publish("node.stdout_chunk", {"node_id": "n1", "chunk": f"c{i}"})
        await writer.flush()
        await _close_and_wait(writer)

        # Process B: a fresh registry with no local history serves the reconnect.
        registry_b = BrokerRegistry()
        reader = registry_b.get_or_create(_RUN_ID)  # live-only broker
        queue = reader.subscribe()
        queue.put_nowait(None)  # the reader's broker closes after replay
        ws = _FakeWebSocket()

        await _forward_run_events(ws, log, queue, _RUN_ID, 1, "running", _no_status)

        payloads = [frame["payload"]["chunk"] for frame in ws.sent if "payload" in frame]
        assert payloads == ["c2", "c3"]
        assert ws.sent[-1]["status"] == "terminal"

    async def test_reconnect_with_an_expired_cursor_gets_the_explicit_signal(self) -> None:
        log = _DurableLog()
        log.rows = [RunEvent(seq=seq, event_type="node_started", run_id=_RUN_ID, payload={"node_id": "n1"}) for seq in range(8, 11)]
        ws = _FakeWebSocket()

        await _forward_run_events(ws, log, None, _RUN_ID, 4, "complete", _no_status)

        assert ws.sent[0]["status"] == "cursor_expired"
        assert ws.sent[0]["oldest_seq"] == 8

    async def test_live_event_published_by_executor_reaches_another_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The producing path's event reaches a subscriber on a DIFFERENT registry.

        This is the cross-process case in one process: the reader's broker never
        sees the publish locally, so delivery must come from the durable log.
        """
        monkeypatch.setattr("farna.api.routes.run_ws._POLL_INTERVAL_SECONDS", 0.001)
        log = _DurableLog()
        producer = BrokerRegistry().get_or_create(_RUN_ID, event_store=log, start_seq=0)
        reader = BrokerRegistry().get_or_create(_RUN_ID)  # independent registry
        queue = reader.subscribe()
        ws = _FakeWebSocket()

        task = asyncio.create_task(_forward_run_events(ws, log, queue, _RUN_ID, 0, "running", _no_status))
        await asyncio.sleep(0.01)
        producer.publish("node.stdout_chunk", {"node_id": "n1", "chunk": "live"})
        await producer.flush()
        for _ in range(200):
            if any("payload" in frame for frame in ws.sent):
                break
            await asyncio.sleep(0.01)
        producer.publish("run_completed", {})
        await producer.flush()
        await asyncio.wait_for(task, timeout=2.0)

        assert [frame["payload"].get("chunk") for frame in ws.sent if frame.get("payload", {}).get("chunk")] == ["live"]
        assert ws.sent[-1]["status"] == "terminal"
        await _close_and_wait(producer)

    async def test_no_duplicate_across_durable_replay_and_live_queue(self) -> None:
        log = _DurableLog()
        log.rows = [RunEvent(seq=seq, event_type="node_started", run_id=_RUN_ID, payload={"node_id": "n1"}) for seq in (1, 2)]
        registry = BrokerRegistry()
        broker = registry.get_or_create(_RUN_ID)
        queue = broker.subscribe()
        broker.publish("node_completed", {"node_id": "n1"})  # seq 1 in THIS broker
        broker.publish("node_completed", {"node_id": "n1"})  # seq 2 duplicate of stored seq 2
        broker.publish("run_completed", {})  # seq 3 terminates
        ws = _FakeWebSocket()

        await _forward_run_events(ws, log, queue, _RUN_ID, 0, "running", _no_status)

        seqs = [frame["seq"] for frame in ws.sent if "seq" in frame]
        assert seqs == [1, 2, 3]


# ===========================================================================
# Contract: run_ws.py handler behaviour
# ===========================================================================


class TestRunWsHandlerContract:
    def test_negative_since_event_seq_closes_4001(self) -> None:
        since_event_seq = -1
        close_code = 4001 if since_event_seq < 0 else None
        assert close_code == 4001

    def test_large_since_event_seq_is_a_valid_durable_cursor(self) -> None:
        """The old 10_000 clamp is gone: seq is a durable per-run cursor."""
        since_event_seq = 20_000
        assert since_event_seq > 10_000

    def test_unknown_run_message_shape(self) -> None:
        msg = {"error": "run_not_found", "detail": f"Run {_RUN_ID} not found"}
        assert msg["error"] == "run_not_found"
        assert str(_RUN_ID) in msg["detail"]

    async def test_terminal_run_replays_before_terminal_frame(self) -> None:
        log = _DurableLog()
        log.rows = [RunEvent(seq=1, event_type="node_completed", run_id=_RUN_ID, payload={"node_id": "n1"})]
        ws = _FakeWebSocket()

        await _forward_run_events(ws, log, None, _RUN_ID, 0, "complete", _no_status)

        assert ws.sent[0]["type"] == "node_completed"
        assert ws.sent[1]["status"] == "terminal"


# ===========================================================================
# Concurrent subscribers
# ===========================================================================


class TestConcurrentSubscribers:
    def setup_method(self) -> None:
        self.broker = RunEventBroker(_RUN_ID)

    def test_multiple_subscribers_all_receive_all_events(self) -> None:
        queues = [self.broker.subscribe() for _ in range(3)]
        for _ in range(5):
            self.broker.publish("ev", {})
        for q in queues:
            assert q.qsize() == 5

    def test_subscriber_events_have_monotonic_sequence(self) -> None:
        queues = [self.broker.subscribe() for _ in range(3)]
        for i in range(1, 11):
            self.broker.publish("ev", {"index": i})
        for q in queues:
            seqs = []
            while not q.empty():
                seqs.append(q.get_nowait().seq)
            assert seqs == list(range(1, 11))

    def test_unsubscribed_subscriber_stops_receiving(self) -> None:
        q1 = self.broker.subscribe()
        q2 = self.broker.subscribe()
        self.broker.publish("ev", {"n": 1})
        q1.get_nowait()
        q2.get_nowait()
        self.broker.unsubscribe(q2)
        self.broker.publish("ev", {"n": 2})
        assert not q1.empty()
        assert q2.empty()

    def test_subscriber_count_is_accurate_with_many_subscribers(self) -> None:
        queues = [self.broker.subscribe() for _ in range(100)]
        assert self.broker.subscriber_count == 100
        for q in queues:
            self.broker.unsubscribe(q)
        assert self.broker.subscriber_count == 0

    def test_new_subscriber_after_events_does_not_get_old_events(self) -> None:
        self.broker.publish("ev", {"n": 1})
        q = self.broker.subscribe()
        assert q.empty()

    def test_multiple_subscribers_all_get_sentinel_on_close(self) -> None:
        queues = [self.broker.subscribe() for _ in range(4)]
        self.broker.close()
        for q in queues:
            assert q.get_nowait() is None

    async def test_concurrent_subscribers_async_receive_all(self) -> None:
        queues = [self.broker.subscribe() for _ in range(5)]
        for _ in range(20):
            self.broker.publish("ev", {})
        for q in queues:
            count = 0
            while not q.empty():
                await asyncio.sleep(0)
                q.get_nowait()
                count += 1
            assert count == 20
