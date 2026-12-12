"""FAR-3232: machine-principal and SCIM-channel audit provenance.

SCIM provisions over a shared secret with no human identity, so its audit events
must be actor-less machine events carrying ``principal_kind="machine"`` and the
``scim`` channel marker — never attributed to a fabricated human admin. A
successful mutation writes its event INSIDE its own transaction (so a forced
append failure rolls it back); the ``audited()`` dependency's failure path writes
the attempt on a fresh session with the target resource id and refusal reason.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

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


class TestAuditedSuccessEventInline:
    def _machine_principal(self):
        from farna.auth.jwt import TenantPrincipal

        return TenantPrincipal(
            username="scim",
            organisation_id=_ORG_ID,
            account_id=uuid.UUID(int=0),
            org_role="admin",
            principal_kind=KIND_MACHINE,
            audit_channel="scim",
        )

    def _client(self, *, handler_raises: bool) -> tuple[TestClient, AsyncMock]:
        app = FastAPI()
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
                        fail_closed=True,
                        success_event_inline=True,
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
            request.state.audit_no_change = False
            return {"ok": "true"}

        return TestClient(app), session

    def test_success_does_not_append_the_success_event_twice(self) -> None:
        client, _session = self._client(handler_raises=False)
        with patch("farna.core.audit_coverage.append_audit_event_isolated", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 200
        append.assert_not_called()

    def test_failure_records_a_machine_attempt_with_resource_and_reason(self) -> None:
        client, _session = self._client(handler_raises=True)
        with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as append:
            resp = client.post("/widgets")
        assert resp.status_code == 404
        append.assert_awaited_once()
        kwargs = append.call_args.kwargs
        assert kwargs["actor_user_id"] is None
        assert kwargs["resource_id"] == _RESOURCE_ID
        payload = kwargs["payload_json"]
        assert payload["outcome"] == "error"
        assert payload["principal_kind"] == KIND_MACHINE
        assert payload["channel"] == "scim"
        assert payload["reason"] == "break_glass_protected"
