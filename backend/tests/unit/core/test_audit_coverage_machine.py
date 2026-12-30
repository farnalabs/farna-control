"""FAR-3232: machine-principal and SCIM-channel audit provenance.

SCIM provisions over a shared secret with no human identity, so its audit events
must be actor-less machine events carrying ``principal_kind="machine"`` and the
``scim`` channel marker — never attributed to a fabricated human admin. A
successful mutation writes its event INSIDE its own transaction (so a forced
append failure rolls it back); the ``audited()`` dependency's failure path writes
the attempt on a fresh session with the target resource id and refusal reason.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.responses import Response

from farna.auth.jwt import CLIENT_KIND_PROGRAMMATIC, TenantPrincipal
from farna.core import audit_coverage
from farna.core.audit_coverage import (
    append_machine_audit_event,
    audit_session,
    audited,
    bind_audit_reason,
    bind_audit_resource,
)
from farna.core.principals import KIND_MACHINE
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RESOURCE_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")


def _request() -> MagicMock:
    request = MagicMock()
    request.method = "POST"
    request.url = SimpleNamespace(path="/scim/v2/Users")
    return request


class TestAppendMachineAuditEvent:
    async def test_writes_an_actorless_machine_event(self) -> None:
        session = AsyncMock()
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            await append_machine_audit_event(
                session,
                request=_request(),
                organisation_id=_ORG_ID,
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                channel="scim",
            )
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["org_id"] == _ORG_ID
        assert kwargs["event_type"] == "scim_user_created"
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_type"] == "scim_user"
        assert kwargs["resource_id"] == _RESOURCE_ID
        payload = kwargs["payload_json"]
        assert payload["principal_kind"] == KIND_MACHINE
        assert payload["channel"] == "scim"
        assert payload["outcome"] == "success"
        assert "actor" not in payload

    async def test_carries_the_request_correlation_id(self) -> None:
        """FAR-3661: the audit row request_id is the request's correlation id."""
        request = _request()
        request.state.request_id = "rid-machine-123"
        session = AsyncMock()
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=_ORG_ID,
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                channel="scim",
            )
        assert append.call_args.kwargs["request_id"] == "rid-machine-123"

    async def test_refusal_outcome_and_extra_payload_are_recorded(self) -> None:
        """FAR-3661: the same helper records a refused request's error outcome."""
        request = _request()
        request.state.request_id = "rid-refusal-9"
        session = AsyncMock()
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=_ORG_ID,
                event_type="scim_request_rejected",
                resource_type="scim_resource",
                resource_id=None,
                channel="scim",
                outcome="error",
                extra_payload={"status": "404"},
            )
        kwargs = append.call_args.kwargs
        assert kwargs["payload_json"]["outcome"] == "error"
        assert kwargs["payload_json"]["status"] == "404"
        assert kwargs["request_id"] == "rid-refusal-9"


class TestAuditedSuccessEventInline:
    def _machine_principal(self):
        from farna.auth.jwt import TenantPrincipal

        return TenantPrincipal(
            username="scim",
            organisation_id=_ORG_ID,
            account_id=uuid.UUID(int=0),
            org_role="admin",
            principal_kind=KIND_MACHINE,
            client_kind="scim",
        )

    def _client(
        self,
        *,
        handler_raises: bool,
        inline: bool = True,
        fail_closed: bool = True,
        no_change: bool = False,
        captured_markers: list[object] | None = None,
    ) -> tuple[TestClient, AsyncMock]:
        app = FastAPI()

        @app.middleware("http")
        async def _correlation(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.request_id = "rid-audited-77"
            try:
                response = await call_next(request)
            finally:
                if captured_markers is not None:
                    captured_markers.append(getattr(request.state, "scim_audit_recorded", None))
            return response

        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)

        async def _session() -> AsyncGenerator[AsyncMock, None]:
            yield session

        async def _principal():
            return self._machine_principal()

        app.dependency_overrides[audit_session] = _session

        @app.post(
            "/widgets",
            dependencies=[
                Depends(
                    audited(
                        "scim_user_updated",
                        "scim_user",
                        principal_dep=_principal,
                        fail_closed=fail_closed,
                        success_event_inline=inline,
                    ),
                    scope="function",
                )
            ],
        )
        async def _handler(request: Request) -> dict[str, str]:  # pragma: no cover - body via TestClient
            bind_audit_resource(request, _RESOURCE_ID)
            bind_audit_reason(request, "break_glass_protected")
            if handler_raises:
                raise HTTPException(status_code=404, detail="not found")
            request.state.audit_no_change = no_change
            return {"ok": "true"}

        return TestClient(app), session

    def test_success_does_not_append_the_success_event_twice(self) -> None:
        client, _session = self._client(handler_raises=False)
        with patch("farna.core.audit_coverage.append_audit_event_isolated", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 200
        append.assert_not_called()

    def test_success_non_inline_records_a_machine_event_and_marks_the_request(self) -> None:
        from farna.core.audit_coverage import _mark_request_audited

        client, _session = self._client(handler_raises=False, inline=False)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 200
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_id"] == _RESOURCE_ID
        assert kwargs["request_id"] == "rid-audited-77"
        assert kwargs["payload_json"]["outcome"] == "success"

        class _StateBlocker:
            @property
            def state(self) -> object:
                raise AttributeError("state unavailable")

        _mark_request_audited(_StateBlocker())  # type: ignore[arg-type]

    def test_success_no_change_skips_the_success_event(self) -> None:
        client, _session = self._client(handler_raises=False, inline=False, no_change=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 200
        append.assert_not_called()

    def test_success_machine_append_failure_does_not_mark_the_request_audited(self) -> None:
        """FAR-3661: a logged append failure is not an audit event."""
        captured: list[object] = []
        client, _session = self._client(
            handler_raises=False,
            inline=False,
            fail_closed=False,
            captured_markers=captured,
        )
        with patch(
            "farna.core.audit_coverage.append_audit_event",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            resp = client.post("/widgets")
        assert resp.status_code == 200
        assert captured == [None]

    def test_failure_machine_append_failure_does_not_mark_the_request_audited(self) -> None:
        """FAR-3661: the error path also marks only after a successful append."""
        captured: list[object] = []
        client, _session = self._client(handler_raises=True, captured_markers=captured)
        with patch(
            "farna.core.audit_coverage.append_audit_event",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            resp = client.post("/widgets")
        assert resp.status_code == 404
        assert captured == [None]

    def test_failure_records_a_machine_attempt_with_resource_and_reason(self) -> None:
        client, _session = self._client(handler_raises=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 404
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_id"] == _RESOURCE_ID
        assert kwargs["request_id"] == "rid-audited-77"
        payload = kwargs["payload_json"]
        assert payload["outcome"] == "error"
        assert payload["principal_kind"] == KIND_MACHINE
        assert payload["channel"] == "scim"
        assert payload["reason"] == "break_glass_protected"


def _bare_request() -> SimpleNamespace:
    """A request double whose ``state`` is an inspectable namespace."""
    return SimpleNamespace(method="POST", url=SimpleNamespace(path="/scim/v2/Users"), state=SimpleNamespace())


def _machine_principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="scim",
        organisation_id=_ORG_ID,
        account_id=uuid.UUID(int=0),
        org_role="admin",
        principal_kind=KIND_MACHINE,
        client_kind="scim",
    )


def _human_principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="human",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
    )


class TestAuditBindingHelpers:
    def test_bind_audit_resource_ignores_none(self) -> None:
        request = _bare_request()
        audit_coverage.bind_audit_resource(request, None)
        assert not hasattr(request.state, "audit_resource_id")

    def test_bind_audit_resource_stringifies_a_uuid(self) -> None:
        request = _bare_request()
        audit_coverage.bind_audit_resource(request, _RESOURCE_ID)
        assert request.state.audit_resource_id == str(_RESOURCE_ID)

    def test_bind_audit_reason_ignores_none_blank_and_non_str(self) -> None:
        request = _bare_request()
        audit_coverage.bind_audit_reason(request, None)
        audit_coverage.bind_audit_reason(request, "   ")
        audit_coverage.bind_audit_reason(request, 123)  # type: ignore[arg-type]
        assert not hasattr(request.state, "audit_reason")

    def test_bind_audit_reason_keeps_a_non_blank_string(self) -> None:
        request = _bare_request()
        audit_coverage.bind_audit_reason(request, "break_glass_protected")
        assert request.state.audit_reason == "break_glass_protected"

    def test_resolve_audit_resource_covers_every_shape(self, caplog: pytest.LogCaptureFixture) -> None:
        request = _bare_request()
        request.state.audit_resource_id = _RESOURCE_ID
        assert audit_coverage._resolve_audit_resource(request) == _RESOURCE_ID
        request.state.audit_resource_id = str(_RESOURCE_ID)
        assert audit_coverage._resolve_audit_resource(request) == _RESOURCE_ID
        request.state.audit_resource_id = 123
        assert audit_coverage._resolve_audit_resource(request) is None
        request.state.audit_resource_id = "not-a-uuid"
        with caplog.at_level("WARNING", logger="farna.core.audit_coverage"):
            assert audit_coverage._resolve_audit_resource(request) is None
        assert "not a UUID" in caplog.text

    def test_resolve_audit_reason_covers_every_shape(self) -> None:
        request = _bare_request()
        assert audit_coverage._resolve_audit_reason(request) is None
        request.state.audit_reason = 123
        assert audit_coverage._resolve_audit_reason(request) is None
        request.state.audit_reason = "  "
        assert audit_coverage._resolve_audit_reason(request) is None
        request.state.audit_reason = "why"
        assert audit_coverage._resolve_audit_reason(request) == "why"

    def test_is_machine_distinguishes_the_kind(self) -> None:
        assert audit_coverage._is_machine(_machine_principal()) is True
        assert audit_coverage._is_machine(_human_principal()) is False

    def test_audit_actor_id_is_null_for_machine(self) -> None:
        assert audit_coverage._audit_actor_id(_machine_principal()) is None
        assert audit_coverage._audit_actor_id(_human_principal()) == _ACCOUNT_ID

    def test_bind_principal_kind_accepts_machine(self) -> None:
        request = _bare_request()
        audit_coverage.bind_principal_kind(request, KIND_MACHINE)
        assert request.state.principal_kind == KIND_MACHINE

    def test_coarse_payload_machine_uses_client_kind_as_channel(self) -> None:
        principal = replace(_machine_principal(), client_kind=CLIENT_KIND_PROGRAMMATIC)
        payload = audit_coverage._coarse_payload(_bare_request(), "success", principal)
        assert payload["principal_kind"] == KIND_MACHINE
        assert payload["channel"] == CLIENT_KIND_PROGRAMMATIC


class TestLenientMachineAppend:
    async def test_swallows_and_logs_a_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock(side_effect=RuntimeError("db down"))), caplog.at_level("WARNING", logger="farna.core.audit_coverage"):
            emitted = await audit_coverage._append_machine_isolated_lenient(
                session,
                _machine_principal(),
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                payload={},
                log_key="scim.audit.append_failed",
            )
        assert emitted is False
        assert "scim.audit.append_failed" in caplog.text

    async def test_reports_success_when_the_append_completes(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()):
            emitted = await audit_coverage._append_machine_isolated_lenient(
                session,
                _machine_principal(),
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                payload={},
                log_key="scim.audit.append_failed",
            )
        assert emitted is True

    async def test_propagates_cancellation(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock(side_effect=asyncio.CancelledError())), pytest.raises(asyncio.CancelledError):
            await audit_coverage._append_machine_isolated_lenient(
                session,
                _machine_principal(),
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=None,
                payload={},
                log_key="scim.audit.append_failed",
            )


class TestEmitFailClosed:
    async def test_machine_principal_is_actorless_without_user_context(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        with (
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append,
            patch("farna.core.audit_coverage.set_rls_user_context", new=AsyncMock()) as set_ctx,
        ):
            await audit_coverage._emit(
                session=session,
                principal=_machine_principal(),
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                payload={},
                fail_closed=True,
            )
        set_ctx.assert_not_awaited()
        assert append.call_args.kwargs["actor_user_id"] is None

    async def test_human_principal_gets_a_user_rls_context(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        with (
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()),
            patch("farna.core.audit_coverage.set_rls_user_context", new=AsyncMock()) as set_ctx,
        ):
            await audit_coverage._emit(
                session=session,
                principal=_human_principal(),
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=None,
                payload={},
                fail_closed=True,
            )
        set_ctx.assert_awaited_once()


class TestMachineAppendReclassification:
    async def test_integrity_error_becomes_a_sqlalchemy_error(self) -> None:
        """A constraint failure inside the evidence append is not a caller conflict."""
        with (
            patch(
                "farna.core.audit_coverage.append_audit_event",
                new=AsyncMock(side_effect=IntegrityError("stmt", None, Exception("boom"))),
            ),
            pytest.raises(SQLAlchemyError) as excinfo,
        ):
            await append_machine_audit_event(
                AsyncMock(),
                request=_bare_request(),  # type: ignore[arg-type]
                organisation_id=_ORG_ID,
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=_RESOURCE_ID,
                channel="scim",
            )
        assert not isinstance(excinfo.value, IntegrityError)
