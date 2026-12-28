"""Unit tests for the /api/v1/me/feature-visibility endpoints.

GET/PUT round-trip for the CALLER's own sidebar feature-visibility
preferences, persisted per ACCOUNT under the ``feature_visibility`` key of
``Account.preferences`` (absent = inherit). Follows the mock-session route-test
pattern of the sibling ``me`` route tests.
"""

import uuid
from collections.abc import AsyncGenerator, Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.uuid4()
_OTHER_ORG_ID = uuid.uuid4()
_USER_ID = uuid.uuid4()
_OTHER_USER_ID = uuid.uuid4()
_ENDPOINT = "/api/v1/me/feature-visibility"
_FLAG = "webhook_notification_log"
_OTHER_FLAG = "analytics_page"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _make_account(preferences: Any) -> MagicMock:
    account = MagicMock()
    account.preferences = preferences
    return account


def _set_principal(account_id: uuid.UUID, *, org_id: uuid.UUID = _ORG_ID, org_role: str = "runner") -> None:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=org_id,
        account_id=account_id,
        org_role=org_role,
    )


def _configure_app(mock_session: AsyncMock, *, account_id: uuid.UUID = _USER_ID, org_role: str = "runner") -> None:
    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    _set_principal(account_id, org_role=org_role)
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()
    _configure_app(mock_session)
    test_client = TestClient(app)
    test_client.mock_session = mock_session  # type: ignore[attr-defined]
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()
    _configure_app(mock_session, org_role="viewer")
    test_client = TestClient(app)
    test_client.mock_session = mock_session  # type: ignore[attr-defined]
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestGetFeatureVisibility:
    def test_needs_auth(self, unauth_client: TestClient) -> None:
        assert unauth_client.get(_ENDPOINT).status_code == 401

    def test_default_is_empty(self, client: TestClient) -> None:
        account = _make_account({"theme": "dark"})
        with patch("farna.api.routes.me.get_account_by_id", return_value=account) as mock_get:
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {}}
        mock_get.assert_called_once()

    def test_stored_valid_entries_are_returned(self, client: TestClient) -> None:
        account = _make_account({"feature_visibility": {_FLAG: "hide", _OTHER_FLAG: "show"}})
        with patch("farna.api.routes.me.get_account_by_id", return_value=account):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {_FLAG: "hide", _OTHER_FLAG: "show"}}

    def test_malformed_stored_entries_are_dropped(self, client: TestClient) -> None:
        stored = {
            "feature_visibility": {
                1: "hide",
                "not_a_real_flag": "hide",
                "eval_system": 1,
                _OTHER_FLAG: "maybe",
                _FLAG: "hide",
            }
        }
        account = _make_account(stored)
        with patch("farna.api.routes.me.get_account_by_id", return_value=account):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {_FLAG: "hide"}}

    def test_non_dict_preferences_normalise_to_empty(self, client: TestClient) -> None:
        account = _make_account("garbage")
        with patch("farna.api.routes.me.get_account_by_id", return_value=account):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {}}

    def test_non_dict_block_normalises_to_empty(self, client: TestClient) -> None:
        account = _make_account({"feature_visibility": "bad"})
        with patch("farna.api.routes.me.get_account_by_id", return_value=account):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 200
        assert resp.json() == {"preferences": {}}

    def test_account_not_found_returns_404(self, client: TestClient) -> None:
        with patch("farna.api.routes.me.get_account_by_id", return_value=None):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 404

    def test_service_account_returns_404(self, client: TestClient) -> None:
        account = _make_account({})
        account.kind = "service"
        with patch("farna.api.routes.me.get_account_by_id", return_value=account):
            resp = client.get(_ENDPOINT)
        assert resp.status_code == 404


class TestUpdateFeatureVisibility:
    def test_needs_auth(self, unauth_client: TestClient) -> None:
        assert unauth_client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"}).status_code == 401

    def _session_gets(self, client: TestClient, account: object) -> None:
        """Point the route's row-locked ``session.get`` at *account*."""
        client.mock_session.get = AsyncMock(return_value=account)  # type: ignore[attr-defined]

    def test_put_hide_persists_under_feature_visibility_key(self, client: TestClient) -> None:
        account = _make_account({})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})

        assert resp.status_code == 200
        assert resp.json() == {"preferences": {_FLAG: "hide"}}
        assert account.preferences == {"feature_visibility": {_FLAG: "hide"}}

    def test_put_show_persists(self, client: TestClient) -> None:
        account = _make_account({})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "show"})

        assert resp.status_code == 200
        assert resp.json() == {"preferences": {_FLAG: "show"}}
        assert account.preferences == {"feature_visibility": {_FLAG: "show"}}

    def test_put_inherit_clears_the_entry(self, client: TestClient) -> None:
        account = _make_account({"feature_visibility": {_FLAG: "hide", _OTHER_FLAG: "show"}})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "inherit"})

        assert resp.status_code == 200
        assert resp.json() == {"preferences": {_OTHER_FLAG: "show"}}
        assert account.preferences == {"feature_visibility": {_OTHER_FLAG: "show"}}

    def test_put_merges_with_existing_preferences(self, client: TestClient) -> None:
        account = _make_account({"theme": "dark", "hitl_email": {"default": True, "pipeline_overrides": {}}})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})

        assert resp.status_code == 200
        assert account.preferences["theme"] == "dark"
        assert account.preferences["hitl_email"] == {"default": True, "pipeline_overrides": {}}
        assert account.preferences["feature_visibility"] == {_FLAG: "hide"}

    def test_put_non_dict_stored_block_is_replaced(self, client: TestClient) -> None:
        account = _make_account({"theme": "dark", "feature_visibility": "bad"})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})

        assert resp.status_code == 200
        assert account.preferences["feature_visibility"] == {_FLAG: "hide"}
        assert account.preferences["theme"] == "dark"

    def test_put_non_dict_stored_preferences_are_treated_as_empty(self, client: TestClient) -> None:
        account = _make_account("garbage")
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "show"})

        assert resp.status_code == 200
        assert account.preferences == {"feature_visibility": {_FLAG: "show"}}

    def test_put_unknown_flag_returns_404_without_writing(self, client: TestClient) -> None:
        resp = client.put(f"{_ENDPOINT}/not_a_real_flag", json={"value": "hide"})
        assert resp.status_code == 404
        client.mock_session.get.assert_not_called()  # type: ignore[attr-defined]

    def test_put_invalid_value_returns_422_without_writing(self, client: TestClient) -> None:
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "maybe"})
        assert resp.status_code == 422
        client.mock_session.get.assert_not_called()  # type: ignore[attr-defined]

    def test_put_account_not_found_returns_404(self, client: TestClient) -> None:
        self._session_gets(client, None)
        resp = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})
        assert resp.status_code == 404

    def test_put_allowed_when_feature_is_disallowed(self, client: TestClient) -> None:
        """A preference is remembered and inert even when the feature is off or
        disallowed: the hard-disabled ``assistant`` flag can still be stored."""
        disabled_plan = MagicMock()
        disabled_plan.feature_enabled.return_value = False
        app.dependency_overrides[get_plan_context] = lambda: disabled_plan
        account = _make_account({})
        self._session_gets(client, account)
        resp = client.put(f"{_ENDPOINT}/assistant", json={"value": "hide"})

        assert resp.status_code == 200
        assert resp.json() == {"preferences": {"assistant": "hide"}}
        assert account.preferences == {"feature_visibility": {"assistant": "hide"}}

    def test_viewer_can_set_own_preference(self, viewer_client: TestClient) -> None:
        account = _make_account({})
        self._session_gets(viewer_client, account)
        resp = viewer_client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})

        assert resp.status_code == 200
        assert account.preferences == {"feature_visibility": {_FLAG: "hide"}}

    def test_two_accounts_are_isolated(self, client: TestClient) -> None:
        own_account = _make_account({})
        other_account = _make_account({})
        accounts = {_USER_ID: own_account, _OTHER_USER_ID: other_account}
        client.mock_session.get = AsyncMock(side_effect=lambda _model, account_id, **_kwargs: accounts[account_id])  # type: ignore[attr-defined]

        _set_principal(_USER_ID)
        first = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})
        _set_principal(_OTHER_USER_ID)
        second = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "show"})

        assert first.status_code == 200
        assert second.status_code == 200
        assert own_account.preferences == {"feature_visibility": {_FLAG: "hide"}}
        assert other_account.preferences == {"feature_visibility": {_FLAG: "show"}}

    def test_preference_persists_across_organisation_context(self, client: TestClient) -> None:
        account = _make_account({})
        self._session_gets(client, account)

        _set_principal(_USER_ID, org_id=_ORG_ID)
        stored = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})
        assert stored.status_code == 200

        async def lookup(_session: Any, account_id: uuid.UUID) -> object:
            assert account_id == _USER_ID
            return account

        _set_principal(_USER_ID, org_id=_OTHER_ORG_ID)
        with patch("farna.api.routes.me.get_account_by_id", side_effect=lookup):
            fetched = client.get(_ENDPOINT)

        assert fetched.status_code == 200
        assert fetched.json() == {"preferences": {_FLAG: "hide"}}


class TestPreferenceNamespaceIndependence:
    def test_feature_visibility_write_preserves_hitl_email_preferences(self, client: TestClient) -> None:
        account = _make_account({})
        client.mock_session.get = AsyncMock(return_value=account)  # type: ignore[attr-defined]
        pipeline_id = str(uuid.uuid4())

        hitl = client.put(
            "/api/v1/me/hitl-email-preferences",
            json={"default": True, "pipeline_overrides": {pipeline_id: True}},
        )
        visibility = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "hide"})

        assert hitl.status_code == 200
        assert visibility.status_code == 200
        assert account.preferences["hitl_email"] == {"default": True, "pipeline_overrides": {pipeline_id: True}}
        assert account.preferences["feature_visibility"] == {_FLAG: "hide"}

    def test_hitl_email_write_preserves_feature_visibility_preferences(self, client: TestClient) -> None:
        account = _make_account({})
        client.mock_session.get = AsyncMock(return_value=account)  # type: ignore[attr-defined]
        pipeline_id = str(uuid.uuid4())

        visibility = client.put(f"{_ENDPOINT}/{_FLAG}", json={"value": "show"})
        hitl = client.put(
            "/api/v1/me/hitl-email-preferences",
            json={"default": True, "pipeline_overrides": {pipeline_id: True}},
        )

        assert visibility.status_code == 200
        assert hitl.status_code == 200
        assert account.preferences["feature_visibility"] == {_FLAG: "show"}
        assert account.preferences["hitl_email"] == {"default": True, "pipeline_overrides": {pipeline_id: True}}
