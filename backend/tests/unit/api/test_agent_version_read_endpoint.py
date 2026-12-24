from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import agents as agents_module
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
_AGENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")
_VERSION_ID = uuid.UUID("00000000-0000-4000-8000-000000000004")
_PARENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000005")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _agent(organisation_id: uuid.UUID = _ORG_ID) -> SimpleNamespace:
    return SimpleNamespace(id=_AGENT_ID, organisation_id=organisation_id, name="PR Reviewer")


def _version(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": _VERSION_ID,
        "agent_id": _AGENT_ID,
        "organisation_id": _ORG_ID,
        "version_no": 3,
        "status": "published",
        "kind": "harness",
        "parent_version_id": _PARENT_ID,
        "harness": "opencodev1",
        "model_class": "builder",
        "resolved_digest": "a" * 64,
        "bundle_digest": "b" * 64,
        "source": "authored",
        "required_environment_capabilities": ["harness:opencodev1"],
        "published_at": _NOW,
        "prompt_template": "should not be exposed",
        "resolved_json": {"secretRefs": [{"vaultKey": "leaked"}]},
        "bundle_text": '{"files":[]}',
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _session() -> AsyncMock:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _client(role: str | None = "viewer") -> Generator[TestClient, None, None]:
    session = _session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_plan_context] = lambda: plan
    if role is not None:
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
            username="viewer",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role=role,
        )
        app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
            username="viewer",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role=role,
        )
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    yield from _client("viewer")


@pytest.fixture
def unauthenticated_client() -> Generator[TestClient, None, None]:
    yield from _client(None)


def _get(client: TestClient) -> object:
    return client.get(f"/api/v1/agents/{_AGENT_ID}/versions/{_VERSION_ID}")


def test_viewer_reads_exact_version_metadata_without_secret_or_content_fields(viewer_client: TestClient) -> None:
    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=_agent())),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={_VERSION_ID: _version()})),
    ):
        response = _get(viewer_client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(_VERSION_ID)
    assert body["agent_id"] == str(_AGENT_ID)
    assert body["agent_name"] == "PR Reviewer"
    assert body["version_no"] == 3
    assert body["harness"] == "opencodev1"
    assert body["model_class"] == "builder"
    assert body["resolved_digest"] == "a" * 64
    assert body["bundle_digest"] == "b" * 64
    assert body["parent_version_id"] == str(_PARENT_ID)
    assert body["required_environment_capabilities"] == ["harness:opencodev1"]
    assert "prompt_template" not in body
    assert "resolved_json" not in body
    assert "bundle_text" not in body
    assert "leaked" not in response.text


def test_unauthenticated_read_is_refused(unauthenticated_client: TestClient) -> None:
    response = _get(unauthenticated_client)

    assert response.status_code in (401, 403)


def test_read_refuses_foreign_agent_or_mismatched_version(viewer_client: TestClient) -> None:
    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=_agent(organisation_id=uuid.uuid4()))),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={_VERSION_ID: _version()})),
    ):
        foreign_agent = _get(viewer_client)
    assert foreign_agent.status_code == 404

    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=None)),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={_VERSION_ID: _version()})),
    ):
        missing_agent = _get(viewer_client)
    assert missing_agent.status_code == 404
    assert missing_agent.json()["detail"] == "Agent not found"

    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=_agent())),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={_VERSION_ID: _version(agent_id=uuid.uuid4())})),
    ):
        mismatched = _get(viewer_client)
    assert mismatched.status_code == 404
    assert mismatched.json()["detail"] == "Agent version not found"

    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=_agent())),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={_VERSION_ID: _version(organisation_id=uuid.uuid4())})),
    ):
        foreign_version = _get(viewer_client)
    assert foreign_version.status_code == 404

    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(return_value=_agent())),
        patch.object(agents_module, "load_agent_versions", new=AsyncMock(return_value={})),
    ):
        missing = _get(viewer_client)
    assert missing.status_code == 404


def test_read_reraises_an_http_exception_from_the_lookup(viewer_client: TestClient) -> None:
    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(side_effect=HTTPException(status_code=409, detail="conflict"))),
    ):
        response = _get(viewer_client)

    assert response.status_code == 409
    assert response.json()["detail"] == "conflict"


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        pytest.param(ProgrammingError("s", {}, Exception()), 501, id="programming-error"),
        pytest.param(SQLAlchemyError("db down"), 503, id="sqlalchemy-error"),
        pytest.param(RuntimeError("unexpected"), 500, id="unexpected-error"),
    ],
)
def test_read_maps_database_and_unexpected_failures(viewer_client: TestClient, error: Exception, expected_status: int) -> None:
    with (
        patch.object(agents_module, "set_rls_org", new=AsyncMock()),
        patch.object(agents_module, "get_agent", new=AsyncMock(side_effect=error)),
    ):
        response = _get(viewer_client)

    assert response.status_code == expected_status
