"""FAR-2086: run-scoped tool-event ingest route unit tests."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from farna.api.models.tool_event import ToolEventRequest
from farna.api.routes import tool_events
from farna.core.guardrails.tool_event_ingest import ToolEventOutcome


class _BeginContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _Session:
    def __init__(self) -> None:
        self.begins = 0

    def begin(self) -> _BeginContext:
        self.begins += 1
        return _BeginContext()


def _event() -> ToolEventRequest:
    return ToolEventRequest.model_validate(
        {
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
    )


def _outcome(
    *,
    status: str = "accepted",
    http_status: int = 200,
    reason: str | None = None,
    unavailable_transitioned: bool = False,
    unavailable_reason: str | None = None,
    stream_unavailable: bool = False,
) -> ToolEventOutcome:
    return ToolEventOutcome(
        status=cast(Any, status),
        call_id="call-1",
        seq=1,
        provenance="reported",
        witnessed_via="opencode@1.2.3/plugin@abc123",
        stream_unavailable=stream_unavailable,
        http_status=http_status,
        reason=reason,
        rejected_count=0,
        unavailable_transitioned=unavailable_transitioned,
        unavailable_reason=unavailable_reason,
    )


def _setup(monkeypatch: pytest.MonkeyPatch, outcome: ToolEventOutcome) -> dict[str, Any]:
    captured: dict[str, Any] = {"bind_org": [], "bind_actor": [], "rls": [], "dispatch": [], "ingest": []}

    def _bind_org(request: Any, org_id: Any) -> None:
        captured["bind_org"].append((request, org_id))

    def _bind_actor(request: Any, source: Any) -> None:
        captured["bind_actor"].append((request, source))

    async def _rls(session: Any, org_id: Any) -> None:
        captured["rls"].append((session, org_id))

    async def _dispatch(**kwargs: Any) -> bool:
        captured["dispatch"].append(kwargs)
        return True

    async def _ingest(session: Any, **kwargs: Any) -> ToolEventOutcome:
        captured["ingest"].append(kwargs)
        return outcome

    monkeypatch.setattr(tool_events, "bind_audit_org", _bind_org)
    monkeypatch.setattr(tool_events, "bind_audit_actor_source", _bind_actor)
    monkeypatch.setattr(tool_events, "set_rls_org", _rls)
    monkeypatch.setattr(tool_events, "dispatch_stream_unavailable_alert", _dispatch)
    monkeypatch.setattr(tool_events, "ingest_tool_event", _ingest)
    return captured


def _credential(org_id: uuid.UUID, run_id: uuid.UUID) -> Any:
    return SimpleNamespace(organisation_id=org_id, run_id=run_id)


async def test_route_accepts_and_returns_reported_response(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _setup(monkeypatch, _outcome(stream_unavailable=True))
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    request = SimpleNamespace()
    session = _Session()

    response = await tool_events.ingest_run_tool_event(
        run_id,
        _event(),
        cast(Any, request),
        credential=cast(Any, _credential(org_id, run_id)),
        session=cast(Any, session),
        engine=cast(Any, object()),
    )

    assert response.status == "accepted"
    assert response.call_id == "call-1"
    assert response.seq == 1
    assert response.provenance == "reported"
    assert response.witnessed_via == "opencode@1.2.3/plugin@abc123"
    assert response.stream_unavailable is True
    assert session.begins == 1
    assert captured["bind_org"] == [(request, org_id)]
    assert captured["bind_actor"] == [(request, "authenticated")]
    assert captured["rls"] == [(session, org_id)]
    assert captured["ingest"][0]["org_id"] == org_id
    assert captured["ingest"][0]["run_id"] == run_id
    assert captured["ingest"][0]["call_id"] == "call-1"
    assert captured["ingest"][0]["descriptor"].subject == "git status"
    assert not captured["dispatch"]


async def test_route_returns_duplicate_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, _outcome(status="duplicate"))
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    response = await tool_events.ingest_run_tool_event(
        run_id,
        _event(),
        cast(Any, SimpleNamespace()),
        credential=cast(Any, _credential(org_id, run_id)),
        session=cast(Any, _Session()),
        engine=cast(Any, object()),
    )
    assert response.status == "duplicate"
    assert response.stream_unavailable is False


async def test_route_rejected_event_dispatches_transition_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _setup(
        monkeypatch,
        _outcome(
            status="rejected",
            http_status=409,
            reason="run_terminal",
            unavailable_transitioned=True,
            unavailable_reason="rejection_threshold",
            stream_unavailable=True,
        ),
    )
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc_info:
        await tool_events.ingest_run_tool_event(
            run_id,
            _event(),
            cast(Any, SimpleNamespace()),
            credential=cast(Any, _credential(org_id, run_id)),
            session=cast(Any, _Session()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Tool event rejected: run_terminal"
    assert captured["dispatch"][0]["reason"] == "rejection_threshold"
    assert captured["dispatch"][0]["org_id"] == org_id
    assert captured["dispatch"][0]["run_id"] == run_id
    assert captured["dispatch"][0]["rejected_count"] == 0


async def test_route_rejected_without_reason_uses_unavailable_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _setup(
        monkeypatch,
        _outcome(
            status="rejected",
            http_status=404,
            reason="run_not_found",
            unavailable_transitioned=True,
            unavailable_reason=None,
        ),
    )
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc_info:
        await tool_events.ingest_run_tool_event(
            run_id,
            _event(),
            cast(Any, SimpleNamespace()),
            credential=cast(Any, _credential(org_id, run_id)),
            session=cast(Any, _Session()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 404
    assert captured["dispatch"][0]["reason"] == "unavailable"


async def test_route_rejected_without_transition_does_not_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _setup(
        monkeypatch,
        _outcome(status="rejected", http_status=409, reason="out_of_order"),
    )
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc_info:
        await tool_events.ingest_run_tool_event(
            run_id,
            _event(),
            cast(Any, SimpleNamespace()),
            credential=cast(Any, _credential(org_id, run_id)),
            session=cast(Any, _Session()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 409
    assert not captured["dispatch"]


class _AuditSession:
    def __init__(self) -> None:
        self.begins = 0

    def begin(self) -> _BeginContext:
        self.begins += 1
        return _BeginContext()


def _audit_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/runs/run-1/tool-events",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "root_path": "",
        }
    )


async def test_route_audited_system_dependency_records_success_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route emits its own success audit event (not success_event_inline)."""
    from farna.core import audit_coverage

    appended: list[dict[str, Any]] = []

    async def _append(session: Any, **kwargs: Any) -> None:
        appended.append(kwargs)

    async def _set_rls(session: Any, org_id: Any) -> None:
        return None

    monkeypatch.setattr(audit_coverage, "append_audit_event", _append)
    monkeypatch.setattr(audit_coverage, "set_rls_org", _set_rls)

    route = next(r for r in tool_events.router.routes if getattr(r, "path", "").endswith("/{run_id}/tool-events"))
    assert any(d.dependency is tool_events._guard_tool_event_request for d in route.dependencies)
    dependency = next(d.dependency for d in route.dependencies if d.dependency is not tool_events._guard_tool_event_request)
    org_id = uuid.uuid4()
    request = _audit_request()
    tool_events.bind_audit_org(request, org_id)
    tool_events.bind_audit_actor_source(request, "authenticated")

    gen = dependency(request, session=_AuditSession())
    await gen.__anext__()
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()

    assert len(appended) == 1
    event = appended[0]
    assert event["org_id"] == org_id
    assert event["event_type"] == "api_access_post"
    assert event["resource_type"] == "run"
    assert event["actor_user_id"] is None
    assert event["payload_json"]["outcome"] == "success"
    assert event["payload_json"]["actor_source"] == "authenticated"


class _GuardRequest:
    def __init__(self, body: bytes, *, content_length: str | None = None) -> None:
        self._body = body
        self.headers = {} if content_length is None else {"content-length": content_length}

    async def body(self) -> bytes:
        return self._body


async def test_guard_rejects_oversized_content_length() -> None:
    request = _GuardRequest(b"{}", content_length=str(tool_events.MAX_TOOL_EVENT_REQUEST_BYTES + 1))
    with pytest.raises(HTTPException) as exc_info:
        await tool_events._guard_tool_event_request(cast(Any, request))
    assert exc_info.value.status_code == 413


async def test_guard_rejects_oversized_body_without_content_length() -> None:
    request = _GuardRequest(b"x" * (tool_events.MAX_TOOL_EVENT_REQUEST_BYTES + 1))
    with pytest.raises(HTTPException) as exc_info:
        await tool_events._guard_tool_event_request(cast(Any, request))
    assert exc_info.value.status_code == 413


async def test_guard_accepts_within_limit() -> None:
    request = _GuardRequest(b"{}", content_length="2")
    assert await tool_events._guard_tool_event_request(cast(Any, request)) is None


async def test_guard_ignores_non_numeric_content_length_header() -> None:
    request = _GuardRequest(b"{}", content_length="not-a-number")
    assert await tool_events._guard_tool_event_request(cast(Any, request)) is None


async def test_guard_ignores_non_ascii_digit_content_length_header() -> None:
    request = _GuardRequest(b"{}", content_length="²")
    assert await tool_events._guard_tool_event_request(cast(Any, request)) is None


def test_tool_event_route_attaches_the_body_size_guard() -> None:
    route = next(r for r in tool_events.router.routes if getattr(r, "path", "").endswith("/{run_id}/tool-events"))
    assert any(d.dependency is tool_events._guard_tool_event_request for d in route.dependencies)


def test_oversized_http_tool_event_body_is_rejected_with_413() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(tool_events.router)
    body = "{" + '"pad": "' + ("x" * (tool_events.MAX_TOOL_EVENT_REQUEST_BYTES + 1)) + '"}'
    with TestClient(app) as client:
        response = client.post("/api/v1/runs/3f2a1b2c-9d4e-4b5c-8a1f-123456789abc/tool-events", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 413


async def test_route_rate_limits_per_run_and_does_not_block_other_run(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _setup(monkeypatch, _outcome())
    limiter = tool_events._tool_event_ingest_limiter
    assert limiter.max_keys == tool_events._TOOL_EVENT_INGEST_MAX_KEYS
    limiter.reset()
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    try:
        for _ in range(tool_events._TOOL_EVENT_INGEST_PER_MINUTE):
            await tool_events.ingest_run_tool_event(
                run_id,
                _event(),
                cast(Any, SimpleNamespace()),
                credential=cast(Any, _credential(org_id, run_id)),
                session=cast(Any, _Session()),
                engine=cast(Any, object()),
            )
        with pytest.raises(HTTPException) as exc_info:
            await tool_events.ingest_run_tool_event(
                run_id,
                _event(),
                cast(Any, SimpleNamespace()),
                credential=cast(Any, _credential(org_id, run_id)),
                session=cast(Any, _Session()),
                engine=cast(Any, object()),
            )
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers is not None
        assert exc_info.value.headers.get("Retry-After") == "1"
        assert len(captured["ingest"]) == tool_events._TOOL_EVENT_INGEST_PER_MINUTE

        other_run = uuid.uuid4()
        await tool_events.ingest_run_tool_event(
            other_run,
            _event(),
            cast(Any, SimpleNamespace()),
            credential=cast(Any, _credential(org_id, other_run)),
            session=cast(Any, _Session()),
            engine=cast(Any, object()),
        )
        assert len(captured["ingest"]) == tool_events._TOOL_EVENT_INGEST_PER_MINUTE + 1
    finally:
        limiter.reset()
