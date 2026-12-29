"""Unit tests for observed model-call metadata capture (FAR-3369, EGRESS-02)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
import weakref
from datetime import datetime
from typing import Any

import pytest

from farna.capture.contract import validate_capture_payload
from farna.core import model_call_capture
from farna.core.model_call_capture import (
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    STATUS_SUCCEEDED,
    ModelCallRecorder,
    ModelResponseObserver,
    drain_model_call_captures,
)

_RUN_ID = "22222222-2222-2222-2222-222222222222"
_ORG_ID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _isolated_pending(monkeypatch: pytest.MonkeyPatch) -> set[asyncio.Task[None]]:
    pending: set[asyncio.Task[None]] = set()
    monkeypatch.setattr(model_call_capture, "_pending", pending)
    monkeypatch.setattr(model_call_capture, "_persist_semaphores", weakref.WeakKeyDictionary())
    return pending


@pytest.fixture
def persisted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str, dict[str, Any]]]:
    calls: list[tuple[str | None, str, dict[str, Any]]] = []

    async def _fake_persist(org_id: str | None, run_id: str, payload: Any) -> None:
        calls.append((org_id, run_id, dict(payload)))

    monkeypatch.setattr(model_call_capture, "_persist", _fake_persist)
    return calls


def _recorder(*, org_id: str | None = _ORG_ID, node_id: str | None = "node-9") -> ModelCallRecorder:
    return ModelCallRecorder(run_id=_RUN_ID, org_id=org_id, node_id=node_id)


def _observed(persisted: list[tuple[str | None, str, dict[str, Any]]]) -> dict[str, Any]:
    assert len(persisted) == 1
    return persisted[0][2]


# ---------------------------------------------------------------------------
# ModelResponseObserver
# ---------------------------------------------------------------------------


def test_json_response_observes_served_model_and_openai_token_usage() -> None:
    observer = ModelResponseObserver("application/json")
    observer.feed(b'{"id":"chatcmpl-1","model":"served-model-a","usa')
    observer.feed(b'ge":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}')
    observer.finish()

    assert observer.served_model_id == "served-model-a"
    assert observer.tokens == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}


def test_json_response_observes_anthropic_style_token_names() -> None:
    observer = ModelResponseObserver("application/json")
    observer.feed(b'{"model":"claude-served","usage":{"input_tokens":12,"output_tokens":4}}')
    observer.finish()

    assert observer.served_model_id == "claude-served"
    assert observer.tokens == {"input_tokens": 12, "output_tokens": 4}


def test_sse_stream_observes_served_model_and_latest_cumulative_usage() -> None:
    observer = ModelResponseObserver("text/event-stream; charset=utf-8")
    observer.feed(b'data: {"model":"streamed-model","choices":[]}\n\n')
    observer.feed(b'data: {"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}\n\n')
    observer.feed(b'data: {"usage":{"completion_tokens":9,"total_tokens":14}}\n\ndata: [DONE]\n\n')
    observer.finish()

    assert observer.served_model_id == "streamed-model"
    assert observer.tokens == {"input_tokens": 5, "output_tokens": 9, "total_tokens": 14}


def test_sse_anthropic_message_start_envelope_is_observed() -> None:
    observer = ModelResponseObserver("text/event-stream")
    observer.feed(b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-stream","usage":{"input_tokens":12,"output_tokens":1}}}\n\n')
    observer.feed(b'data: {"type":"message_delta","usage":{"output_tokens":9}}\n\n')
    observer.finish()

    assert observer.served_model_id == "claude-stream"
    assert observer.tokens == {"input_tokens": 12, "output_tokens": 9}


def test_sse_openai_response_envelope_is_observed() -> None:
    observer = ModelResponseObserver("Text/Event-Stream")
    observer.feed(b'data: {"type":"response.completed","response":{"model":"gpt-served","usage":{"input_tokens":4,"output_tokens":2,"total_tokens":6}}}\n\n')
    observer.finish()

    assert observer.served_model_id == "gpt-served"
    assert observer.tokens == {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}


def test_observer_ignores_invalid_json_and_non_dict_documents() -> None:
    for raw in (b"not-json", b"[1, 2, 3]", b"null", b'"text"'):
        observer = ModelResponseObserver("application/json")
        observer.feed(raw)
        observer.finish()
        assert observer.served_model_id is None
        assert not observer.tokens


@pytest.mark.parametrize(
    "model",
    ["", "   ", "x" * 201, 42, "bad\nmodel", ["list"]],
    ids=["empty", "blank", "too-long", "not-string", "non-printable", "list"],
)
def test_observer_ignores_unusable_model_identity(model: Any) -> None:
    observer = ModelResponseObserver("application/json")
    observer.feed(json.dumps({"model": model, "usage": {}}).encode())
    observer.finish()
    assert observer.served_model_id is None


@pytest.mark.parametrize(
    "usage",
    [
        "not-a-mapping",
        {"prompt_tokens": True},
        {"prompt_tokens": -1},
        {"prompt_tokens": 1.5},
        {"prompt_tokens": "5"},
        {"unknown_tokens": 9},
    ],
    ids=["not-mapping", "bool", "negative", "float", "string", "unknown-field"],
)
def test_observer_ignores_unusable_token_counts(usage: Any) -> None:
    observer = ModelResponseObserver("application/json")
    observer.feed(json.dumps({"model": "m", "usage": usage}).encode())
    observer.finish()
    assert observer.served_model_id == "m"
    assert not observer.tokens


def test_observer_accepts_zero_token_count() -> None:
    observer = ModelResponseObserver("application/json")
    observer.feed(b'{"usage":{"total_tokens":0}}')
    observer.finish()
    assert observer.tokens == {"total_tokens": 0}


def test_observer_keeps_first_valid_model_when_later_events_repeat_it() -> None:
    observer = ModelResponseObserver("text/event-stream")
    observer.feed(b'data: {"model":"first-model"}\n')
    observer.feed(b'data: {"model":"second-model"}\n')
    observer.finish()
    assert observer.served_model_id == "first-model"


def test_non_event_stream_json_skips_oversized_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_call_capture, "_MAX_JSON_BYTES", 8)
    observer = ModelResponseObserver("application/json")
    observer.feed(b"123456789")
    observer.feed(b'{"model":"too-late"}')
    observer.finish()
    assert observer.served_model_id is None


def test_sse_skips_oversized_event_line_and_resumes_on_next_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_call_capture, "_MAX_EVENT_LINE_BYTES", 32)
    observer = ModelResponseObserver("text/event-stream")
    observer.feed(b'data: {"model":"' + b"a" * 50)
    observer.feed(b"\n")
    observer.feed(b'data: {"model":"after"}\n')
    observer.finish()
    assert observer.served_model_id == "after"


def test_sse_keeps_skipping_an_oversized_partial_chunk_without_newline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_call_capture, "_MAX_EVENT_LINE_BYTES", 32)
    observer = ModelResponseObserver("text/event-stream")

    observer.feed(b"a" * 64)
    observer.feed(b"still-too-long-without-newline")

    assert observer.served_model_id is None


def test_sse_skips_oversized_complete_event_line_in_one_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_call_capture, "_MAX_EVENT_LINE_BYTES", 32)
    observer = ModelResponseObserver("text/event-stream")
    observer.feed(b'data: {"model":"too-long-for-the-line-bound"}\n')
    observer.feed(b'data: {"model":"after"}\n')
    observer.finish()
    assert observer.served_model_id == "after"


def test_sse_finish_reads_final_data_line_without_newline() -> None:
    observer = ModelResponseObserver("text/event-stream")
    observer.feed(b'data: {"model":"tail-model"}')
    observer.finish()
    assert observer.served_model_id == "tail-model"


def test_sse_finish_ignores_skipped_and_non_data_trailing_content() -> None:
    skipped = ModelResponseObserver("text/event-stream")
    skipped._buffer.extend(b"ignored")
    skipped._skipping = True
    skipped.finish()
    assert skipped.served_model_id is None

    trailing = ModelResponseObserver("text/event-stream")
    trailing.feed(b"event: ping\npartial-line")
    trailing.finish()
    assert trailing.served_model_id is None


# ---------------------------------------------------------------------------
# ModelCallRecorder
# ---------------------------------------------------------------------------


async def test_recorder_records_observed_payload_on_successful_call(
    persisted: list[tuple[str | None, str, dict[str, Any]]],
) -> None:
    recorder = _recorder()
    recorder.response_started(200, "application/json")
    recorder.feed(b'{"model":"served-model-a","usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}')
    recorder.finish(completed=True)
    await drain_model_call_captures()

    payload = _observed(persisted)
    assert persisted[0][0] == _ORG_ID
    assert persisted[0][1] == _RUN_ID
    assert validate_capture_payload("model_call_metadata", payload) == payload
    assert payload["run_id"] == _RUN_ID
    assert payload["node_id"] == "node-9"
    assert payload["status"] == STATUS_SUCCEEDED
    assert payload["provenance"] == "observed"
    assert payload["served_model_id"] == "served-model-a"
    assert payload["model_identity_provenance"] == "observed"
    assert payload["input_tokens"] == 11
    assert payload["output_tokens"] == 7
    assert payload["total_tokens"] == 18
    assert payload["duration_ms"] >= 0
    assert uuid.UUID(payload["call_id"])
    assert datetime.fromisoformat(payload["started_at"]).tzinfo is not None
    assert datetime.fromisoformat(payload["ended_at"]).tzinfo is not None


async def test_recorder_payload_without_node_and_identity_still_matches_closed_schema(
    persisted: list[tuple[str | None, str, dict[str, Any]]],
) -> None:
    recorder = _recorder(org_id=None, node_id=None)
    recorder.finish(completed=True)
    await drain_model_call_captures()

    payload = _observed(persisted)
    assert validate_capture_payload("model_call_metadata", payload) == payload
    assert "node_id" not in payload
    assert "served_model_id" not in payload
    assert "model_identity_provenance" not in payload
    assert "input_tokens" not in payload


@pytest.mark.parametrize(
    ("status_code", "completed", "expected"),
    [
        (None, True, STATUS_FAILED),
        (400, True, STATUS_FAILED),
        (500, False, STATUS_FAILED),
        (200, False, STATUS_INTERRUPTED),
        (201, True, STATUS_SUCCEEDED),
        (302, True, STATUS_SUCCEEDED),
    ],
    ids=["no-response", "400-boundary", "500-failure", "cut-short", "created", "redirect"],
)
async def test_recorder_classifies_call_status(
    persisted: list[tuple[str | None, str, dict[str, Any]]],
    status_code: int | None,
    completed: bool,
    expected: str,
) -> None:
    recorder = _recorder()
    if status_code is not None:
        recorder.response_started(status_code, "application/json")
    recorder.finish(completed=completed)
    await drain_model_call_captures()
    assert _observed(persisted)["status"] == expected


async def test_recorder_finish_is_idempotent(persisted: list[tuple[str | None, str, dict[str, Any]]]) -> None:
    recorder = _recorder()
    recorder.finish(completed=True)
    recorder.finish(completed=False)
    await drain_model_call_captures()
    assert len(persisted) == 1
    assert _observed(persisted)["status"] == STATUS_FAILED


async def test_recorder_feed_swallows_observer_fault_and_stops_observing(
    persisted: list[tuple[str | None, str, dict[str, Any]]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _recorder()
    recorder.feed(b"before-response")
    recorder.response_started(200, "application/json")
    observer = recorder._observer
    assert observer is not None

    def _explode(_chunk: bytes) -> None:
        raise RuntimeError("observer exploded")

    monkeypatch.setattr(observer, "feed", _explode)
    with caplog.at_level(logging.ERROR, logger="farna.core.model_call_capture"):
        recorder.feed(b"chunk")
        recorder.feed(b"another-chunk")
    recorder.finish(completed=True)
    await drain_model_call_captures()

    assert "model_call_capture.observe_failed" in caplog.text
    payload = _observed(persisted)
    assert payload["status"] == STATUS_SUCCEEDED
    assert "served_model_id" not in payload


# ---------------------------------------------------------------------------
# Persistence and drain
# ---------------------------------------------------------------------------


class _FakeSessionContext:
    def __init__(self, session: Any, *, fail: bool) -> None:
        self.session = session
        self.fail = fail
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> Any:
        self.entered = True
        if self.fail:
            raise RuntimeError("database down")
        return self.session

    async def __aexit__(self, *args: object) -> None:
        self.exited = True


async def test_persist_writes_model_call_metadata_through_capture_record(monkeypatch: pytest.MonkeyPatch) -> None:
    session = object()
    context = _FakeSessionContext(session, fail=False)
    captured: list[dict[str, Any]] = []

    def _fake_background_session(org_id: str | None) -> _FakeSessionContext:
        captured.append({"org_id": org_id})
        return context

    def _fake_capture_record(session_arg: Any, *, run_id: uuid.UUID, record_class: str, payload: Any) -> None:
        captured.append({"session": session_arg, "run_id": run_id, "record_class": record_class, "payload": payload})

    monkeypatch.setattr(model_call_capture, "background_session", _fake_background_session)
    monkeypatch.setattr(model_call_capture, "capture_record", _fake_capture_record)
    payload = {"call_id": "abc", "run_id": _RUN_ID, "provenance": "observed"}

    await model_call_capture._persist(_ORG_ID, _RUN_ID, payload)

    assert captured[0] == {"org_id": _ORG_ID}
    assert captured[1] == {
        "session": session,
        "run_id": uuid.UUID(_RUN_ID),
        "record_class": "model_call_metadata",
        "payload": payload,
    }
    assert context.entered is True
    assert context.exited is True


async def test_persist_failures_are_logged_and_never_raised(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = _FakeSessionContext(object(), fail=True)

    monkeypatch.setattr(model_call_capture, "background_session", lambda _org: context)
    monkeypatch.setattr(model_call_capture, "capture_record", lambda *_a, **_k: None)
    with caplog.at_level(logging.ERROR, logger="farna.core.model_call_capture"):
        await model_call_capture._persist(_ORG_ID, _RUN_ID, {"call_id": "abc"})
    assert "model_call_capture.persist_failed" in caplog.text


@pytest.mark.parametrize(
    ("org_id", "run_id"),
    [(None, _RUN_ID), ("not-a-uuid", _RUN_ID), (_ORG_ID, "not-a-uuid")],
    ids=["missing-org", "invalid-org", "invalid-run"],
)
async def test_persist_skips_invalid_scope_explicitly(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    org_id: str | None,
    run_id: str,
) -> None:
    called: list[object] = []

    def _should_not_open(_org: object) -> object:
        called.append(_org)
        raise AssertionError("background session must not open for an invalid scope")

    monkeypatch.setattr(model_call_capture, "background_session", _should_not_open)
    with caplog.at_level(logging.ERROR, logger="farna.core.model_call_capture"):
        await model_call_capture._persist(org_id, run_id, {"call_id": "abc"})
    assert "model_call_capture.persist_skipped_invalid_scope" in caplog.text
    assert not called


async def test_persist_bounds_concurrent_database_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    two_active = asyncio.Event()
    active = 0
    peak = 0

    class _HoldingSession:
        async def __aenter__(self) -> object:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_active.set()
            await release.wait()
            return object()

        async def __aexit__(self, *args: object) -> None:
            nonlocal active
            active -= 1

    monkeypatch.setattr(model_call_capture, "_MAX_CONCURRENT_PERSISTS", 2)
    monkeypatch.setattr(model_call_capture, "background_session", lambda _org: _HoldingSession())
    monkeypatch.setattr(model_call_capture, "capture_record", lambda *_a, **_k: None)
    tasks = [asyncio.create_task(model_call_capture._persist(_ORG_ID, _RUN_ID, {"call_id": str(i)})) for i in range(4)]
    try:
        await asyncio.wait_for(two_active.wait(), timeout=1)
        assert active == 2
        assert peak == 2
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert peak == 2


def test_register_shutdown_manager_registers_model_call_capture_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from farna.api import main as api_main

    registered: dict[str, Any] = {}

    class _Manager:
        def register(self, name: str, callback: Any) -> None:
            registered[name] = callback

    monkeypatch.setattr(api_main, "_shutdown_manager", _Manager())
    monkeypatch.setattr(api_main, "get_or_create_engine", lambda _settings: SimpleNamespace(dispose=lambda: None))
    monkeypatch.setattr(api_main, "db_engine", SimpleNamespace(dispose=lambda: None))
    monkeypatch.setattr(api_main, "shutdown_rate_limiters", lambda: None)

    api_main._register_shutdown_manager(SimpleNamespace())

    assert registered["model_call_captures"] is api_main.drain_model_call_captures


async def test_drain_model_call_captures_no_pending_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    pending: set[object] = set()
    monkeypatch.setattr(model_call_capture, "_pending", pending)
    await drain_model_call_captures(timeout_seconds=0.01)
    assert not pending


async def test_drain_model_call_captures_waits_for_pending_write(persisted: list[tuple[str | None, str, dict[str, Any]]]) -> None:
    recorder = _recorder()
    recorder.response_started(200, "application/json")
    recorder.feed(b'{"model":"m"}')
    recorder.finish(completed=True)
    await drain_model_call_captures(timeout_seconds=5)
    assert len(persisted) == 1
    assert not model_call_capture._pending


async def test_drain_model_call_captures_logs_timeout_and_waits_again(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = asyncio.Event()
    finished = asyncio.Event()

    async def _slow_persist(_org_id: str | None, _run_id: str, _payload: Any) -> None:
        await release.wait()
        finished.set()

    monkeypatch.setattr(model_call_capture, "_persist", _slow_persist)
    recorder = _recorder()
    recorder.finish(completed=True)
    try:
        with caplog.at_level(logging.ERROR, logger="farna.core.model_call_capture"):
            await drain_model_call_captures(timeout_seconds=0.01)
        assert "model_call_capture.drain_timed_out" in caplog.text
        assert model_call_capture._pending
        release.set()
        await drain_model_call_captures(timeout_seconds=5)
        assert finished.is_set()
        assert not model_call_capture._pending
    finally:
        release.set()
        await drain_model_call_captures(timeout_seconds=5)
