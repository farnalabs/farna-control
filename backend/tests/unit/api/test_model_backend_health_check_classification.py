from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.models.model_backend import ModelBackend
from farna.model_backends.base import HealthResult
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_BACKEND_ID = uuid.uuid4()


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=Fernet.generate_key().decode(),
        admin_password="testpass",
    )


def _backend(settings: Settings) -> ModelBackend:
    now = datetime.now(UTC)
    mb = ModelBackend(
        id=_BACKEND_ID,
        organisation_id=_ORG_ID,
        name="test-backend",
        display_name="Test Backend",
        provider="openai",
        model_id="gpt-4o",
        credentials_ciphertext=Fernet(settings.fernet_key.encode()).encrypt(b"sk-test"),
        default_params={},
        visibility="org",
        tier="native",
        account_id=_USER_ID,
    )
    mb.created_at = now
    mb.updated_at = now
    mb.last_health_check_at = now
    mb.last_health_check_error = None
    return mb


def _mock_session(mb: ModelBackend) -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.get = AsyncMock(return_value=mb)
    return session


def _client(settings: Settings, mb: ModelBackend, role: str = "admin") -> Generator[TestClient, None, None]:
    session = _mock_session(mb)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def health_client() -> Generator[tuple[TestClient, ModelBackend], None, None]:
    settings = _settings()
    mb = _backend(settings)
    with (
        patch("farna.api.routes.model_backends.get_model_backend", new=AsyncMock(return_value=mb)),
        patch("farna.api.routes.model_backends.set_rls_org"),
        patch("farna.api.routes.model_backends.set_rls_user_context"),
        patch("farna.api.routes.model_backends.create_secrets_backend", return_value=AsyncMock()),
    ):
        client = _client(settings, mb)
        actual = next(client)
        try:
            yield actual, mb
        finally:
            client.close()


@pytest.mark.parametrize(
    ("detail", "expected_reason"),
    [
        ("401 Incorrect API key provided", "invalid_credentials"),
        ("429 rate limit exceeded", "rate_limited"),
        ("404 model not found", "model_not_found"),
        ("Connection refused", "unreachable"),
        ("Health check timed out", "timeout"),
        ("unexpected provider failure", "unknown"),
    ],
)
def test_health_check_endpoint_classifies_unhealthy_result(
    health_client: tuple[TestClient, ModelBackend],
    detail: str,
    expected_reason: str,
) -> None:
    client, _ = health_client
    with patch(
        "farna.api.routes.model_backends._run_health_check_on_save",
        new=AsyncMock(return_value=("unhealthy", detail)),
    ):
        resp = client.post(f"/api/v1/model-backends/{_BACKEND_ID}/health-check")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "unhealthy"
    assert body["detail"] == detail
    assert body["reason_code"] == expected_reason


def test_health_check_endpoint_has_no_reason_code_for_healthy_result(
    health_client: tuple[TestClient, ModelBackend],
) -> None:
    client, _ = health_client
    with patch(
        "farna.api.routes.model_backends._run_health_check_on_save",
        new=AsyncMock(return_value=("ok", None)),
    ):
        resp = client.post(f"/api/v1/model-backends/{_BACKEND_ID}/health-check")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["reason_code"] is None


def test_health_check_endpoint_returns_not_applicable_without_reason_code(
    health_client: tuple[TestClient, ModelBackend],
) -> None:
    client, _ = health_client
    with patch(
        "farna.api.routes.model_backends._run_health_check_on_save",
        new=AsyncMock(return_value=("not_applicable", None)),
    ):
        resp = client.post(f"/api/v1/model-backends/{_BACKEND_ID}/health-check")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "not_applicable"
    assert body["reason_code"] is None


def test_health_check_endpoint_refuses_viewer(health_client: tuple[TestClient, ModelBackend]) -> None:
    settings = _settings()
    mb = _backend(settings)
    with (
        patch("farna.api.routes.model_backends.get_model_backend", new=AsyncMock(return_value=mb)),
        patch("farna.api.routes.model_backends.set_rls_org"),
        patch("farna.api.routes.model_backends.set_rls_user_context"),
        patch("farna.api.routes.model_backends.create_secrets_backend", return_value=AsyncMock()),
    ):
        client = _client(settings, mb, role="viewer")
        actual = next(client)
        try:
            resp = actual.post(f"/api/v1/model-backends/{_BACKEND_ID}/health-check")
        finally:
            client.close()

    assert resp.status_code == 403


def test_health_check_endpoint_classifies_when_persist_mock_returns_a_plain_tuple(
    health_client: tuple[TestClient, ModelBackend],
) -> None:
    client, _ = health_client
    with patch(
        "farna.api.routes.model_backends._run_health_check_on_save_and_persist",
        new=AsyncMock(return_value=("unhealthy", "429 rate limit exceeded")),
    ):
        resp = client.post(f"/api/v1/model-backends/{_BACKEND_ID}/health-check")

    assert resp.status_code == 200
    assert resp.json()["reason_code"] == "rate_limited"


@pytest.mark.asyncio
async def test_bounded_health_check_uses_provider_status_code_for_reason() -> None:
    from farna.api.routes import model_backends

    fake = AsyncMock()
    fake.health_check = AsyncMock(return_value=HealthResult(ok=False, detail="", status_code=403))
    with patch("farna.api.routes.model_backends._build_backend", return_value=fake):
        outcome = await model_backends._run_health_check_on_save("openai", "gpt-4o", "sk-test", {})

    assert outcome.status == "unhealthy"
    assert outcome.reason_code == "invalid_credentials"


@pytest.mark.asyncio
async def test_bounded_health_check_classifies_provider_timeout() -> None:
    from farna.api.routes import model_backends

    fake = AsyncMock()
    fake.health_check = AsyncMock(side_effect=TimeoutError())
    with patch("farna.api.routes.model_backends._build_backend", return_value=fake):
        outcome = await model_backends._run_health_check_on_save("openai", "gpt-4o", "sk-test", {})

    assert outcome.status == "unhealthy"
    assert outcome.detail == "Health check timed out"
    assert outcome.reason_code == "timeout"
