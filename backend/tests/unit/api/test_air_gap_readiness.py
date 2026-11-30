"""Router-level unit tests for ``GET /api/v1/admin/air-gap/readiness`` (FAR-1784).

The route reports the STATIC curated registry per registration category. These
tests pin the wire shape (every category exactly once, ``available`` not
``configured``), the ON/OFF toggle surface, and the permission gate.

The gate is ``org.config`` via the any-credential variant (the same read key and
credential kind as the sibling catalogue read ``GET /model-backends/presets``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import air_gap as air_gap_route
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import resolve_required
from farna.core.air_gap import AIR_GAP_CATEGORIES, AIR_GAP_KNOWN_GAPS, AIR_GAP_MODE_KEY
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.api.route_introspection import get_all_apiroutes, get_permission_tag

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")

_URL = "/api/v1/admin/air-gap/readiness"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    authz_result = MagicMock()
    authz_result.scalar_one_or_none = MagicMock(return_value=True)
    session.execute = AsyncMock(return_value=authz_result)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _client_for(role: str) -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=role,
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(username=role, organisation_id=_ORG_ID, account_id=_USER_ID, org_role=role)
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    yield from _client_for("admin")


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    yield from _client_for("viewer")


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _isolated_runtime_config() -> Generator[None, None, None]:
    """Each test starts from a fresh store, so the toggle never leaks."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


def _readiness(client: TestClient) -> dict[str, Any]:
    resp = client.get(_URL)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestPermission:
    def test_unauthenticated_is_rejected(self, unauth_client: TestClient) -> None:
        resp = unauth_client.get(_URL)
        assert resp.status_code in (401, 403)

    def test_admin_is_admitted(self, client: TestClient) -> None:
        assert client.get(_URL).status_code == 200

    def test_viewer_is_admitted_by_the_org_config_floor(self, viewer_client: TestClient) -> None:
        # org.config is viewer-granted: this is the deliberate breadth — the
        # payload is the static catalogue a viewer already reads elsewhere.
        assert viewer_client.get(_URL).status_code == 200

    def test_route_is_gated_by_the_org_config_permission(self) -> None:
        routes = [route for route in get_all_apiroutes(app) if getattr(route, "path", None) == _URL]
        assert len(routes) == 1
        tag = get_permission_tag(routes[0])
        assert tag is not None
        assert tag["permission"] == "org.config"
        assert tag["permission_kind"] == "tenant_or_api_key"
        # The key's registry role is the gate's floor; the payload's breadth
        # justification depends on this being the viewer-granted key.
        assert resolve_required("org.config") == "viewer"


class TestPayload:
    def test_off_mode_reports_disabled(self, client: TestClient) -> None:
        assert _readiness(client)["enabled"] is False

    def test_on_mode_reports_enabled(self, client: TestClient) -> None:
        get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
        assert _readiness(client)["enabled"] is True

    def test_every_registry_category_appears_exactly_once(self, client: TestClient) -> None:
        categories = [entry["category"] for entry in _readiness(client)["categories"]]
        # Equality with the registry's own key list proves both coverage and
        # uniqueness, and pins the registry order.
        assert categories == list(AIR_GAP_CATEGORIES)

    def test_known_gaps_match_the_registry(self, client: TestClient) -> None:
        assert _readiness(client)["known_gaps"] == dict(AIR_GAP_KNOWN_GAPS)

    @pytest.mark.parametrize(
        "category",
        sorted(AIR_GAP_CATEGORIES),
        ids=[
            "ci",
            "forge",
            "issues",
            "models",
            "notifications",
            "observability",
            "quality",
            "secrets",
        ],
    )
    def test_available_ids_match_the_registry(self, category: str, client: TestClient) -> None:
        entries = {entry["category"]: entry for entry in _readiness(client)["categories"]}
        available = entries[category]["available"]
        # Sorted, stable wire shape (never `configured`: this slice reads no
        # live instances).
        assert available == sorted(AIR_GAP_CATEGORIES[category])

    @pytest.mark.parametrize(
        "category",
        sorted(AIR_GAP_CATEGORIES),
        ids=[
            "ci",
            "forge",
            "issues",
            "models",
            "notifications",
            "observability",
            "quality",
            "secrets",
        ],
    )
    def test_gap_matches_the_registry(self, category: str, client: TestClient) -> None:
        entries = {entry["category"]: entry for entry in _readiness(client)["categories"]}
        expected_gap = AIR_GAP_KNOWN_GAPS.get(category)
        assert entries[category]["gap"] == expected_gap

    def test_only_known_gap_categories_carry_a_reason(self, client: TestClient) -> None:
        entries = {entry["category"]: entry for entry in _readiness(client)["categories"]}
        with_reason = {category for category, entry in entries.items() if entry["gap"] is not None}
        assert with_reason == set(AIR_GAP_KNOWN_GAPS)

    def test_available_is_not_the_configured_key(self, client: TestClient) -> None:
        # Naming guard: the response must not imply a live-instance query.
        payload = _readiness(client)
        assert payload.get("configured") is None
        assert all("configured" not in entry for entry in payload["categories"])


class TestToggleUsesTheSharedPredicate:
    """The payload toggle must be the SAME helper every other air-gap consumer reads."""

    TOGGLE: ClassVar[str] = "is_air_gap_mode_enabled"

    def test_response_reads_the_shared_toggle(self, client: TestClient) -> None:
        # Patch the route module's binding: it imported the helper by name, so
        # a core-module patch would not reach it (and the assertion below would
        # silently prove nothing).
        with patch.object(air_gap_route, self.TOGGLE, return_value=True):
            assert _readiness(client)["enabled"] is True
        with patch.object(air_gap_route, self.TOGGLE, return_value=False):
            assert _readiness(client)["enabled"] is False
