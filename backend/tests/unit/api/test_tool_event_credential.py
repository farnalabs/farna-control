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


async def test_record_auth_rejection_skips_unauthenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unauthenticated rejections write no target-org row and use the system audit path."""
    from farna.core.guardrails import tool_event_ingest

    recorded: list[dict[str, Any]] = []

    async def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("record_auth_rejection must not run without an authenticated org")

    async def _system_audit(**kwargs: Any) -> bool:
        recorded.append(kwargs)
        return True

    monkeypatch.setattr(tool_event_ingest, "record_auth_rejection", _unexpected)
    monkeypatch.setattr(tool_event_ingest, "record_unauthenticated_auth_rejection", _system_audit)
    run_id = uuid.uuid4()
    result = await _record_tool_event_auth_rejection(
        session=cast(Any, _FailingBeginSession()),
        engine=cast(Any, object()),
        run_id=run_id,
        reason="missing_credential",
        principal_org_id=None,
    )
    assert result is None
    assert recorded == [{"run_id": run_id, "reason": "missing_credential"}]


class _FailingBeginSession:
    def begin(self) -> _AsyncContext:
        raise AssertionError("an unauthenticated rejection must not open a write transaction")


async def test_record_auth_rejection_skips_unknown_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("record_auth_rejection must not run for an unknown run")

    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.record_auth_rejection", _unexpected)
    result = await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession()),
        engine=cast(Any, object()),
        run_id=uuid.uuid4(),
        reason="missing_credential",
        principal_org_id=uuid.uuid4(),
    )
    assert result is None


async def test_record_auth_rejection_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    with pytest.raises(asyncio.CancelledError):
        await _record_tool_event_auth_rejection(
            session=cast(Any, _FakeSession(exc=asyncio.CancelledError())),
            engine=cast(Any, object()),
            run_id=uuid.uuid4(),
            reason="missing_credential",
            principal_org_id=uuid.uuid4(),
        )


async def test_record_auth_rejection_swallows_recording_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    result = await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession(exc=RuntimeError("db down"))),
        engine=cast(Any, object()),
        run_id=uuid.uuid4(),
        reason="missing_credential",
        principal_org_id=uuid.uuid4(),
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
        engine=cast(Any, object()),
        run_id=run_id,
        reason="missing_credential",
        principal_org_id=org_id,
    )

    assert len(dispatched) == 1
    assert dispatched[0]["org_id"] == org_id
    assert dispatched[0]["run_id"] == run_id
    assert dispatched[0]["reason"] == "rejection_threshold"
    assert dispatched[0]["rejected_count"] == 5


async def test_record_auth_rejection_does_not_dispatch_for_non_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    async def _record(*args: object, **kwargs: object) -> RejectionRecord:
        return RejectionRecord(
            reason="missing_credential",
            rejected_count=1,
            unavailable_transitioned=False,
            unavailable_reason=None,
        )

    dispatched: list[dict[str, Any]] = []

    async def _dispatch(**kwargs: Any) -> bool:
        dispatched.append(kwargs)
        return True

    monkeypatch.setattr("farna.db.rls.set_rls_org", _noop)
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.record_auth_rejection", _record)
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.dispatch_stream_unavailable_alert", _dispatch)

    await _record_tool_event_auth_rejection(
        session=cast(Any, _FakeSession()),
        engine=cast(Any, object()),
        run_id=uuid.uuid4(),
        reason="missing_credential",
        principal_org_id=uuid.uuid4(),
    )

    assert not dispatched


def _check():
    from farna.api.dependencies import require_run_scoped_tool_event_credential

    dep = require_run_scoped_tool_event_credential()
    return dep.dependency


def test_dependency_uses_dedicated_tool_event_permission_key() -> None:
    from farna.api.dependencies import require_run_scoped_tool_event_credential

    dep = require_run_scoped_tool_event_credential()
    assert dep.permission == "tool_event.ingest"
    assert dep.permission_kind == "run_scoped"
    assert dep.min_role == "runner"


class _RecordingRejections:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


async def test_dependency_rejects_invalid_run_id_before_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": "bad"}),
            credentials=None,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 422
    assert not recorded.calls


async def test_dependency_missing_credential_records_no_target_org(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    called: list[str] = []

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        called.append("current")
        raise AssertionError("no credential should not call the resolver")

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    run_id = uuid.uuid4()
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": str(run_id)}),
            credentials=None,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 401
    assert not called
    assert len(recorded.calls) == 1
    assert recorded.calls[0]["reason"] == "missing_credential"
    assert recorded.calls[0]["principal_org_id"] is None


async def test_dependency_invalid_credential_records_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad token")

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    run_id = uuid.uuid4()
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="mk_bad"))
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": str(run_id)}),
            credentials=creds,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 401
    assert recorded.calls[0]["reason"] == "invalid_credential"
    assert recorded.calls[0]["principal_org_id"] is None


async def test_dependency_permission_denied_writes_no_run_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    principal = _principal(org_role="viewer", api_key_role="viewer")

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        return principal

    async def _deny(*args: object, **kwargs: object) -> None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="denied")

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", _deny)
    run_id = uuid.uuid4()
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="tok"))
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": str(run_id)}),
            credentials=creds,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 403
    assert not recorded.calls


async def test_dependency_rejects_non_run_scoped_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    principal = _principal(org_role="admin", via_api_key=False, api_key_run_id=None, api_key_role=None)

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        return principal

    async def _allow(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", _allow)
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="tok"))
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": str(uuid.uuid4())}),
            credentials=creds,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 403
    assert recorded.calls[0]["reason"] == "not_run_scoped_runner_credential"
    assert recorded.calls[0]["principal_org_id"] == principal.organisation_id


async def test_dependency_rejects_credential_for_another_run(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    principal = _principal()

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        return principal

    async def _allow(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", _allow)
    target_run = principal.api_key_run_id
    assert target_run is not None
    other_run = uuid.uuid4()
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="tok"))
    with pytest.raises(HTTPException) as exc_info:
        await _check()(
            _request({"run_id": str(other_run)}),
            credentials=creds,
            settings=SimpleNamespace(),
            session=cast(Any, _FakeSession()),
            engine=cast(Any, object()),
        )
    assert exc_info.value.status_code == 409
    assert recorded.calls[0]["reason"] == "credential_run_mismatch"
    assert recorded.calls[0]["principal_org_id"] == principal.organisation_id


async def test_dependency_accepts_bound_run_scoped_runner_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = _RecordingRejections()
    principal = _principal()
    assert principal.api_key_run_id is not None

    async def _current(*args: object, **kwargs: object) -> TenantPrincipal:
        return principal

    async def _allow(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("farna.api.dependencies._record_tool_event_auth_rejection", recorded)
    monkeypatch.setattr("farna.api.dependencies.get_current_tenant_user_or_api_key", _current)
    monkeypatch.setattr("farna.api.dependencies._assert_tenant_permission", _allow)
    creds = cast(HTTPAuthorizationCredentials, SimpleNamespace(scheme="Bearer", credentials="tok"))
    credential = await _check()(
        _request({"run_id": str(principal.api_key_run_id)}),
        credentials=creds,
        settings=SimpleNamespace(),
        session=cast(Any, _FakeSession()),
        engine=cast(Any, object()),
    )
    assert credential.organisation_id == principal.organisation_id
    assert credential.run_id == principal.api_key_run_id
    assert credential.principal is principal
    assert not recorded.calls
