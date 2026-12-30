"""FAR-2086: run-scoped tool-event credential helper unit tests."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

from fastapi import HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials

from farna.api.dependencies import (
    _auth_rejection_reason,
    _is_run_scoped_runner_credential,
    _tool_event_run_id,
)
from farna.auth.jwt import TenantPrincipal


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
