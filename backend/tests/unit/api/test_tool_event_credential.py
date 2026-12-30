"""FAR-2086: run-scoped tool-event credential helper unit tests."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials

from farna.api.dependencies import (
    _auth_rejection_reason,
    _is_run_scoped_runner_credential,
    _record_tool_event_auth_rejection,
    _tool_event_run_id,
)
from farna.auth.jwt import TenantPrincipal
from farna.core.guardrails.tool_event_ingest import RejectionRecord


def _principal(**overrides: Any) -> TenantPrincipal:
    values: dict[str, Any] = {
        "username": "run:key",
        "organisation_id": uuid.uuid4(),
        "account_id": uuid.uuid4(),
        "org_role": "runner",
        "via_api_key": True,
        "api_key_id": uuid.uuid4(),
        "api_key_run_id": uuid.uuid4(),
        "api_key_role": "runner",
    }
    values.update(overrides)
    return TenantPrincipal(**values)


def _request(path_params: dict[str, Any]) -> Any:
    return SimpleNamespace(path_params=path_params)


def test_tool_event_run_id_parses_uuid_and_rejects_garbage() -> None:
    run_id = uuid.uuid4()
    assert _tool_event_run_id(_request({"run_id": str(run_id)})) == run_id
    assert _tool_event_run_id(_request({"run_id": "not-a-uuid"})) is None
    assert _tool_event_run_id(_request({})) is None


def test_is_run_scoped_runner_credential_requires_runner_and_run_link() -> None:
    assert _is_run_scoped_runner_credential(_principal()) is True
    assert _is_run_scoped_runner_credential(_principal(via_api_key=False)) is False
    assert _is_run_scoped_runner_credential(_principal(api_key_role="operator")) is False
    assert _is_run_scoped_runner_credential(_principal(org_role="operator")) is False
    assert _is_run_scoped_runner_credential(_principal(api_key_run_id=None)) is False


def test_auth_rejection_reason_classifies_missing_invalid_and_denied() -> None:
    missing = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    denied = HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="denied")
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="mk_x_y"))

    assert _auth_rejection_reason(missing, None) == "missing_credential"
    assert _auth_rejection_reason(missing, creds) == "invalid_credential"
    assert _auth_rejection_reason(denied, creds) == "permission_denied"


class _AsyncContext:
    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc

    async def __aenter__(self) -> None:
        if self._exc is not None:
            raise self._exc

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc

    def begin(self) -> _AsyncContext:
        return _AsyncContext(self._exc)


class _EmptyResult:
    def scalar_one_or_none(self) -> None:
        return None


class _FakeSystemSession(_FakeSession):
    async def execute(self, statement: object) -> _EmptyResult:
        return _EmptyResult()


async def test_record_auth_rejection_skips_unknown_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("record_auth_rejection must not run for an unknown run")

    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.record_auth_rejection", _unexpected)

    result = await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession()),
        system_session=cast(Any, _FakeSystemSession()),
        engine=cast(Any, object()),
        run_id=uuid.uuid4(),
        reason="missing_credential",
        org_id=None,
    )
    assert result is None


async def test_record_auth_rejection_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    with pytest.raises(asyncio.CancelledError):
        await _record_tool_event_auth_rejection(
            session=cast(Any, _FakeSession(exc=asyncio.CancelledError())),
            system_session=cast(Any, _FakeSystemSession()),
            engine=cast(Any, object()),
            run_id=uuid.uuid4(),
            reason="missing_credential",
            org_id=uuid.uuid4(),
        )


async def test_record_auth_rejection_swallows_recording_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    result = await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession(exc=RuntimeError("db down"))),
        system_session=cast(Any, _FakeSystemSession()),
        engine=cast(Any, object()),
        run_id=uuid.uuid4(),
        reason="missing_credential",
        org_id=uuid.uuid4(),
    )
    assert result is None


async def test_record_auth_rejection_dispatches_unavailable_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    async def _record(*args: object, **kwargs: object) -> RejectionRecord:
        return RejectionRecord(
            reason="missing_credential",
            rejected_count=5,
            unavailable_transitioned=True,
            unavailable_reason="rejection_threshold",
        )

    dispatched: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.record_auth_rejection", _record)
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.dispatch_stream_unavailable_alert", _dispatch)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()

    await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession()),
        system_session=cast(Any, _FakeSystemSession()),
        engine=cast(Any, object()),
        run_id=run_id,
        reason="missing_credential",
        org_id=org_id,
    )

    assert len(dispatched) == 1
    assert dispatched[0]["org_id"] == org_id
    assert dispatched[0]["run_id"] == run_id
    assert dispatched[0]["reason"] == "rejection_threshold"
    assert dispatched[0]["rejected_count"] == 5
