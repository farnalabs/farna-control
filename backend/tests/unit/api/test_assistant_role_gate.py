"""Using the assistant needs the runner role.

Every request carries a signed access token and runs through the real app,
middleware and auth dependency chain. Only the database session, the Redis
registry and the model backend are doubled.
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import assistant as assistant_routes
from farna.auth.jwt import CLIENT_KIND_BROWSER, create_access_token
from farna.core.demo import DEMO_ORG_ROLE
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_SECRET = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RESOURCE_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)
_DENIED_DETAIL = "Permission 'assistant.use' requires 'runner' role"

_SESSIONS = "/api/v1/assistant/sessions"
_SESSION = f"{_SESSIONS}/{_RESOURCE_ID}"
_SKILLS = "/api/v1/me/assistant/skills"
_SKILL = f"{_SKILLS}/{_RESOURCE_ID}"
_SOURCES = "/api/v1/me/assistant/context-sources"

_STREAM_BODY = {"content": "hello", "provider": "openai", "model": "gpt-4o"}

_GATED_REQUESTS = [
    pytest.param("POST", _SESSIONS, {"context_window_tokens": 200000, "provider": "openai", "model": "gpt-4o"}, id="create-session"),
    pytest.param("PATCH", _SESSION, {"name": "renamed"}, id="rename-session"),
    pytest.param("DELETE", _SESSION, None, id="delete-session"),
    pytest.param("POST", f"{_SESSION}/messages", {"role": "user", "content": "hello"}, id="append-message"),
    pytest.param("POST", f"{_SESSION}/stream", _STREAM_BODY, id="stream-chat"),
    pytest.param("POST", _SKILLS, {"name": "skill", "body": "body"}, id="create-skill"),
    pytest.param("PUT", _SKILL, {"name": "renamed"}, id="update-skill"),
    pytest.param("DELETE", _SKILL, None, id="delete-skill"),
    pytest.param("PUT", f"{_SOURCES}/page_context", {"source_mode": "off"}, id="set-context-source"),
    pytest.param("DELETE", _SOURCES, None, id="reset-context-sources"),
]


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_SECRET,
        fernet_key=_SECRET,
        admin_password="testpass",
    )


def _owned_row() -> MagicMock:
    """One row that reads as both an owned chat session and an owned skill."""
    row = MagicMock()
    row.id = _RESOURCE_ID
    row.account_id = _ACCOUNT_ID
    row.organisation_id = _ORG_ID
    row.name = "My Session"
    row.session_number = 1
    row.provider = "openai"
    row.model = "gpt-4o"
    row.context_window_tokens = 200000
    row.system_prompt_hash = None
    row.description = None
    row.triggers = []
    row.body = "body"
    row.active = True
    row.created_at = _NOW
    row.updated_at = _NOW
    return row


def _skill_row() -> MagicMock:
    row = _owned_row()
    row.organisation_id = None
    return row


def _stamp_new_row(row: Any) -> None:
    row.id = row.id or uuid.uuid4()
    row.created_at = row.created_at or _NOW
    if hasattr(type(row), "updated_at"):
        row.updated_at = row.updated_at or _NOW


def _mock_session(*, authz_enforce: bool = True) -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.add = MagicMock(side_effect=_stamp_new_row)

    async def _execute(statement: object, *_args: object, **_kwargs: object) -> MagicMock:
        result = MagicMock()
        # The per-organisation authz switch row; ``None`` means "enforce".
        result.scalar_one_or_none.return_value = None
        result.scalar.return_value = 0
        result.scalars.return_value.all.return_value = []
        result.scalars.return_value.__iter__.side_effect = lambda: iter([])
        return result

    session.execute = AsyncMock(side_effect=_execute)
    return session


@pytest.fixture
def db() -> Generator[AsyncMock, None, None]:
    session = _mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_plan_context] = lambda: plan
    with (
        patch("farna.api.routes.assistant.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.assistant.set_rls_user_context", new_callable=AsyncMock),
        patch("farna.api.routes.me.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.assistant._get_registry", return_value=None),
    ):
        yield session
    app.dependency_overrides.clear()


@pytest.fixture
def model_builder() -> Generator[MagicMock, None, None]:
    """Double the model seam: no key lookup, and no backend is ever built."""
    with (
        patch("farna.api.routes.assistant._resolve_stream_api_key", new_callable=AsyncMock, return_value=("stub-key", None)),
        patch.object(assistant_routes, "_build_stream_backend", return_value=(None, "stub model backend")) as builder,
    ):
        yield builder


def _request(role: str, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    token = create_access_token(
        f"{role}@example.test",
        _SECRET,
        organisation_id=str(_ORG_ID),
        account_id=str(_ACCOUNT_ID),
        org_role=role,
        client_kind=CLIENT_KIND_BROWSER,
    )
    return TestClient(app).request(method, path, json=body, headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize(("method", "path", "body"), _GATED_REQUESTS)
def test_viewer_cannot_use_the_assistant(
    db: AsyncMock,
    model_builder: MagicMock,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    db.get = AsyncMock(return_value=_skill_row() if path.startswith(_SKILLS) else _owned_row())

    response = _request(DEMO_ORG_ROLE, method, path, body)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _DENIED_DETAIL
    db.add.assert_not_called()
    db.delete.assert_not_awaited()
    model_builder.assert_not_called()


@pytest.mark.parametrize("role", ["runner", "operator", "admin"])
@pytest.mark.parametrize(
    ("method", "path", "body", "expected_status"),
    [
        pytest.param("POST", _SESSIONS, {"context_window_tokens": 200000, "provider": "openai", "model": "gpt-4o"}, 201, id="create-session"),
        pytest.param("PATCH", _SESSION, {"name": "renamed"}, 200, id="rename-session"),
        pytest.param("DELETE", _SESSION, None, 200, id="delete-session"),
        pytest.param("POST", f"{_SESSION}/messages", {"role": "user", "content": "hello"}, 201, id="append-message"),
        pytest.param("POST", _SKILLS, {"name": "skill", "body": "body"}, 201, id="create-skill"),
        pytest.param("PUT", _SKILL, {"name": "renamed"}, 200, id="update-skill"),
        pytest.param("DELETE", _SKILL, None, 204, id="delete-skill"),
    ],
)
def test_runner_and_above_can_use_the_assistant(
    db: AsyncMock,
    role: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    expected_status: int,
) -> None:
    db.get = AsyncMock(return_value=_skill_row() if path.startswith(_SKILLS) else _owned_row())
    # A message row gets its id and timestamp from the database.
    db.flush = AsyncMock(side_effect=lambda: [_stamp_new_row(call.args[0]) for call in db.add.call_args_list])

    response = _request(role, method, path, body)

    assert response.status_code == expected_status, response.text


@pytest.mark.parametrize("role", ["runner", "operator", "admin"])
def test_runner_and_above_can_stream_a_chat(db: AsyncMock, model_builder: MagicMock, role: str) -> None:
    db.get = AsyncMock(return_value=_owned_row())

    response = _request(role, "POST", f"{_SESSION}/stream", _STREAM_BODY)

    assert response.status_code == 200, response.text
    assert "stub model backend" in response.text
    model_builder.assert_called_once()


@pytest.mark.parametrize("role", ["runner", "operator", "admin"])
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        pytest.param("PUT", f"{_SOURCES}/page_context", {"source_mode": "off"}, id="set-context-source"),
        pytest.param("DELETE", _SOURCES, None, id="reset-context-sources"),
    ],
)
def test_runner_and_above_can_change_their_context_sources(
    db: AsyncMock,
    role: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    with patch("farna.api.routes.me.AssistantContextSourceService") as service_class:
        service = service_class.return_value
        service.set_user_override = AsyncMock()
        service.reset_user_overrides = AsyncMock()
        service.get_effective_config = AsyncMock()
        service.get_user_overrides = AsyncMock(return_value={})
        service.build_effective_items.return_value = []

        response = _request(role, method, path, body)

    assert response.status_code == 200, response.text
    assert not response.json()


@pytest.mark.parametrize(
    "path",
    [
        pytest.param(_SESSIONS, id="list-sessions"),
        pytest.param(_SESSION, id="get-session"),
        pytest.param(f"{_SESSION}/messages", id="list-messages"),
        pytest.param(_SKILLS, id="list-skills"),
        pytest.param(_SOURCES, id="get-context-sources"),
    ],
)
def test_viewer_can_still_read(db: AsyncMock, path: str) -> None:
    db.get = AsyncMock(return_value=_owned_row())
    with patch("farna.api.routes.me.AssistantContextSourceService") as service_class:
        service = service_class.return_value
        service.get_effective_config = AsyncMock()
        service.get_user_overrides = AsyncMock(return_value={})
        service.build_effective_items.return_value = []

        response = _request(DEMO_ORG_ROLE, "GET", path)

    assert response.status_code == 200, response.text


def test_org_authz_switch_off_lifts_the_role_gate_like_other_gates(db: AsyncMock) -> None:
    db.get = AsyncMock(return_value=_owned_row())
    with patch("farna.api.dependencies.resolve_authz_enforce", new_callable=AsyncMock, return_value=False):
        response = _request("viewer", "PATCH", _SESSION, {"name": "renamed"})

    assert response.status_code == 200, response.text


def _stored_config(db: AsyncMock, value: dict[str, Any]) -> MagicMock:
    """Make the organisation's stored assistant config the only row the session returns."""
    entry = MagicMock()
    entry.value = value
    fallback = db.execute.side_effect

    async def _execute(statement: object, *args: object, **kwargs: object) -> MagicMock:
        if "authz_enforce" in str(statement):
            return await fallback(statement, *args, **kwargs)
        result = MagicMock()
        result.scalar_one_or_none.return_value = entry
        return result

    db.execute = AsyncMock(side_effect=_execute)
    return entry


def test_stored_viewer_access_entry_loads_without_being_presented(db: AsyncMock) -> None:
    _stored_config(db, {"access_list": {"user_ids": [], "team_ids": [], "org_roles": ["admin", "viewer"]}})

    response = _request("admin", "GET", "/api/v1/admin/assistant/config")

    assert response.status_code == 200, response.text
    assert response.json()["access_list"]["org_roles"] == ["admin"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"access_list": {"org_roles": ["admin", "Viewer", "runner"]}}, id="newly-granted"),
        pytest.param({"system_prompt": "hello"}, id="unrelated-save-over-stored-entry"),
    ],
)
def test_viewer_cannot_be_granted_on_the_assistant_access_list(db: AsyncMock, body: dict[str, Any]) -> None:
    entry = _stored_config(db, {"access_list": {"user_ids": [], "team_ids": [], "org_roles": ["admin", "viewer", "runner"]}})

    response = _request("admin", "PUT", "/api/v1/admin/assistant/config", body)

    assert response.status_code == 200, response.text
    assert response.json()["access_list"]["org_roles"] == ["admin", "runner"]
    if "access_list" in body:
        assert entry.value["access_list"]["org_roles"] == ["admin", "runner"]


@pytest.mark.parametrize("role", ["  RUNNER  ", "Operator"])
def test_role_comparison_normalizes_case_and_whitespace(db: AsyncMock, role: str) -> None:
    db.get = AsyncMock(return_value=_owned_row())

    response = _request(role, "PATCH", _SESSION, {"name": "renamed"})

    assert response.status_code == 200, response.text


def test_unknown_role_is_denied_even_when_authz_is_switched_off(db: AsyncMock) -> None:
    db.get = AsyncMock(return_value=_owned_row())
    with patch("farna.api.dependencies.resolve_authz_enforce", new_callable=AsyncMock, return_value=False):
        response = _request("ghost", "PATCH", _SESSION, {"name": "renamed"})

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _DENIED_DETAIL
