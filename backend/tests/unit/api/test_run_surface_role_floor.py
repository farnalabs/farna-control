"""The role floor behind every action on the run and HITL review pages.

The frontend (``useRunSurfacePermissions``) only decides which controls are
offered; these tests pin that the server refuses the same roles on its own.
Each case asserts the refusal names the role requirement, so a 403 raised for
some other reason cannot pass.
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api import dependencies as api_dependencies
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_RUN = f"/api/v1/runs/{_RUN_ID}"
_GATE = f"{_RUN}/hitl/gate-1"


def _requires(permission: str, role: str) -> str:
    return f"Permission '{permission}' requires '{role}' role"


_APPROVE_REFUSAL = _requires("hitl.approve", "operator")

# (path, body, expected refusal)
_OPERATOR_ACTIONS = {
    "approve": (f"{_GATE}/approve", {"claim_token": "tok"}, _APPROVE_REFUSAL),
    "approve_with_modification": (
        f"{_GATE}/approve-with-modification",
        {"claim_token": "tok", "modified_output": {"comment": "x"}},
        _APPROVE_REFUSAL,
    ),
    "reject": (f"{_GATE}/reject", {"claim_token": "tok", "reason": "no"}, _requires("hitl.reject", "operator")),
    "deliver_manual": (
        f"{_GATE}/deliver-manual",
        {"claim_token": "tok", "output": {"comment": "x"}},
        _requires("hitl.deliver_manual", "operator"),
    ),
    "submit_manual": (
        f"{_RUN}/manual/node-a/submit",
        {"claim_token": "tok", "output": {"comment": "x"}},
        _APPROVE_REFUSAL,
    ),
    "observe_node": (f"{_RUN}/nodes/node-a/observe", None, "Only operators and admins can observe nodes"),
    "recover_node": (
        f"{_RUN}/nodes/node-a/recover",
        {"input_data": None},
        "Only operators and admins can recover nodes",
    ),
    "guardrail_override": (
        f"{_RUN}/guardrail-override",
        {"input_data": {}},
        "Only operators and admins can override guardrail blocks",
    ),
}

_RUNNER_ACTIONS = {
    "claim": (f"{_GATE}/claim", {"expiry_minutes": 15}, _requires("hitl.claim", "runner")),
    "cancel": (f"{_RUN}/cancel", None, _requires("run.cancel", "runner")),
    "rerun": (f"{_RUN}/rerun", None, _requires("run.trigger", "runner")),
    "reveal_prompt": (f"{_RUN}/nodes/node-a/prompt/reveal", None, _requires("run.output", "runner")),
}


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
        redis_url="redis://localhost:6379/0",
    )


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_plan_context] = lambda: plan
    app.dependency_overrides[get_db_session] = lambda: configure_mock_session(AsyncMock())
    app.dependency_overrides[_get_engine] = MagicMock
    with patch.object(api_dependencies, "resolve_authz_enforce", AsyncMock(return_value=True)):
        yield TestClient(app)
    app.dependency_overrides.clear()


def _sign_in(role: str) -> None:
    principal = TenantPrincipal(
        username=role,
        organisation_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        account_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal


@pytest.mark.parametrize("action", [*_RUNNER_ACTIONS, *_OPERATOR_ACTIONS])
def test_a_viewer_is_refused_every_run_and_review_action(client: TestClient, action: str) -> None:
    path, body, refusal = {**_RUNNER_ACTIONS, **_OPERATOR_ACTIONS}[action]
    _sign_in("viewer")

    response = client.post(path, json=body)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == refusal


@pytest.mark.parametrize("action", list(_OPERATOR_ACTIONS))
def test_a_runner_is_refused_every_review_decision(client: TestClient, action: str) -> None:
    path, body, refusal = _OPERATOR_ACTIONS[action]
    _sign_in("runner")

    response = client.post(path, json=body)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == refusal
