from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import agent_versions as agent_versions_module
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


def _version(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": _VERSION_ID,
        "organisation_id": _ORG_ID,
        "agent_id": _AGENT_ID,
        "version_no": 3,
        "status": "published",
        "kind": "harness",
        "parent_version_id": _PARENT_ID,
        "harness": "opencodev1",
        "model_class": "builder",
        "model_backend_id": None,
        "prompt_template": "You review pull requests.",
        "agent_commands": None,
        "token_budget": None,
        "parameter_schema_id": None,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "schema_profile": None,
        "resolved_digest": "a" * 64,
        "bundle_digest": "b" * 64,
        "source": "authored",
        "required_environment_capabilities": ["harness:opencodev1"],
        "permissions_json": {},
        "resolved_json": None,
        "created_by": _USER_ID,
        "published_by": _USER_ID,
        "published_at": _NOW,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _children() -> SimpleNamespace:
    return SimpleNamespace(snippets=[], files=[], mcp_servers=[], secret_refs=[])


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


def test_viewer_reads_exact_version_metadata(viewer_client: TestClient) -> None:
    with (
        patch.object(agent_versions_module, "set_rls_org", new=AsyncMock()),
        patch.object(agent_versions_module, "set_rls_user_context", new=AsyncMock()),
        patch.object(agent_versions_module, "get_agent_version", new=AsyncMock(return_value=_version())),
        patch.object(agent_versions_module, "children_for_version", new=AsyncMock(return_value=_children())),
    ):
        response = _get(viewer_client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(_VERSION_ID)
    assert body["agent_id"] == str(_AGENT_ID)
    assert body["version_no"] == 3
    assert body["status"] == "published"
    assert body["harness"] == "opencodev1"
    assert body["model_class"] == "builder"
    assert body["resolved_digest"] == "a" * 64
    assert body["bundle_digest"] == "b" * 64
    assert body["parent_version_id"] == str(_PARENT_ID)
    assert body["required_environment_capabilities"] == ["harness:opencodev1"]


def test_unauthenticated_read_is_refused(unauthenticated_client: TestClient) -> None:
    response = _get(unauthenticated_client)

    assert response.status_code in (401, 403)


def test_read_refuses_missing_or_mismatched_version(viewer_client: TestClient) -> None:
    with (
        patch.object(agent_versions_module, "set_rls_org", new=AsyncMock()),
        patch.object(agent_versions_module, "set_rls_user_context", new=AsyncMock()),
        patch.object(agent_versions_module, "get_agent_version", new=AsyncMock(return_value=None)),
    ):
        missing = _get(viewer_client)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Agent version not found"

    with (
        patch.object(agent_versions_module, "set_rls_org", new=AsyncMock()),
        patch.object(agent_versions_module, "set_rls_user_context", new=AsyncMock()),
        patch.object(
            agent_versions_module,
            "get_agent_version",
            new=AsyncMock(return_value=_version(agent_id=uuid.uuid4())),
        ),
    ):
        mismatched = _get(viewer_client)
    assert mismatched.status_code == 404
    assert mismatched.json()["detail"] == "Agent version not found"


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
        patch.object(agent_versions_module, "set_rls_org", new=AsyncMock()),
        patch.object(agent_versions_module, "set_rls_user_context", new=AsyncMock()),
        patch.object(agent_versions_module, "get_agent_version", new=AsyncMock(side_effect=error)),
    ):
        response = _get(viewer_client)

    assert response.status_code == expected_status
