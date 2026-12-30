"""FAR-2086: authenticated tool-event ingest unit tests."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from farna.api.models.tool_event import ToolEventIngestResponse, ToolEventRequest
from farna.core.guardrails import tool_event_ingest
from farna.core.guardrails.tool_event_ingest import (
    TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT,
    _mark_unavailable,
    build_witnessed_via,
    dispatch_stream_unavailable_alert,
    ingest_tool_event,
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
