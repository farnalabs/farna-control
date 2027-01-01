"""FAR-2086: authenticated tool-event ingest unit tests."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from farna.api.models.tool_event import MAX_TOOL_EVENT_SUBJECT_CHARS, ToolEventIngestResponse, ToolEventRequest
from farna.core.guardrails import tool_event_ingest
from farna.core.guardrails.tool_event_ingest import (
    REJECTION_REASON_OUT_OF_ORDER,
    REJECTION_REASON_RUN_TERMINAL,
    TOOL_EVENT_AUTH_REJECTION_AUDIT_ROUTE,
    TOOL_EVENT_REJECTED_AUDIT_EVENT,
    TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT,
    TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT,
    UNAVAILABLE_REASON_ABSENCE_WINDOW,
    UNAVAILABLE_REASON_REJECTION_THRESHOLD,
    RejectionRecord,
    ToolEventOutcome,
    _append_rejection_audit,
    _apply_rejection,
    _aware,
    _build_notifier,
    _duplicate_exists,
    _get_locked_stream,
    _mark_recovered,
    _mark_unavailable,
    _rejected_outcome,
    build_witnessed_via,
    dispatch_stream_unavailable_alert,
    ingest_tool_event,
    record_auth_rejection,
    record_unauthenticated_auth_rejection,
    sweep_tool_event_stream_absence,
)
from farna.core.notifier import EVENT_TOOL_EVENT_STREAM_UNAVAILABLE
from farna.core.notifier.event_mapper import (
    _ACTION_URL_TEMPLATES,
    _BODY_TEMPLATES,
    _EVENT_CONFIG,
    _TITLE_TEMPLATES,
    NotificationEventMapper,
    notification_categories,
)
from farna.db.models.run_tool_event import RunToolEvent, RunToolEventStream


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "call_id": "call-1",
        "seq": 1,
        "seam": "loop",
        "runtime": "opencode@1.2.3",
        "tool": "bash",
        "kind": "command",
        "subject": "git status",
        "args": {"command": "git status"},
        "direction": "before",
        "plugin_hash": "abc123",
    }
    payload.update(overrides)
    return payload


def test_build_witnessed_via_stamps_runtime_and_plugin_hash() -> None:
    assert build_witnessed_via("opencode@1.2.3", "abc123") == "opencode@1.2.3/plugin@abc123"


def test_tool_event_request_builds_descriptor_shape() -> None:
    request = ToolEventRequest.model_validate(_payload())

    descriptor = request.to_descriptor()
    assert descriptor.seam == "loop"
    assert descriptor.runtime == "opencode@1.2.3"
    assert descriptor.tool == "bash"
    assert descriptor.kind.value == "command"
    assert descriptor.subject == "git status"
    assert descriptor.args == {"command": "git status"}
    assert descriptor.direction == "before"
    assert request.call_id == "call-1"
    assert request.seq == 1
    assert request.plugin_hash == "abc123"


def test_tool_event_request_rejects_extra_fields_and_bad_seq() -> None:
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate({**_payload(), "unexpected": True})
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(seq=0))
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(direction="sideways"))


def test_tool_event_request_bounds_args_payload() -> None:
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(args={"blob": "a" * 100_001}))


def test_tool_event_request_bounds_subject_length() -> None:
    accepted = ToolEventRequest.model_validate(_payload(subject="s" * MAX_TOOL_EVENT_SUBJECT_CHARS))
    assert len(accepted.subject) == MAX_TOOL_EVENT_SUBJECT_CHARS
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(subject="s" * (MAX_TOOL_EVENT_SUBJECT_CHARS + 1)))
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(subject="a" * 100_000))


def test_tool_event_request_bounds_joint_witnessed_via_length() -> None:
    accepted = ToolEventRequest.model_validate(_payload(runtime="r" * 120, plugin_hash="h" * 127))
    assert len(build_witnessed_via(accepted.runtime, accepted.plugin_hash)) == 255
    with pytest.raises(ValidationError):
        ToolEventRequest.model_validate(_payload(runtime="r" * 128, plugin_hash="h" * 128))


def test_tool_event_response_reports_provenance_literal() -> None:
    response = ToolEventIngestResponse(
        status="accepted",
        call_id="call-1",
        seq=1,
        provenance="reported",
        witnessed_via="opencode@1.2.3/plugin@abc123",
        stream_unavailable=False,
    )
    assert response.model_dump()["provenance"] == "reported"
    with pytest.raises(ValidationError):
        ToolEventIngestResponse(
            status="accepted",
            call_id="call-1",
            seq=1,
            provenance="observed",  # type: ignore[arg-type]
            witnessed_via="x",
            stream_unavailable=False,
        )


def test_tool_event_stream_unavailable_event_is_registered_and_renderable() -> None:
    from farna.api.routes.admin_notifications import AVAILABLE_EVENTS

    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE == "tool_event_stream_unavailable"
    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE in _EVENT_CONFIG
    config = _EVENT_CONFIG[EVENT_TOOL_EVENT_STREAM_UNAVAILABLE]
    assert config["category"] == "guardrails.tool_event_stream_unavailable"
    assert config["category"] in notification_categories()
    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE in _TITLE_TEMPLATES
    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE in _BODY_TEMPLATES
    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE in _ACTION_URL_TEMPLATES
    assert EVENT_TOOL_EVENT_STREAM_UNAVAILABLE in AVAILABLE_EVENTS

    mapper = NotificationEventMapper()
    payload = {"run_id": str(uuid.uuid4()), "reason": "rejection_threshold", "rejected_count": 5}
    title = mapper._resolve_template(_TITLE_TEMPLATES[EVENT_TOOL_EVENT_STREAM_UNAVAILABLE], payload)
    body = mapper._resolve_template(_BODY_TEMPLATES[EVENT_TOOL_EVENT_STREAM_UNAVAILABLE], payload)
    assert "[unknown]" not in title
    assert "[unknown]" not in body
    assert payload["run_id"] in title
    assert "reported fact" in body


class _FakeNotifier:
    def __init__(self, *, exc: Exception | None = None) -> None:
        self.calls: list[tuple[uuid.UUID, str, dict[str, Any]]] = []
        self._exc = exc

    async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
        self.calls.append((org_id, event_type, payload))
        if self._exc is not None:
            raise self._exc
        return []


async def test_dispatch_stream_unavailable_alert_sends_reported_payload() -> None:
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    notifier = _FakeNotifier()

    result = await dispatch_stream_unavailable_alert(
        org_id=org_id,
        run_id=run_id,
        reason="rejection_threshold",
        rejected_count=5,
        notifier=notifier,
    )

    assert result is True
    assert len(notifier.calls) == 1
    called_org, event_type, payload = notifier.calls[0]
    assert called_org == org_id
    assert event_type == EVENT_TOOL_EVENT_STREAM_UNAVAILABLE
    assert payload == {
        "run_id": str(run_id),
        "reason": "rejection_threshold",
        "rejected_count": 5,
        "provenance": "reported",
    }


async def test_dispatch_stream_unavailable_alert_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        await dispatch_stream_unavailable_alert(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            reason="rejection_threshold",
            rejected_count=5,
            notifier=None,
            engine=None,
        )
        is False
    )

    failing = _FakeNotifier(exc=RuntimeError("sink down"))
    assert (
        await dispatch_stream_unavailable_alert(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            reason="rejection_threshold",
            rejected_count=5,
            notifier=failing,
        )
        is False
    )

    class _SlowNotifier:
        async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
            await asyncio.sleep(0.05)
            return []

    monkeypatch.setattr(tool_event_ingest, "TOOL_EVENT_NOTIFY_TIMEOUT_SECONDS", 0.001)
    assert (
        await dispatch_stream_unavailable_alert(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            reason="absence_window",
            rejected_count=0,
            notifier=_SlowNotifier(),
        )
        is False
    )


async def test_dispatch_stream_unavailable_alert_propagates_cancellation() -> None:
    class _CancellingNotifier:
        async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await dispatch_stream_unavailable_alert(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            reason="absence_window",
            rejected_count=0,
            notifier=_CancellingNotifier(),
        )


def test_tool_event_audit_event_name_is_distinct_from_notifier_event() -> None:
    assert TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT == "guardrail.tool_event_stream_unavailable"
    assert TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT != EVENT_TOOL_EVENT_STREAM_UNAVAILABLE


class _EmptyScalar:
    def scalar_one_or_none(self) -> None:
        return None


class _RunLookupSession:
    async def execute(self, statement: object) -> _EmptyScalar:
        return _EmptyScalar()


async def test_ingest_tool_event_reports_run_not_found() -> None:
    descriptor = ToolEventRequest.model_validate(_payload()).to_descriptor()
    outcome = await ingest_tool_event(
        cast(Any, _RunLookupSession()),
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        descriptor=descriptor,
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
    )
    assert outcome.status == "rejected"
    assert outcome.http_status == 404
    assert outcome.reason == "run_not_found"
    assert outcome.rejected_count == 0
    assert outcome.provenance == "reported"


async def test_mark_unavailable_is_idempotent_for_an_already_unavailable_stream() -> None:
    stream = SimpleNamespace(unavailable=True)
    result = await _mark_unavailable(
        cast(Any, None),
        cast(Any, stream),
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        reason="rejection_threshold",
        now=datetime.now(UTC),
    )
    assert result is False


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> list[Any]:
        return list(self._value)


class _SequenceSession:
    def __init__(self, results: list[Any], *, begin_exc: BaseException | None = None) -> None:
        self._results = list(results)
        self._begin_exc = begin_exc
        self.executed: list[Any] = []
        self.added: list[Any] = []
        self.flushed = 0

    def begin(self) -> _AsyncContext:
        return _AsyncContext(self._begin_exc)

    async def execute(self, statement: object) -> _ScalarResult:
        self.executed.append(statement)
        if not self._results:
            raise AssertionError("unexpected execute")
        result = self._results.pop(0)
        if isinstance(result, _ScalarResult):
            return result
        return _ScalarResult(result)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1


class _AsyncContext:
    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc

    async def __aenter__(self) -> None:
        if self._exc is not None:
            raise self._exc

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _AsyncFactory:
    def __init__(self, sessions: list[Any]) -> None:
        self._sessions = list(sessions)

    def __call__(self) -> _AsyncSessionContext:
        return _AsyncSessionContext(self._sessions.pop(0))


class _AsyncSessionContext:
    def __init__(self, session: Any) -> None:
        self._session = session

    async def __aenter__(self) -> Any:
        return self._session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


def _stream(
    *,
    last_seq: int = 0,
    accepted_count: int = 0,
    rejected_count: int = 0,
    unavailable: bool = False,
    unavailable_reason: str | None = None,
) -> RunToolEventStream:
    stream = RunToolEventStream(
        organisation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        last_seq=last_seq,
        accepted_count=accepted_count,
        rejected_count=rejected_count,
        unavailable=unavailable,
        unavailable_reason=unavailable_reason,
    )
    stream.created_at = datetime.now(UTC)
    return stream


def _descriptor() -> Any:
    return ToolEventRequest.model_validate(_payload()).to_descriptor()


async def test_ingest_accepts_event_and_updates_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(last_seq=0, accepted_count=0, rejected_count=0)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(None)])
    now = datetime.now(UTC)

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=now,
    )

    assert outcome.status == "accepted"
    assert outcome.http_status == 200
    assert outcome.provenance == "reported"
    assert outcome.witnessed_via == "opencode@1.2.3/plugin@abc123"
    assert outcome.stream_unavailable is False
    assert outcome.unavailable_transitioned is False
    assert outcome.unavailable_reason is None
    assert stream.last_seq == 1
    assert stream.accepted_count == 1
    assert stream.last_accepted_at == now
    assert len(session.added) == 1
    assert isinstance(session.added[0], RunToolEvent)
    assert session.added[0].provenance == "reported"
    assert session.added[0].args_json == {"command": "git status"}
    assert session.flushed == 1
    assert not audits


async def test_ingest_accepts_event_and_recovers_unavailable_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(unavailable=True, unavailable_reason="rejection_threshold", rejected_count=5)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(None)])
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=now,
    )

    assert outcome.status == "accepted"
    assert outcome.stream_unavailable is False
    assert outcome.unavailable_transitioned is False
    assert stream.unavailable is False
    assert stream.unavailable_reason is None
    assert stream.unavailable_at is None
    assert stream.rejected_count == 0
    assert stream.accepted_count == 1
    assert len(audits) == 1
    assert audits[0]["event_type"] == TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT
    assert audits[0]["payload_json"]["previous_reason"] == UNAVAILABLE_REASON_REJECTION_THRESHOLD
    assert audits[0]["payload_json"]["rejected_count"] == 5
    assert audits[0]["payload_json"]["stream_state"] == "available"
    assert audits[0]["payload_json"]["recovered_at"] == "2026-01-01T12:00:00+00:00"


async def test_ingest_accepts_event_and_leaves_available_stream_available(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(unavailable=False)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(None)])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
    )

    assert outcome.status == "accepted"
    assert outcome.stream_unavailable is False
    assert not audits


async def test_mark_recovered_is_noop_for_available_stream() -> None:
    stream = _stream(unavailable=False)
    assert (
        await _mark_recovered(
            cast(Any, None),
            stream,
            org_id=stream.organisation_id,
            run_id=stream.run_id,
            now=datetime.now(UTC),
        )
        is False
    )


async def test_ingest_terminal_run_rejects_and_transitions_at_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(rejected_count=4)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("complete"), _ScalarResult(stream)])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=datetime.now(UTC),
    )

    assert outcome.status == "rejected"
    assert outcome.http_status == 409
    assert outcome.reason == REJECTION_REASON_RUN_TERMINAL
    assert outcome.rejected_count == 5
    assert outcome.unavailable_transitioned is True
    assert outcome.unavailable_reason == UNAVAILABLE_REASON_REJECTION_THRESHOLD
    assert stream.unavailable is True
    assert len(audits) == 2
    assert audits[0]["event_type"] == TOOL_EVENT_REJECTED_AUDIT_EVENT
    assert audits[0]["payload_json"]["call_id"] == "call-1"
    assert audits[1]["event_type"] == TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT
    assert audits[1]["payload_json"]["reason"] == UNAVAILABLE_REASON_REJECTION_THRESHOLD


async def test_ingest_duplicate_collapses_without_writing() -> None:
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(last_seq=3, unavailable=True)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(uuid.uuid4())])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=datetime.now(UTC),
    )

    assert outcome.status == "duplicate"
    assert outcome.http_status == 200
    assert outcome.stream_unavailable is True
    assert outcome.unavailable_transitioned is False
    assert not session.added
    assert session.flushed == 0


async def test_ingest_out_of_order_rejects_without_stream_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(last_seq=10)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(None)])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=5,
        plugin_hash="abc123",
        now=datetime(2026, 1, 1, 12, 0),
    )

    assert outcome.status == "rejected"
    assert outcome.http_status == 409
    assert outcome.reason == REJECTION_REASON_OUT_OF_ORDER
    assert outcome.rejected_count == 1
    assert outcome.unavailable_transitioned is False
    assert stream.last_rejected_at == datetime(2026, 1, 1, 12, 0)
    assert len(audits) == 1
    assert audits[0]["payload_json"]["rejected_at"] == "2026-01-01T12:00:00+00:00"


async def test_get_locked_stream_returns_existing_and_creates_through_conflict_path() -> None:
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    existing = _stream()
    session = _SequenceSession([_ScalarResult(existing)])
    assert await _get_locked_stream(cast(Any, session), org_id=org_id, run_id=run_id) is existing

    created = _stream()
    session = _SequenceSession([_ScalarResult(None), _ScalarResult(None), _ScalarResult(created)])
    assert await _get_locked_stream(cast(Any, session), org_id=org_id, run_id=run_id) is created


async def test_get_locked_stream_fails_closed_when_row_vanishes_after_conflict() -> None:
    session = _SequenceSession([_ScalarResult(None), _ScalarResult(None), _ScalarResult(None)])
    with pytest.raises(RuntimeError, match="tool_event_stream_create_failed"):
        await _get_locked_stream(cast(Any, session), org_id=uuid.uuid4(), run_id=uuid.uuid4())


async def test_record_auth_rejection_returns_none_for_unknown_run() -> None:
    session = _SequenceSession([_ScalarResult(None)])
    result = await record_auth_rejection(cast(Any, session), org_id=uuid.uuid4(), run_id=uuid.uuid4(), reason="missing_credential")
    assert result is None


async def test_record_auth_rejection_creates_stream_without_call_id(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    created = _stream()
    created.organisation_id = org_id
    created.run_id = run_id
    session = _SequenceSession([_ScalarResult(run_id), _ScalarResult(None), _ScalarResult(None), _ScalarResult(created)])

    result = await record_auth_rejection(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        reason="missing_credential",
    )

    assert result is not None
    assert result.rejected_count == 1
    assert result.unavailable_transitioned is False
    assert len(audits) == 1
    assert "call_id" not in audits[0]["payload_json"]
    assert created.rejected_count == 1


async def test_apply_rejection_audit_and_aware_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(rejected_count=0)
    await _append_rejection_audit(
        cast(Any, None),
        org_id=org_id,
        run_id=run_id,
        reason="missing_credential",
        call_id="call-1",
        rejected_count=1,
        rejected_at=datetime(2026, 1, 1, 12, 0),
    )
    assert _aware(datetime(2026, 1, 1, 12, 0)).tzinfo is UTC
    assert _aware(datetime(2026, 1, 1, 12, 0, tzinfo=UTC)).tzinfo is UTC
    assert audits[0]["payload_json"]["call_id"] == "call-1"

    record = await _apply_rejection(
        cast(Any, None),
        stream,
        org_id=org_id,
        run_id=run_id,
        reason="missing_credential",
        call_id=None,
        now=datetime.now(UTC),
    )
    assert record.unavailable_transitioned is False


async def test_duplicate_exists_and_rejected_outcome_helpers() -> None:
    session = _SequenceSession([_ScalarResult(None), _ScalarResult(uuid.uuid4())])
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    assert await _duplicate_exists(cast(Any, session), org_id=org_id, run_id=run_id, call_id="c", direction="before") is False
    assert await _duplicate_exists(cast(Any, session), org_id=org_id, run_id=run_id, call_id="c", direction="before") is True

    outcome = _rejected_outcome(
        http_status=409,
        call_id="c",
        seq=1,
        witnessed_via="opencode@1.2.3/plugin@abc123",
        stream_unavailable=True,
        rejection=RejectionRecord(
            reason="out_of_order",
            rejected_count=2,
            unavailable_transitioned=False,
            unavailable_reason=None,
        ),
    )
    assert isinstance(outcome, ToolEventOutcome)
    assert outcome.status == "rejected"
    assert outcome.stream_unavailable is True


async def test_mark_unavailable_writes_audit_for_fresh_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    stream = _stream()
    result = await _mark_unavailable(
        cast(Any, None),
        stream,
        org_id=stream.organisation_id,
        run_id=stream.run_id,
        reason=UNAVAILABLE_REASON_ABSENCE_WINDOW,
        now=datetime(2026, 1, 1, 12, 0),
    )
    assert result is True
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_ABSENCE_WINDOW
    assert audits[0]["payload_json"]["unavailable_at"] == "2026-01-01T12:00:00+00:00"


async def test_build_notifier_returns_wrapper_and_dispatch_with_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[tuple[Any, str]] = []

    class _BuiltNotifier(_FakeNotifier):
        def __init__(self, engine: Any, key: str) -> None:
            super().__init__()
            created.append((engine, key))

    monkeypatch.setattr("farna.core.notifier.Notifier", _BuiltNotifier)
    monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(fernet_key="key"))

    engine = object()
    built = _build_notifier(cast(Any, engine))
    assert isinstance(built, _BuiltNotifier)
    assert created == [(engine, "key")]
    assert _build_notifier(None) is None

    result = await dispatch_stream_unavailable_alert(
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        reason=UNAVAILABLE_REASON_REJECTION_THRESHOLD,
        rejected_count=2,
        engine=cast(Any, engine),
    )
    assert result is True


async def test_sweep_marks_stale_stream_and_counts_notification_success(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    dispatched: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.cron_helpers._bound_org", lambda org_id: _AsyncContext())
    monkeypatch.setattr(tool_event_ingest, "dispatch_stream_unavailable_alert", _dispatch)
    org_id = uuid.uuid4()
    stale = _stream()
    stale.organisation_id = org_id
    stale.created_at = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    already = _stream(unavailable=True)
    already.organisation_id = org_id
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([_ScalarResult([stale, already])]),
        ]
    )

    result = await sweep_tool_event_stream_absence(
        factory,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        notifier=_FakeNotifier(),
    )

    assert result == {"scanned": 2, "marked": 1, "notified": 1, "notify_failed": 0, "errors": 0}
    assert stale.unavailable is True
    assert stale.organisation_id == org_id
    assert len(audits) == 1
    assert dispatched[0]["reason"] == UNAVAILABLE_REASON_ABSENCE_WINDOW
    assert dispatched[0]["rejected_count"] == 0


async def test_sweep_counts_notify_failure_and_deadline_break(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _audit(*args: Any, **kwargs: Any) -> None:
        return None

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    async def _dispatch(**kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.cron_helpers._bound_org", lambda org_id: _AsyncContext())
    monkeypatch.setattr(tool_event_ingest, "dispatch_stream_unavailable_alert", _dispatch)
    org_id = uuid.uuid4()
    stale = _stream()
    stale.organisation_id = org_id
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([_ScalarResult([stale])]),
        ]
    )
    result = await sweep_tool_event_stream_absence(factory, notifier=_FakeNotifier())
    assert result["marked"] == 1
    assert result["notified"] == 0
    assert result["notify_failed"] == 1

    ticks = {"count": 0, "values": [0.0, 100.0]}

    def _monotonic() -> float:
        index = min(ticks["count"], len(ticks["values"]) - 1)
        ticks["count"] += 1
        return ticks["values"][index]

    monkeypatch.setattr(tool_event_ingest, "time", SimpleNamespace(monotonic=_monotonic))
    factory = _AsyncFactory([_SequenceSession([_ScalarResult([org_id])])])
    result = await sweep_tool_event_stream_absence(
        factory,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        budget_seconds=1.0,
    )
    assert result["scanned"] == 0
    assert result["errors"] == 0


async def test_sweep_isolates_org_errors_and_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.cron_helpers._bound_org", lambda org_id: _AsyncContext())
    org_id = uuid.uuid4()
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([], begin_exc=RuntimeError("db down")),
        ]
    )
    result = await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    assert result["errors"] == 1
    assert result["marked"] == 0

    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([], begin_exc=asyncio.CancelledError()),
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))

    factory = _AsyncFactory([_SequenceSession([], begin_exc=RuntimeError("org select down"))])
    result = await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    assert result["errors"] == 1

    factory = _AsyncFactory([_SequenceSession([], begin_exc=asyncio.CancelledError())])
    with pytest.raises(asyncio.CancelledError):
        await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))


async def test_sweep_budget_breaks_inside_stream_and_notify_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _audit(*args: Any, **kwargs: Any) -> None:
        return None

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    dispatched: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.cron_helpers._bound_org", lambda org_id: _AsyncContext())
    monkeypatch.setattr(tool_event_ingest, "dispatch_stream_unavailable_alert", _dispatch)
    org_id = uuid.uuid4()
    stale = _stream()
    stale.organisation_id = org_id

    stream_ticks = {"count": 0, "values": [0.0, 0.0, 100.0]}

    def _stream_monotonic() -> float:
        index = min(stream_ticks["count"], len(stream_ticks["values"]) - 1)
        stream_ticks["count"] += 1
        return stream_ticks["values"][index]

    monkeypatch.setattr(tool_event_ingest, "time", SimpleNamespace(monotonic=_stream_monotonic))
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([_ScalarResult([stale])]),
        ]
    )
    result = await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC), budget_seconds=1.0)
    assert result["scanned"] == 0
    assert result["marked"] == 0
    assert stale.unavailable is False

    notify_ticks = {"count": 0, "values": [0.0, 0.0, 0.0, 100.0]}

    def _notify_monotonic() -> float:
        index = min(notify_ticks["count"], len(notify_ticks["values"]) - 1)
        notify_ticks["count"] += 1
        return notify_ticks["values"][index]

    stale_two = _stream()
    stale_two.organisation_id = org_id
    monkeypatch.setattr(tool_event_ingest, "time", SimpleNamespace(monotonic=_notify_monotonic))
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([_ScalarResult([stale_two])]),
        ]
    )
    result = await sweep_tool_event_stream_absence(factory, now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC), budget_seconds=1.0)
    assert result["scanned"] == 1
    assert result["marked"] == 1
    assert result["notified"] == 0
    assert result["notify_failed"] == 1
    assert stale_two.unavailable is True
    assert not dispatched


async def test_duplicate_while_unavailable_does_not_recover_stream() -> None:
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(last_seq=3, unavailable=True, unavailable_reason=UNAVAILABLE_REASON_ABSENCE_WINDOW)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("pending"), _ScalarResult(stream), _ScalarResult(uuid.uuid4())])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=datetime.now(UTC),
    )

    assert outcome.status == "duplicate"
    assert outcome.stream_unavailable is True
    assert stream.unavailable is True
    assert stream.unavailable_reason == UNAVAILABLE_REASON_ABSENCE_WINDOW
    assert stream.rejected_count == 0


async def test_rejection_does_not_recover_unavailable_stream_or_reaudit(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []
    dispatched: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    monkeypatch.setattr(tool_event_ingest, "dispatch_stream_unavailable_alert", _dispatch)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(rejected_count=5, unavailable=True, unavailable_reason=UNAVAILABLE_REASON_REJECTION_THRESHOLD)
    stream.organisation_id = org_id
    stream.run_id = run_id
    session = _SequenceSession([_ScalarResult("complete"), _ScalarResult(stream)])

    outcome = await ingest_tool_event(
        cast(Any, session),
        org_id=org_id,
        run_id=run_id,
        descriptor=_descriptor(),
        call_id="call-1",
        seq=1,
        plugin_hash="abc123",
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )

    assert outcome.status == "rejected"
    assert outcome.stream_unavailable is True
    assert outcome.unavailable_transitioned is False
    assert stream.unavailable is True
    assert stream.rejected_count == 6
    assert len(audits) == 1
    assert audits[0]["event_type"] == TOOL_EVENT_REJECTED_AUDIT_EVENT
    assert not dispatched


async def test_recovered_stream_can_transition_unavailable_again_after_new_rejection_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    audits: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stream = _stream(unavailable=True, unavailable_reason=UNAVAILABLE_REASON_ABSENCE_WINDOW, rejected_count=7)
    stream.organisation_id = org_id
    stream.run_id = run_id
    await _mark_recovered(
        cast(Any, None),
        stream,
        org_id=org_id,
        run_id=run_id,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )
    assert stream.unavailable is False
    assert stream.rejected_count == 0
    audits.clear()

    for index in range(4):
        record = await _apply_rejection(
            cast(Any, None),
            stream,
            org_id=org_id,
            run_id=run_id,
            reason=REJECTION_REASON_RUN_TERMINAL,
            call_id=f"call-{index}",
            now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        )
        assert record.unavailable_transitioned is False
        assert stream.unavailable is False

    transition = await _apply_rejection(
        cast(Any, None),
        stream,
        org_id=org_id,
        run_id=run_id,
        reason=REJECTION_REASON_RUN_TERMINAL,
        call_id="call-final",
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )
    assert transition.unavailable_transitioned is True
    assert transition.unavailable_reason == UNAVAILABLE_REASON_REJECTION_THRESHOLD
    assert stream.unavailable is True
    assert audits[-1]["event_type"] == TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT


async def test_sweep_uses_configured_absence_window(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _audit(*args: Any, **kwargs: Any) -> None:
        return None

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    dispatched: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr(tool_event_ingest, "append_audit_event", _audit)
    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.cron_helpers._bound_org", lambda org_id: _AsyncContext())
    monkeypatch.setattr(tool_event_ingest, "dispatch_stream_unavailable_alert", _dispatch)
    monkeypatch.setattr(
        "farna.settings.get_settings",
        lambda: SimpleNamespace(tool_event_stream_absence_window_seconds=600),
    )
    org_id = uuid.uuid4()
    stale = _stream()
    stale.organisation_id = org_id
    stale.last_accepted_at = datetime(2026, 1, 1, 11, 45, tzinfo=UTC)
    factory = _AsyncFactory(
        [
            _SequenceSession([_ScalarResult([org_id])]),
            _SequenceSession([_ScalarResult([stale])]),
        ]
    )

    result = await sweep_tool_event_stream_absence(
        factory,
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        notifier=_FakeNotifier(),
    )

    assert result["marked"] == 1
    assert stale.unavailable is True
    assert dispatched[0]["reason"] == UNAVAILABLE_REASON_ABSENCE_WINDOW


async def test_sweep_computes_cutoff_from_configured_absence_window(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    org_id = uuid.uuid4()

    async def _org_ids(factory: Any) -> list[uuid.UUID]:
        return [org_id]

    async def _scan(factory: Any, *, org_id: uuid.UUID, cutoff: datetime, batch_size: int, now: datetime, deadline: float) -> tuple[int, list[Any]]:
        captured["cutoff"] = cutoff
        captured["org_id"] = org_id
        return 0, []

    monkeypatch.setattr(tool_event_ingest, "_sweep_org_ids", _org_ids)
    monkeypatch.setattr(tool_event_ingest, "_scan_org_absence", _scan)
    monkeypatch.setattr(
        "farna.settings.get_settings",
        lambda: SimpleNamespace(tool_event_stream_absence_window_seconds=7200),
    )
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    result = await sweep_tool_event_stream_absence(object(), now=now)

    assert result["errors"] == 0
    assert captured["org_id"] == org_id
    assert captured["cutoff"] == now - timedelta(seconds=7200)


async def test_record_unauthenticated_auth_rejection_persists_system_level_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    async def _persist(**kwargs: Any) -> bool:
        captured.append(kwargs)
        return True

    monkeypatch.setattr("farna.core.logging_config.persist_unattributed_error", _persist)
    run_id = uuid.uuid4()
    result = await record_unauthenticated_auth_rejection(
        run_id=run_id,
        reason="invalid_credential",
        now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )

    assert result is True
    assert len(captured) == 1
    payload = captured[0]["payload"]
    assert payload.route == TOOL_EVENT_AUTH_REJECTION_AUDIT_ROUTE
    assert payload.status_code == 401
    assert payload.error_class == "ToolEventAuthRejection.invalid_credential"
    assert payload.method == "POST"
    assert payload.level == "warning"
    assert payload.context_json == {
        "reason": "invalid_credential",
        "run_id": str(run_id),
        "observed_at": "2026-01-01T12:00:00+00:00",
    }
    assert "invalid_credential" in str(payload.message)


async def test_record_unauthenticated_auth_rejection_returns_false_when_persist_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _persist(**kwargs: Any) -> bool:
        return False

    monkeypatch.setattr("farna.core.logging_config.persist_unattributed_error", _persist)
    assert await record_unauthenticated_auth_rejection(run_id=uuid.uuid4(), reason="missing_credential") is False


async def test_record_unauthenticated_auth_rejection_swallows_persistence_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _persist(**kwargs: Any) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr("farna.core.logging_config.persist_unattributed_error", _persist)
    assert await record_unauthenticated_auth_rejection(run_id=uuid.uuid4(), reason="missing_credential") is False


async def test_record_unauthenticated_auth_rejection_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _persist(**kwargs: Any) -> bool:
        raise asyncio.CancelledError

    monkeypatch.setattr("farna.core.logging_config.persist_unattributed_error", _persist)
    with pytest.raises(asyncio.CancelledError):
        await record_unauthenticated_auth_rejection(run_id=uuid.uuid4(), reason="missing_credential")
