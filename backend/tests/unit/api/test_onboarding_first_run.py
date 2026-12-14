"""Route-level tests for GET /api/v1/onboarding/first-run."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.core.first_run import FirstRunReadiness, RunnerReadiness
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.api.route_introspection import CREDENTIAL_ANY, get_all_apiroutes, get_credential_kind

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PATH = "/api/v1/onboarding/first-run"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_mock_session() -> AsyncMock:
    return configure_mock_session(AsyncMock())


@pytest.fixture
def read_model() -> FirstRunReadiness:
    return FirstRunReadiness(
        model_backend_configured=False,
        pipeline_exists=False,
        successful_terminal_run_exists=False,
        runner_readiness=RunnerReadiness(
            state="unknown",
            runner="Bundled Runner (Docker)",
            reason="not probed yet",
            fix="open the Runners page",
        ),
        actionable_steps=["model_backend", "pipeline"],
        dismissed=False,
        should_show=True,
    )


@pytest.fixture
def client(read_model: FirstRunReadiness) -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    async def override_principal() -> TenantPrincipal:
        return TenantPrincipal(username="admin", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_tenant_user_or_api_key] = override_principal
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    with (
        patch("farna.api.routes.onboarding.docker_engine_configured", return_value=False),
        patch("farna.api.routes.onboarding.build_first_run_readiness", AsyncMock(return_value=read_model)),
    ):
        yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_first_run_readiness_returns_the_per_step_contract(client: TestClient) -> None:
    response = client.get(_PATH)

    assert response.status_code == 200
    body = response.json()
    assert body["model_backend_configured"] is False
    assert body["pipeline_exists"] is False
    assert body["successful_terminal_run_exists"] is False
    assert body["actionable_steps"] == ["model_backend", "pipeline"]
    assert body["dismissed"] is False
    assert body["should_show"] is True
    assert body["runner_readiness"] == {
        "state": "unknown",
        "runner": "Bundled Runner (Docker)",
        "reason": "not probed yet",
        "fix": "open the Runners page",
        "required_for_first_run": False,
    }


def test_first_run_readiness_preserves_a_hidden_wizard(client: TestClient, read_model: FirstRunReadiness) -> None:
    read_model.should_show = False
    read_model.actionable_steps = []
    read_model.dismissed = True

    response = client.get(_PATH)

    assert response.status_code == 200
    body = response.json()
    assert body["should_show"] is False
    assert body["dismissed"] is True
    assert not body["actionable_steps"]


def test_first_run_readiness_requires_a_credential(unauth_client: TestClient) -> None:
    response = unauth_client.get(_PATH)

    assert response.status_code == 401


def test_first_run_readiness_accepts_an_api_key_credential() -> None:
    route = next(route for route in get_all_apiroutes(app) if route.path == _PATH)

    assert get_credential_kind(route) == CREDENTIAL_ANY
