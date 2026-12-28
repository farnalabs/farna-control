"""Unit tests for the run WebSocket forwarder (FAR-3134).

Covers ``_sanitize_event`` (read-side sanitisation, FAR-163),
``_consume_run_ws_token`` (Redis single-use token), ``_forward_run_events``
(durable replay + live forwarding + cursor expiry), and ``run_websocket`` (the
full handler including auth, DB load, and terminal runs).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import WebSocketDisconnect
from starlette.websockets import WebSocketState

from farna.api.routes.run_ws import (
    _consume_run_ws_token,
    _drain_durable,
    _forward_run_events,
    _load_run_with_rls,
    _read_run_status,
    _replay_durable,
    _sanitize_event,
    run_websocket,
)
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.pipeline_engine.event_store import ReplayPage, RunEvent

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(payload: dict | None = None, seq: int = 1, event_type: str = "node_started") -> RunEvent:
    return RunEvent(seq=seq, event_type=event_type, run_id=uuid.uuid4(), payload=payload or {})


class _FakeWebSocket:
    """Minimal async stub for FastAPI WebSocket."""

    def __init__(self) -> None:
        self.client_state: WebSocketState = WebSocketState.CONNECTING
        self.sent: list[dict] = []
        self.close_code: int | None = None

    async def accept(self) -> None:
        self.client_state = WebSocketState.CONNECTED

    async def receive_json(self) -> dict:
        return {}

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.close_code = code
        self.client_state = WebSocketState.DISCONNECTED


class _FakeStore:
    """Stand-in for RunEventStore that serves canned replay pages in order."""

    def __init__(self, pages: list[ReplayPage] | None = None) -> None:
        self._pages = list(pages or [])
        self.requested: list[int] = []

    async def read_since(self, run_id: uuid.UUID, since_seq: int, *, limit: int | None = None, event_types=None, node_id=None) -> ReplayPage:
        self.requested.append(since_seq)
        if self._pages:
            return self._pages.pop(0)
        return ReplayPage(events=[], cursor_expired=False, oldest_seq=None, has_more=False)


class _FakeBroker:
    """Stub local broker exposing only live fan-out."""

    def __init__(self, live_items: list[RunEvent | None] | None = None) -> None:
        self._queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        for item in live_items or []:
            self._queue.put_nowait(item)
        self.unsubscribed = False

    def subscribe(self) -> asyncio.Queue:
        return self._queue

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.unsubscribed = True


class _FakeRun:
    def __init__(self, status: str = "running") -> None:
        self.status = status


def _ws_payload() -> dict:
    return {
        "sub": "u",
        "org_id": str(uuid.uuid4()),
        "account_id": str(uuid.uuid4()),
        "org_role": "admin",
    }


def _page(events: list[RunEvent], *, expired: bool = False, oldest: int | None = None, has_more: bool = False) -> ReplayPage:
    return ReplayPage(events=events, cursor_expired=expired, oldest_seq=oldest, has_more=has_more)


async def _no_status() -> str | None:
    return "running"


# ---------------------------------------------------------------------------
# _sanitize_event (FAR-163)
# ---------------------------------------------------------------------------


def test_sanitize_event_redacts_db_url_from_detail():
    data = _sanitize_event(_event({"error": "RuntimeError", "detail": "postgresql://user:pass@host:5432/farna_control"}))
    assert "supersecret" not in data["payload"]["detail"]
    assert "<redacted>" in data["payload"]["detail"]


def test_sanitize_event_redacts_bearer_token_from_error():
    data = _sanitize_event(_event({"error": "RuntimeError", "detail": "Bearer tok1234567890 failed"}))
    assert "tok1234567890" not in data["payload"]["detail"]
    assert "<redacted>" in data["payload"]["detail"]


def test_sanitize_event_redacts_stall_reason():
    data = _sanitize_event(_event({"node_id": "node-a", "stall_reason": "stalled with Bearer tok1234567890"}))
    assert "tok1234567890" not in data["payload"]["stall_reason"]
    assert "<redacted>" in data["payload"]["stall_reason"]


def test_sanitize_event_passes_non_error_payload_through_unchanged():
    payload = {"node_id": "node-a", "output": {"status": "completed", "summary": "all good"}}
    data = _sanitize_event(_event(payload))
    assert data["payload"] == payload


def test_sanitize_event_does_not_mutate_the_original_event():
    payload = {"error": "RuntimeError", "detail": "Bearer tok1234567890"}
    event = _event(payload)
    _sanitize_event(event)
    assert event.payload["detail"] == "Bearer tok1234567890"


def test_sanitize_event_non_string_detail_passes_through():
    payload = {"error": "RuntimeError", "detail": 42, "stall_reason": ["nested", "list"]}
    data = _sanitize_event(_event(payload))
    assert data["payload"]["detail"] == 42
    assert data["payload"]["stall_reason"] == ["nested", "list"]


def test_sanitize_event_no_payload():
    data = _sanitize_event(_event({}))
    assert not data["payload"]


def test_sanitize_event_payload_not_dict():
    event = RunEvent(seq=1, event_type="run_failed", run_id=uuid.uuid4(), payload="not-a-dict")  # type: ignore[arg-type]
    data = _sanitize_event(event)
    assert data["payload"] == "not-a-dict"


def test_sanitize_event_missing_scrub_keys():
    payload = {"output": "all good", "node_id": "n1"}
    data = _sanitize_event(_event(payload))
    assert data["payload"] == payload


# ---------------------------------------------------------------------------
# _consume_run_ws_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consume_token_success():
    fake_redis = AsyncMock()
    payload = _ws_payload()
    with (
        patch("farna.api.routes.run_ws.Redis") as mock_redis_cls,
        patch(
            "farna.api.routes.run_ws.consume_ws_token",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_consume,
    ):
        mock_redis_cls.from_url.return_value = fake_redis
        result = await _consume_run_ws_token("redis://x", "tok123")
    assert result == payload
    mock_consume.assert_awaited_once_with(fake_redis, "tok123")
    fake_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_consume_token_expired():
    from farna.auth.ws_token import WsTokenExpiredError

    fake_redis = AsyncMock()
    with (
        patch("farna.api.routes.run_ws.Redis") as mock_redis_cls,
        patch(
            "farna.api.routes.run_ws.consume_ws_token",
            new_callable=AsyncMock,
            side_effect=WsTokenExpiredError(),
        ),
    ):
        mock_redis_cls.from_url.return_value = fake_redis
        result = await _consume_run_ws_token("redis://x", "tok123")
    assert result is None
    fake_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_consume_token_generic_exception():
    fake_redis = AsyncMock()
    with (
        patch("farna.api.routes.run_ws.Redis") as mock_redis_cls,
        patch(
            "farna.api.routes.run_ws.consume_ws_token",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
    ):
        mock_redis_cls.from_url.return_value = fake_redis
        result = await _consume_run_ws_token("redis://x", "tok123")
    assert result is None
    fake_redis.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# _forward_run_events — durable replay + live forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forward_replays_durable_then_live_then_terminal():
    ev1 = _event({"node": "a"}, seq=1)
    ev2 = _event({"node": "b"}, seq=2)
    live = _event({"node": "c"}, seq=3, event_type="node_completed")
    store = _FakeStore([_page([ev1, ev2])])
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(live)
    queue.put_nowait(None)
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, queue, uuid.uuid4(), 0, "running", _no_status)

    assert [frame.get("payload", {}).get("node") for frame in ws.sent[:3]] == ["a", "b", "c"]
    assert ws.sent[3]["status"] == "terminal"


@pytest.mark.asyncio
async def test_forward_deduplicates_a_live_event_already_replayed():
    ev1 = _event({"node": "a"}, seq=1)
    store = _FakeStore([_page([ev1])])
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(_event({"node": "a"}, seq=1))  # duplicate of the replayed seq
    queue.put_nowait(_event({"node": "b"}, seq=2))
    queue.put_nowait(None)
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, queue, uuid.uuid4(), 0, "running", _no_status)

    nodes = [frame.get("payload", {}).get("node") for frame in ws.sent if "payload" in frame]
    assert nodes == ["a", "b"]


@pytest.mark.asyncio
async def test_forward_expired_cursor_signals_before_replaying():
    store = _FakeStore([_page([_event({"node": "a"}, seq=5)], expired=True, oldest=5)])
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(None)
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, queue, uuid.uuid4(), 3, "running", _no_status)

    assert ws.sent[0]["status"] == "cursor_expired"
    assert ws.sent[0]["requested_seq"] == 3
    assert ws.sent[0]["oldest_seq"] == 5
    assert ws.sent[1]["payload"]["node"] == "a"
    assert ws.sent[2]["status"] == "terminal"


@pytest.mark.asyncio
async def test_forward_terminal_event_ends_the_stream():
    completed = _event({}, seq=4, event_type="run_completed")
    store = _FakeStore([_page([completed])])
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, queue, uuid.uuid4(), 0, "running", _no_status)

    assert ws.sent[0]["type"] == "run_completed"
    assert ws.sent[1]["status"] == "terminal"


@pytest.mark.asyncio
async def test_forward_terminal_run_replays_before_terminal_frame():
    """A run already terminal at connect still replays the missed events."""
    store = _FakeStore([_page([_event({"node": "a"}, seq=1)])])
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, None, uuid.uuid4(), 0, "complete", _no_status)

    assert ws.sent[0]["payload"]["node"] == "a"
    assert ws.sent[1]["status"] == "terminal"
    assert ws.sent[1]["run_status"] == "complete"


@pytest.mark.asyncio
async def test_forward_polls_until_status_terminal(monkeypatch: pytest.MonkeyPatch):
    """A run without a local broker ends via the cross-instance status poll."""
    monkeypatch.setattr("farna.api.routes.run_ws._POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr("farna.api.routes.run_ws._STATUS_POLL_EVERY", 1)
    store = _FakeStore([])
    ws = _FakeWebSocket()
    statuses = iter(["running", "complete"])

    async def _status() -> str | None:
        return next(statuses)

    await _forward_run_events(ws, store, None, uuid.uuid4(), 0, "running", _status)

    assert ws.sent[-1]["status"] == "terminal"
    assert ws.sent[-1]["run_status"] == "complete"


@pytest.mark.asyncio
async def test_forward_local_broker_close_drains_durable_first():
    store = _FakeStore([_page([]), _page([_event({"node": "late"}, seq=7)])])
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(None)
    ws = _FakeWebSocket()

    await _forward_run_events(ws, store, queue, uuid.uuid4(), 6, "running", _no_status)

    assert ws.sent[0]["payload"]["node"] == "late"
    assert ws.sent[1]["status"] == "terminal"


@pytest.mark.asyncio
async def test_forward_disconnect_during_replay():
    class _DisconnectOnReplay(_FakeStore):
        async def read_since(self, run_id, since_seq, *, limit=None, event_types=None, node_id=None):
            self.requested.append(since_seq)
            return _page([_event({"node": "a"}, seq=1)])

    ws = _FakeWebSocket()
    original_send = ws.send_json

    async def _send_then_disconnect(data: dict) -> None:
        await original_send(data)
        raise WebSocketDisconnect

    ws.send_json = _send_then_disconnect  # type: ignore[method-assign]
    await _forward_run_events(ws, _DisconnectOnReplay(), None, uuid.uuid4(), 0, "running", _no_status)
    assert len(ws.sent) == 1


@pytest.mark.asyncio
async def test_forward_disconnect_during_send():
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(_event({"x": 1}))
    ws = _FakeWebSocket()
    call_n = 0

    async def _send_that_disconnects(data: dict) -> None:
        nonlocal call_n
        call_n += 1
        raise WebSocketDisconnect

    ws.send_json = _send_that_disconnects  # type: ignore[method-assign]
    await _forward_run_events(ws, _FakeStore([]), queue, uuid.uuid4(), 0, "running", _no_status)
    assert call_n == 1


@pytest.mark.asyncio
async def test_forward_exception_during_queue_get():
    queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
    queue.put_nowait(_event({"x": 1}))
    ws = _FakeWebSocket()
    call_n = 0
    original_get = queue.get

    async def _get_that_raises():
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            return await original_get()
        raise RuntimeError("queue broken")

    queue.get = _get_that_raises  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="queue broken"):
        await _forward_run_events(ws, _FakeStore([]), queue, uuid.uuid4(), 0, "running", _no_status)


# ---------------------------------------------------------------------------
# run_websocket — auth branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_no_token_closes_4001():
    ws = _FakeWebSocket()
    await run_websocket(ws, uuid.uuid4())
    assert ws.close_code == 4001


@pytest.mark.asyncio
async def test_ws_expired_token_closes_4001():
    ws = _FakeWebSocket()
    with patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=None):
        await run_websocket(ws, uuid.uuid4(), token="bad")
    assert ws.close_code == 4001


@pytest.mark.asyncio
async def test_ws_negative_seq_closes_4001():
    ws = _FakeWebSocket()
    with patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()):
        await run_websocket(ws, uuid.uuid4(), since_event_seq=-1, token="tok")
    assert ws.close_code == 4001


# ---------------------------------------------------------------------------
# run_websocket — DB error branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_programming_error_sends_migration_msg():
    from sqlalchemy.exc import ProgrammingError

    ws = _FakeWebSocket()
    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch(
            "farna.api.routes.run_ws._load_run_with_rls",
            new_callable=AsyncMock,
            side_effect=ProgrammingError("no table", None, None),
        ),
    ):
        await run_websocket(ws, uuid.uuid4(), token="tok")
    assert ws.close_code == 1011
    assert ws.sent[0]["error"] == "migration_required"


@pytest.mark.asyncio
async def test_ws_sqlalchemy_error_sends_db_unavailable():
    from sqlalchemy.exc import SQLAlchemyError

    ws = _FakeWebSocket()
    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch(
            "farna.api.routes.run_ws._load_run_with_rls",
            new_callable=AsyncMock,
            side_effect=SQLAlchemyError("down"),
        ),
    ):
        await run_websocket(ws, uuid.uuid4(), token="tok")
    assert ws.close_code == 1011
    assert ws.sent[0]["error"] == "database_unavailable"


@pytest.mark.asyncio
async def test_ws_session_contract_error_sends_specific_frame():
    from sqlalchemy.exc import InvalidRequestError

    from farna.api.db_error_handling import MSG_SESSION_CONTRACT

    ws = _FakeWebSocket()
    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch(
            "farna.api.routes.run_ws._load_run_with_rls",
            new_callable=AsyncMock,
            side_effect=InvalidRequestError("Autobegin is disabled on this Session"),
        ),
    ):
        await run_websocket(ws, uuid.uuid4(), token="tok")
    assert ws.close_code == 1011
    assert ws.sent[0]["error"] == "session_contract_error"
    assert ws.sent[0]["detail"] == MSG_SESSION_CONTRACT


@pytest.mark.asyncio
async def test_ws_generic_exception_sends_internal_error():
    ws = _FakeWebSocket()
    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch(
            "farna.api.routes.run_ws._load_run_with_rls",
            new_callable=AsyncMock,
            side_effect=RuntimeError("surprise"),
        ),
    ):
        await run_websocket(ws, uuid.uuid4(), token="tok")
    assert ws.close_code == 1011
    assert ws.sent[0]["error"] == "server_error"


# ---------------------------------------------------------------------------
# run_websocket — run-not-found, terminal replay, happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_run_not_found_closes_4004():
    ws = _FakeWebSocket()
    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=None),
    ):
        await run_websocket(ws, uuid.uuid4(), token="tok")
    assert ws.close_code == 4004
    assert ws.sent[0]["error"] == "run_not_found"


@pytest.mark.asyncio
async def test_ws_terminal_run_replays_events_then_sends_terminal():
    """FAR-3134: a terminal run replays its stored events before closing."""
    ws = _FakeWebSocket()
    run_id = uuid.uuid4()
    store = _FakeStore([_page([_event({"node": "a"}, seq=2)])])

    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=_FakeRun("complete")),
        patch("farna.api.routes.run_ws.RunEventStore", return_value=store),
    ):
        await run_websocket(ws, run_id, since_event_seq=1, token="tok")

    assert ws.sent[0]["payload"]["node"] == "a"
    assert ws.sent[1]["status"] == "terminal"
    assert ws.sent[1]["run_status"] == "complete"
    assert ws.close_code == 1000
    assert store.requested == [1]


@pytest.mark.asyncio
async def test_ws_happy_path_subscribes_and_forwards():
    ws = _FakeWebSocket()
    run_id = uuid.uuid4()
    ev = _event({"step": "ok"}, seq=5, event_type="node_completed")
    store = _FakeStore([_page([ev])])
    fake_broker = _FakeBroker([None])

    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=_FakeRun("running")),
        patch("farna.api.routes.run_ws.RunEventStore", return_value=store),
        patch("farna.api.routes.run_ws.get_registry") as mock_get_reg,
    ):
        mock_reg = MagicMock()
        mock_reg.get_or_create.return_value = fake_broker
        mock_get_reg.return_value = mock_reg
        await run_websocket(ws, run_id, since_event_seq=3, token="tok")

    mock_reg.get_or_create.assert_called_once_with(run_id)
    assert fake_broker.unsubscribed
    assert ws.sent[0]["payload"]["step"] == "ok"
    assert ws.sent[1]["status"] == "terminal"
    assert ws.close_code == 1000  # explicit normal close


@pytest.mark.asyncio
async def test_ws_large_since_event_seq_is_not_clamped():
    """A durable cursor above the old 100-event ring size is legitimate."""
    ws = _FakeWebSocket()
    store = _FakeStore([])
    fake_broker = _FakeBroker([None])

    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=_FakeRun("running")),
        patch("farna.api.routes.run_ws.RunEventStore", return_value=store),
        patch("farna.api.routes.run_ws.get_registry") as mock_get_reg,
    ):
        mock_reg = MagicMock()
        mock_reg.get_or_create.return_value = fake_broker
        mock_get_reg.return_value = mock_reg
        await run_websocket(ws, uuid.uuid4(), since_event_seq=99999, token="tok")

    assert store.requested[0] == 99999
    assert ws.sent[0]["status"] == "terminal"


@pytest.mark.asyncio
async def test_ws_default_since_event_seq_zero():
    ws = _FakeWebSocket()
    store = _FakeStore([_page([_event({"step": "ok"}, seq=1)])])
    fake_broker = _FakeBroker([None])

    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=_ws_payload()),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=_FakeRun("running")),
        patch("farna.api.routes.run_ws.RunEventStore", return_value=store),
        patch("farna.api.routes.run_ws.get_registry") as mock_get_reg,
    ):
        mock_reg = MagicMock()
        mock_reg.get_or_create.return_value = fake_broker
        mock_get_reg.return_value = mock_reg
        await run_websocket(ws, uuid.uuid4(), token="tok")

    assert store.requested[0] == 0
    assert ws.sent[0]["payload"]["step"] == "ok"


# ---------------------------------------------------------------------------
# Session-scoped helpers: run load and status reads
# ---------------------------------------------------------------------------


class _BeginCM:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _StatusDialect:
    name = "sqlite"


class _StatusBind:
    dialect = _StatusDialect()


class _StatusSession:
    def __init__(self, status: str | None) -> None:
        self.status = status
        self.info: dict[str, object] = {}

    def in_transaction(self) -> bool:
        return True

    def get_bind(self) -> object:
        return _StatusBind()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> _BeginCM:
        return _BeginCM()

    async def scalar(self, stmt: object) -> str | None:
        return self.status


class _StatusFactory:
    def __init__(self, session: _StatusSession) -> None:
        self.session = session
        self.calls = 0

    def __call__(self) -> _StatusSession:
        self.calls += 1
        return self.session


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="u",
        organisation_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        org_role="admin",
    )


@pytest.mark.asyncio
async def test_load_run_with_rls_scopes_the_session_and_returns_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = _principal()
    run = _FakeRun("running")
    session = _StatusSession("running")
    factory = _StatusFactory(session)
    scope = AsyncMock(return_value=run)
    rls = AsyncMock()
    user_rls = AsyncMock()
    apply_scope = AsyncMock()
    monkeypatch.setattr("farna.api.routes.run_ws.set_rls_org", rls)
    monkeypatch.setattr("farna.api.routes.run_ws.set_rls_user_context", user_rls)
    monkeypatch.setattr("farna.api.routes.run_ws.apply_principal_credential_scope", apply_scope)
    monkeypatch.setattr("farna.api.routes.run_ws.load_run_in_scope", scope)

    result = await _load_run_with_rls(factory, principal, uuid.uuid4())  # type: ignore[arg-type]

    assert result is run
    assert factory.calls == 1
    assert rls.await_args.args == (session, principal.organisation_id)
    assert user_rls.await_args.args == (session, principal.account_id, "admin")
    assert apply_scope.await_args.args == (session, principal)
    assert scope.await_args.args[0] is session
    assert scope.await_args.args[1] is principal


@pytest.mark.asyncio
async def test_read_run_status_without_an_org_returns_none_without_a_session() -> None:
    session = _StatusSession("complete")
    factory = _StatusFactory(session)

    principal = _principal()
    principal = AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=None,
        account_id=principal.account_id,
        org_role=principal.org_role,
    )

    result = await _read_run_status(factory, principal, uuid.uuid4())  # type: ignore[arg-type]

    assert result is None
    assert factory.calls == 0


@pytest.mark.asyncio
async def test_read_run_status_scopes_the_session_and_returns_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _StatusSession("complete")
    factory = _StatusFactory(session)
    rls = AsyncMock()
    user_rls = AsyncMock()
    apply_scope = AsyncMock()
    monkeypatch.setattr("farna.api.routes.run_ws.set_rls_org", rls)
    monkeypatch.setattr("farna.api.routes.run_ws.set_rls_user_context", user_rls)
    monkeypatch.setattr("farna.api.routes.run_ws.apply_principal_credential_scope", apply_scope)
    run_id = uuid.uuid4()
    principal = _principal()

    result = await _read_run_status(factory, principal, run_id)  # type: ignore[arg-type]

    assert result == "complete"
    assert rls.await_args.args == (session, principal.organisation_id)
    assert user_rls.await_args.args == (session, principal.account_id, "admin")
    assert apply_scope.await_args.args == (session, principal)


# ---------------------------------------------------------------------------
# Durable replay pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_durable_reads_a_second_page_when_has_more() -> None:
    ev1 = _event({"node": "a"}, seq=1)
    ev2 = _event({"node": "b"}, seq=2)
    store = _FakeStore([_page([ev1], has_more=True), _page([ev2], has_more=False)])
    ws = _FakeWebSocket()

    last_seq, saw_terminal = await _replay_durable(ws, store, uuid.uuid4(), 0)

    assert (last_seq, saw_terminal) == (2, False)
    assert store.requested == [0, 1]
    assert [frame["seq"] for frame in ws.sent] == [1, 2]


@pytest.mark.asyncio
async def test_drain_durable_reads_a_second_page_when_has_more() -> None:
    ev1 = _event({"node": "a"}, seq=1)
    ev2 = _event({"node": "b"}, seq=2)
    store = _FakeStore([_page([ev1], has_more=True), _page([ev2], has_more=False)])
    ws = _FakeWebSocket()

    last_seq, saw_terminal = await _drain_durable(ws, store, uuid.uuid4(), 0)

    assert (last_seq, saw_terminal) == (2, False)
    assert store.requested == [0, 1]
    assert [frame["seq"] for frame in ws.sent] == [1, 2]


@pytest.mark.asyncio
async def test_route_status_poll_ends_the_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route's status closure runs when no live broker ever closes."""
    monkeypatch.setattr("farna.api.routes.run_ws._POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr("farna.api.routes.run_ws._STATUS_POLL_EVERY", 1)
    ws = _FakeWebSocket()
    run_id = uuid.uuid4()
    payload = _ws_payload()
    store = _FakeStore([])
    fake_broker = _FakeBroker([])
    read_status = AsyncMock(return_value="complete")

    with (
        patch("farna.api.routes.run_ws._consume_run_ws_token", new_callable=AsyncMock, return_value=payload),
        patch("farna.api.routes.run_ws._load_run_with_rls", new_callable=AsyncMock, return_value=_FakeRun("running")),
        patch("farna.api.routes.run_ws.RunEventStore", return_value=store),
        patch("farna.api.routes.run_ws._read_run_status", read_status),
        patch("farna.api.routes.run_ws.get_registry") as mock_get_reg,
    ):
        mock_reg = MagicMock()
        mock_reg.get_or_create.return_value = fake_broker
        mock_get_reg.return_value = mock_reg
        await run_websocket(ws, run_id, token="tok")

    assert read_status.await_args.args[1].organisation_id == uuid.UUID(payload["org_id"])
    assert read_status.await_args.args[2] == run_id
    assert ws.sent[-1] == {"status": "terminal", "run_status": "complete", "run_id": str(run_id)}
    assert ws.close_code == 1000
