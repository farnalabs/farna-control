"""Router-level unit tests for /api/v1/environment-profiles (CRUD + sandbox test).

The `/environment-profiles` router is the single surviving Environment Profiles
surface (FAR-551 collapsed the duplicate `/api/v1/environments` router into it).
These tests exercise the router in isolation with a mocked session + CRUD layer.
"""

import json
import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core import air_gap
from farna.core.air_gap import AIR_GAP_CAPABLE_PROVIDER_TYPES, AIR_GAP_MODE_KEY
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.core.runtime_provider import ProviderNotConfiguredError
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.db.crud.base import PageResult
from farna.db.crud.environment_profile import list_environment_profiles as list_profiles_crud
from farna.db.models.base import Base
from farna.db.models.environment_profile import PROVIDER_TYPES, EnvironmentProfile
from farna.settings import Settings, get_settings
from farna.util import WorkspaceNetworkValidationError
from tests.unit.api.mock_session import configure_mock_session, configure_rls_preamble

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PROFILE_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")

_ROUTES = "farna.api.routes.environment_profiles"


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


def _fake_profile(**overrides: Any) -> MagicMock:
    p = MagicMock()
    p.id = overrides.get("id", _PROFILE_ID)
    p.organisation_id = overrides.get("organisation_id", _ORG_ID)
    p.name = overrides.get("name", "test-profile")
    p.description = overrides.get("description", "A test profile")
    p.provider_type = overrides.get("provider_type", "local_docker")
    p.image_ref = overrides.get("image_ref", "python:3.12-slim")
    p.capabilities = overrides.get("capabilities", ["docker"])
    p.capabilities_json = overrides.get("capabilities", ["docker"])
    p.config_json = overrides.get("config_json", {})
    p.egress_policy = overrides.get("egress_policy", "allow_all")
    p.network_policy = overrides.get("network_policy", "outbound")
    p.initialisation_strategy = overrides.get("initialisation_strategy", "git_clone")
    p.secret_refs_json = overrides.get("secret_refs", [])
    p.timeout_seconds = overrides.get("timeout_seconds", 3600)
    p.resource_limits_json = overrides.get("resource_limits", {})
    p.persistence_policy = overrides.get("persistence_policy", "ephemeral")
    p.status = overrides.get("status", "active")
    p.visibility = overrides.get("visibility", "org")
    p.owner_team_id = overrides.get("owner_team_id")
    p.workspace_id = overrides.get("workspace_id", _WORKSPACE_ID)
    p.is_active = overrides.get("is_active", True)
    p.created_by = overrides.get("created_by", _USER_ID)
    p.created_at = overrides.get("created_at", datetime(2026, 1, 1, tzinfo=UTC))
    p.updated_at = overrides.get("updated_at", datetime(2026, 1, 1, tzinfo=UTC))
    return p


@pytest.fixture(autouse=True)
def _allow_workspace_open() -> Generator[None, None, None]:
    with patch(f"{_ROUTES}.require_workspace_open", new_callable=AsyncMock):
        yield


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(username="tenant", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="admin")
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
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


@pytest.fixture
def operator_client() -> Generator[TestClient, None, None]:
    """JWT client for owner-team validation tests (not an org admin)."""
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="operator",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="operator",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="operator",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def enable_air_gap() -> Generator[None, None, None]:
    """Turn the FAR-1784 air-gap toggle ON for one test, then restore OFF.

    Uses the REAL runtime-config store (not a patch of the route's imported
    symbol) so the test exercises the same hot-reloadable read the route does.
    """
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    yield
    RuntimeConfigStore.reset()


@pytest.fixture
def disable_air_gap() -> Generator[None, None, None]:
    """Guarantee the FAR-1784 air-gap toggle is OFF for one test (the default)."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


_ENV_AUTH_CASES = [
    ("GET", "/api/v1/environment-profiles"),
    ("POST", "/api/v1/environment-profiles"),
    ("GET", f"/api/v1/environment-profiles/{_PROFILE_ID}"),
    ("PUT", f"/api/v1/environment-profiles/{_PROFILE_ID}"),
    ("DELETE", f"/api/v1/environment-profiles/{_PROFILE_ID}"),
    ("POST", f"/api/v1/environment-profiles/{_PROFILE_ID}/test"),
]


@pytest.mark.parametrize(("method", "url"), _ENV_AUTH_CASES, ids=["list", "create", "get", "update", "delete", "test"])
def test_endpoints_unauthenticated(unauth_client: TestClient, method: str, url: str) -> None:
    resp = getattr(unauth_client, method.lower())(url)
    assert resp.status_code in (401, 403), f"Expected 401/403 for {method} {url}, got {resp.status_code}"


class TestListProfiles:
    URL = "/api/v1/environment-profiles"

    def test_list_profiles_returns_paginated(self, client: TestClient) -> None:
        fake = _fake_profile()
        with (
            patch(f"{_ROUTES}.list_environment_profiles") as mock_list,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_list.return_value = PageResult(items=[fake], total=1, page=1, page_size=20)
            resp = client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert data["page"] == 1
        assert data["page_size"] == 20
        assert len(data["items"]) == 1
        assert data["items"][0]["name"] == "test-profile"
        assert data["items"][0]["image_ref"] == "python:3.12-slim"

    def test_list_profiles_empty(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.list_environment_profiles") as mock_list,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_list.return_value = PageResult(items=[], total=0, page=1, page_size=20)
            resp = client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert not data["items"]


class TestListProfilesAirGap:
    """FAR-1784: air-gap mode narrows the LIST to in-perimeter substrates."""

    URL = "/api/v1/environment-profiles"

    def test_on_mode_passes_the_shared_allowlist_to_the_query(self, client: TestClient) -> None:
        fake = _fake_profile(provider_type="runner_docker")
        with (
            patch(f"{_ROUTES}.list_environment_profiles") as mock_list,
            patch(f"{_ROUTES}.set_rls_org"),
            patch.object(air_gap, "is_air_gap_mode_enabled", return_value=True),
        ):
            mock_list.return_value = PageResult(items=[fake], total=1, page=2, page_size=5)
            resp = client.get(self.URL, params={"page": 2, "page_size": 5})
        assert resp.status_code == 200
        assert mock_list.await_args is not None
        kwargs = mock_list.await_args.kwargs
        # The SAME shared helper's allowlist, applied in the query (not on the
        # fetched page), with the caller's pagination forwarded untouched.
        assert kwargs["provider_types"] == AIR_GAP_CAPABLE_PROVIDER_TYPES
        assert kwargs["page"] == 2
        assert kwargs["page_size"] == 5
        # The route reports the query's total verbatim; coherent totals are the
        # query's job (proved against a real schema below).
        assert resp.json()["total"] == 1

    def test_off_mode_passes_no_filter(self, client: TestClient) -> None:
        fake = _fake_profile(provider_type="e2b")
        with (
            patch(f"{_ROUTES}.list_environment_profiles") as mock_list,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_list.return_value = PageResult(items=[fake], total=1, page=1, page_size=20)
            resp = client.get(self.URL)
        assert resp.status_code == 200
        assert mock_list.await_args is not None
        assert mock_list.await_args.kwargs["provider_types"] is None
        assert [item["provider_type"] for item in resp.json()["items"]] == ["e2b"]

    def test_on_mode_with_empty_allowlist_returns_empty_page_without_raising(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An empty allowlist admits nothing and must not rely on ``IN ()``.

        The real CRUD call runs (not patched) so the empty-allowlist guard in
        ``list_environment_profiles`` executes: the endpoint must answer a
        coherent empty page (``total == 0``) rather than raising or emitting a
        query with an empty ``IN``.
        """
        monkeypatch.setattr(f"{_ROUTES}.air_gap_provider_type_filter", lambda: frozenset())
        with patch(f"{_ROUTES}.set_rls_org"):
            resp = client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert not data["items"]


class TestListProfilesProviderFilterAppliedBeforePagination:
    """The allowlist must narrow the COUNT, not just the page.

    A fetch-all-then-filter leaf would report the UNFILTERED total while
    returning only capable rows, so ``total`` would lie. Runs against a real
    (SQLite) schema — the filter is SQL, and a mocked CRUD call cannot prove it.
    """

    async def test_filter_narrows_total_and_page(self) -> None:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=[EnvironmentProfile.__table__]))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                session.add_all(
                    [
                        _db_profile("capable-runner", "runner_docker"),
                        _db_profile("capable-k8s", "kubernetes"),
                        _db_profile("capable-local", "local"),
                        _db_profile("cloud-e2b", "e2b"),
                        _db_profile("cloud-e2b-2", "e2b"),
                        _db_profile("cloud-e2b-3", "e2b"),
                    ]
                )
                await session.flush()

                filtered = await list_profiles_crud(
                    session,
                    org_id=_ORG_ID,
                    page=1,
                    page_size=2,
                    provider_types=AIR_GAP_CAPABLE_PROVIDER_TYPES,
                )
                unfiltered = await list_profiles_crud(session, org_id=_ORG_ID, page=1, page_size=20)
        finally:
            await engine.dispose()

        # Filtered: total is the CAPABLE count (3), and the first page holds 2.
        assert filtered.total == 3
        assert len(filtered.items) == 2
        assert {item.provider_type for item in filtered.items} <= AIR_GAP_CAPABLE_PROVIDER_TYPES
        # Off-mode (no filter): every row is listed.
        assert unfiltered.total == 6
        assert len(unfiltered.items) == 6


def _db_profile(name: str, provider_type: str) -> EnvironmentProfile:
    return EnvironmentProfile(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        name=name,
        provider_type=provider_type,
        account_id=_USER_ID,
    )


class TestCreateProfile:
    URL = "/api/v1/environment-profiles"

    PAYLOAD: ClassVar[dict[str, Any]] = {
        "name": "new-env",
        "workspace_id": str(_WORKSPACE_ID),
        "provider_type": "e2b",
        "image_ref": "ubuntu:22.04",
        "capabilities": ["docker", "gpu"],
    }

    def test_create_profile_returns_201(self, client: TestClient) -> None:
        fake = _fake_profile(name="new-env", provider_type="e2b", image_ref="ubuntu:22.04", capabilities=["docker", "gpu"])
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_create.return_value = fake
            resp = client.post(self.URL, json=self.PAYLOAD)
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "new-env"
        assert data["provider_type"] == "e2b"
        assert data["image_ref"] == "ubuntu:22.04"
        assert data["capabilities"] == ["docker", "gpu"]

    def test_create_profile_accepts_harness_and_bootstrapper_capabilities(self, client: TestClient) -> None:
        caps = ["harness:opencodev1", "bootstrapper:farna-bootstrapper"]
        fake = _fake_profile(name="harness-env", provider_type="e2b", image_ref="ubuntu:22.04", capabilities=caps)
        payload = {**self.PAYLOAD, "capabilities": caps}
        with (
            patch(f"{_ROUTES}.create_environment_profile", new_callable=AsyncMock, return_value=fake) as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.post(self.URL, json=payload)
        assert resp.status_code == 201
        assert mock_create.call_args.kwargs["capabilities"] == caps
        assert resp.json()["capabilities"] == caps

    def test_create_profile_rejects_unknown_harness_capability(self, client: TestClient) -> None:
        payload = {**self.PAYLOAD, "capabilities": ["harness:unsupported"]}
        with patch(f"{_ROUTES}.set_rls_org"):
            resp = client.post(self.URL, json=payload)
        assert resp.status_code == 422
        assert "environment_profile_capability_invalid" in resp.text

    def test_create_profile_missing_provider_type_returns_422(self, client: TestClient) -> None:
        """provider_type is explicitly required ? no server-side local_docker default (FAR-587)."""
        with patch(f"{_ROUTES}.set_rls_org"):
            resp = client.post(self.URL, json={"name": "incomplete"})
        assert resp.status_code == 422
        assert "provider_type" in resp.text

    @pytest.mark.parametrize("provider_type", ["dangertier", "heroku", "", "LOCAL_DOCKER"])
    def test_create_profile_invalid_provider_type_returns_422(self, provider_type: str, client: TestClient) -> None:
        """provider_type is vocabulary-validated at the API boundary (FAR-587).

        An invalid value must 422 at the boundary — it must never reach the DB
        CHECK and surface there as a misleading 409.
        """
        with patch(f"{_ROUTES}.set_rls_org"):
            resp = client.post(self.URL, json={"name": "bad-type", "provider_type": provider_type})
        assert resp.status_code == 422
        assert "provider_type" in resp.text

    @pytest.mark.parametrize("provider_type", sorted(PROVIDER_TYPES))
    def test_create_profile_validates_only_the_vocabulary(self, provider_type: str, client: TestClient) -> None:
        """Every CHECK-vocabulary value passes the boundary validation.

        The boundary pattern (routes) must accept exactly the model CHECK
        vocabulary — otherwise a valid DB type would be un-reachable via the
        API. Parametrized from the PROVIDER_TYPES constant (FAR-595) so a
        new vocabulary member is exercised here automatically.
        """
        fake = _fake_profile(provider_type=provider_type)
        payload: dict[str, object] = {"name": "typed", "workspace_id": str(_WORKSPACE_ID), "provider_type": provider_type}
        if provider_type == "local":
            # FAR-3279: a local profile is OS-sandboxed only and must declare its sandbox engine.
            payload["config_json"] = {"sandbox": {"engine": "mxc"}}
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_create.return_value = fake
            resp = client.post(self.URL, json=payload)
        assert resp.status_code == 201

    def test_create_local_omitted_network_policy_is_stored_as_deny(self, client: TestClient) -> None:
        """FAR-3279: an API-created local profile omitting network_policy is DENY, not the schema default outbound."""
        fake = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="none")
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_create.return_value = fake
            resp = client.post(self.URL, json={"name": "local-default-deny", "workspace_id": str(_WORKSPACE_ID), "provider_type": "local", "config_json": {"sandbox": {"engine": "mxc"}}})
        assert resp.status_code == 201
        assert mock_create.call_args.kwargs["network_policy"] == "none"

    def test_create_local_explicit_outbound_network_policy_is_honoured(self, client: TestClient) -> None:
        fake = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="outbound")
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_create.return_value = fake
            resp = client.post(
                self.URL,
                json={"name": "local-outbound-opt-in", "workspace_id": str(_WORKSPACE_ID), "provider_type": "local", "config_json": {"sandbox": {"engine": "mxc"}}, "network_policy": "outbound"},
            )
        assert resp.status_code == 201
        assert mock_create.call_args.kwargs["network_policy"] == "outbound"

    def test_update_profile_invalid_provider_type_returns_422(self, client: TestClient) -> None:
        """The update boundary validates provider_type against the same vocabulary."""
        with (
            patch(f"{_ROUTES}.update_environment_profile"),
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"provider_type": "dangertier"})
        assert resp.status_code == 422
        assert "provider_type" in resp.text

    def test_create_profile_conflict(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_create.side_effect = IntegrityError("mock", "mock", "mock")
            resp = client.post(self.URL, json={"name": "dup", "workspace_id": str(_WORKSPACE_ID), "provider_type": "e2b"})
        assert resp.status_code == 409
        assert "already exists" in resp.json()["detail"]

    @pytest.mark.parametrize("persistence", ["retained", "cache"])
    def test_create_runner_docker_non_ephemeral_returns_422(self, persistence: str, client: TestClient) -> None:
        """The Bundled Runner LOCKS persistence to ephemeral (FAR-590 D4): the
        crud validator's ValueError maps to a typed 422, never a 500."""
        with (
            patch(f"{_ROUTES}.create_environment_profile", new_callable=AsyncMock, side_effect=ValueError("locked")),
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.post(self.URL, json={"name": "runner", "workspace_id": str(_WORKSPACE_ID), "provider_type": "runner_docker", "persistence_policy": persistence})
        assert resp.status_code == 422

    def test_create_profile_invalid_workspace_network_returns_422(self, client: TestClient) -> None:
        """A dangerous workspace_network rejected at the CRUD boundary maps to a
        typed 422 (FAR-1020) — the route must not surface it as a 500."""
        with (
            patch(
                f"{_ROUTES}.create_environment_profile",
                new_callable=AsyncMock,
                side_effect=WorkspaceNetworkValidationError("host"),
            ),
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.post(
                self.URL,
                json={"name": "runner", "workspace_id": str(_WORKSPACE_ID), "provider_type": "runner_docker", "config_json": {"workspace_network": "host"}},
            )
        assert resp.status_code == 422
        assert "workspace_network" in resp.json()["detail"]

    @pytest.mark.parametrize("persistence", ["retained", "cache"])
    def test_update_runner_docker_non_ephemeral_returns_422(self, persistence: str, client: TestClient) -> None:
        """The update path re-validates the merged row (validator parity)."""
        with (
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, side_effect=ValueError("locked")),
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"persistence_policy": persistence})
        assert resp.status_code == 422

    def test_update_profile_invalid_workspace_network_returns_422(self, client: TestClient) -> None:
        """The update route maps a CRUD WorkspaceNetworkValidationError to 422 (FAR-1020)."""
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=_fake_profile(provider_type="e2b")),
            patch(
                f"{_ROUTES}.update_environment_profile",
                new_callable=AsyncMock,
                side_effect=WorkspaceNetworkValidationError("host"),
            ),
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"config_json": {"workspace_network": "host"}})
        assert resp.status_code == 422
        assert "workspace_network" in resp.json()["detail"]


class TestGetProfile:
    URL = "/api/v1/environment-profiles"

    def test_get_profile_returns_200(self, client: TestClient) -> None:
        fake = _fake_profile()
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_get.return_value = fake
            resp = client.get(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "test-profile"
        assert data["image_ref"] == "python:3.12-slim"

    def test_get_profile_not_found(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_get.return_value = None
            resp = client.get(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Environment profile not found"


class TestUpdateProfile:
    URL = "/api/v1/environment-profiles"

    def test_update_profile_returns_200(self, client: TestClient) -> None:
        fake = _fake_profile(name="updated-name")
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_update.return_value = fake
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"name": "updated-name"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "updated-name"

    def test_update_profile_not_found(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_update.return_value = None
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"name": "nope"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Environment profile not found"

    def test_update_profile_conflict(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile"),
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_update.side_effect = IntegrityError("mock", "mock", "mock")
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"name": "dup"})
        assert resp.status_code == 409
        assert "already exists" in resp.json()["detail"]

    def test_update_transition_to_local_without_policy_stores_deny(self, client: TestClient) -> None:
        """FAR-3279: moving a profile to local without supplying network_policy omits it -> deny."""
        current = _fake_profile(provider_type="e2b", config_json={}, network_policy="outbound")
        updated = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="none")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=current),
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, return_value=updated) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(
                f"{self.URL}/{_PROFILE_ID}",
                json={"provider_type": "local", "config_json": {"sandbox": {"engine": "mxc"}}},
            )
        assert resp.status_code == 200
        assert mock_update.call_args.args[2]["network_policy"] == "none"

    def test_update_local_existing_explicit_outbound_is_preserved(self, client: TestClient) -> None:
        current = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="outbound")
        updated = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}, "timeout_seconds": 120}, network_policy="outbound")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=current),
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, return_value=updated) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(
                f"{self.URL}/{_PROFILE_ID}",
                json={"config_json": {"sandbox": {"engine": "mxc"}, "timeout_seconds": 120}},
            )
        assert resp.status_code == 200
        assert "network_policy" not in mock_update.call_args.args[2]

    def test_update_local_null_network_policy_is_stored_as_deny(self, client: TestClient) -> None:
        current = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="outbound")
        updated = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="none")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=current),
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, return_value=updated) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"network_policy": None})
        assert resp.status_code == 200
        assert mock_update.call_args.args[2]["network_policy"] == "none"

    def test_update_local_guard_missing_profile_returns_404(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=None),
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"config_json": {"sandbox": {"engine": "mxc"}}})
        assert resp.status_code == 404
        mock_update.assert_not_awaited()

    def test_update_profile_rejects_unknown_harness_capability(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"capabilities": ["harness:unsupported"]})
        assert resp.status_code == 422
        assert "environment_profile_capability_invalid" in resp.text
        mock_update.assert_not_awaited()

    def test_update_profile_normalizes_capabilities_to_capabilities_json(self, client: TestClient) -> None:
        updated = _fake_profile(capabilities=["docker", "gpu"])
        with (
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, return_value=updated) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"capabilities": ["docker", "gpu"]})
        assert resp.status_code == 200
        updates = mock_update.call_args.args[2]
        assert updates["capabilities_json"] == ["docker", "gpu"]
        assert "capabilities" not in updates
        assert "secret_refs_json" not in updates
        assert resp.json()["capabilities"] == ["docker", "gpu"]

    def test_update_profile_normalizes_secret_refs_to_secret_refs_json(self, client: TestClient) -> None:
        updated = _fake_profile(secret_refs=["vault-a", "vault-b"])
        with (
            patch(f"{_ROUTES}.update_environment_profile", new_callable=AsyncMock, return_value=updated) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json={"secret_refs": ["vault-a", "vault-b"]})
        assert resp.status_code == 200
        updates = mock_update.call_args.args[2]
        assert updates["secret_refs_json"] == ["vault-a", "vault-b"]
        assert "secret_refs" not in updates
        assert "capabilities_json" not in updates
        assert resp.json()["secret_refs"] == ["vault-a", "vault-b"]


class TestScopeChangeBindingGuard:
    """FAR-1558 F2: a profile scope change must never strand a binding.

    The pipeline -> profile team rule has three writers (bind time, pipeline
    scope change, profile scope change); this class pins the third — the one
    that could otherwise undo a valid bind AFTER the fact.
    """

    URL = "/api/v1/environment-profiles"
    _TEAM_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
    _TEAM_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")

    @staticmethod
    def _pipeline_row(owner_team_id: uuid.UUID | None) -> MagicMock:
        row = MagicMock()
        row.id = uuid.uuid4()
        row.owner_team_id = owner_team_id
        return row

    @staticmethod
    def _install_session(
        *,
        profile: MagicMock | None,
        bound: list[MagicMock],
        queries: list[str],
    ) -> None:
        """Serve the guard's two SELECTs and record every statement run.

        ``queries`` is the caller's recorder so a test can assert a lookup
        never happened (the "no scope change, no query" contract).
        """
        session = _make_mock_session()

        def _execute(stmt: Any, *args: Any, **kwargs: Any) -> MagicMock:
            sql = str(stmt)
            queries.append(sql)
            result = MagicMock()
            # Case-insensitive: SQLAlchemy renders ``FROM pipelines`` but the
            # needle must never be matched against an upper-cased haystack.
            if "from pipelines" in sql.lower():
                result.all.return_value = bound
                return result
            if "environment_profiles" in sql:
                result.scalar_one_or_none.return_value = profile
                return result
            # authz_enforce and anything else the strict default used to serve.
            result.scalar_one_or_none.return_value = True
            return result

        session.execute = AsyncMock(side_effect=_execute)

        async def override_session() -> AsyncMock:
            yield session

        app.dependency_overrides[get_db_session] = override_session

    def _put(
        self,
        client: TestClient,
        body: dict[str, Any],
        *,
        profile: MagicMock | None,
        bound: list[MagicMock],
        queries: list[str],
    ) -> tuple[Any, MagicMock]:
        self._install_session(profile=profile, bound=bound, queries=queries)
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_update.return_value = profile
            resp = client.put(f"{self.URL}/{_PROFILE_ID}", json=body)
        return resp, mock_update

    def test_mismatched_binding_refuses_the_flip_before_any_write(self, client: TestClient) -> None:
        """Org-visible profile with a team-B binding, flipped team-A-private."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": "team", "owner_team_id": str(self._TEAM_A)},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[self._pipeline_row(self._TEAM_B)],
            queries=queries,
        )
        assert resp.status_code == 422, resp.text
        assert "environment_profile_binding_team_mismatch" in resp.json()["detail"]
        # Fail closed BEFORE the mutation: the CRUD write never runs.
        mock_update.assert_not_called()

    def test_matching_binding_allows_the_flip(self, client: TestClient) -> None:
        """The mirror direction: same flip, but every binding already matches."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": "team", "owner_team_id": str(self._TEAM_A)},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[self._pipeline_row(self._TEAM_A), self._pipeline_row(self._TEAM_A)],
            queries=queries,
        )
        assert resp.status_code == 200, resp.text
        mock_update.assert_called_once()
        # Discriminating: the check RAN and passed — a skipped guard would also
        # return 200, so the pipeline lookup must be observed.
        assert any("from pipelines" in q.lower() for q in queries), queries

    def test_team_flip_with_no_bindings_is_allowed(self, client: TestClient) -> None:
        """Nothing is bound, so nothing can be stranded."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": "team", "owner_team_id": str(self._TEAM_A)},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[],
            queries=queries,
        )
        assert resp.status_code == 200, resp.text
        mock_update.assert_called_once()
        assert any("from pipelines" in q.lower() for q in queries), queries

    def test_team_flip_without_an_owner_team_is_refused(self, client: TestClient) -> None:
        """Team-private with NO owner team is owned by nobody — fail closed.

        FAR-2919: the SHARED transition validator now refuses the assignment
        outright (``owner_team_id is required when visibility is 'team'``)
        before the binding scan runs, so the refusal no longer depends on a
        binding existing. Status stays 422; the write still never runs.
        """
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": "team"},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[self._pipeline_row(self._TEAM_A)],
            queries=queries,
        )
        assert resp.status_code == 422, resp.text
        assert "owner_team_id is required" in resp.json()["detail"]
        mock_update.assert_not_called()
        # Refused before the binding scan — the earlier of the two guards.
        assert not any("from pipelines" in q.lower() for q in queries), queries

    def test_moving_the_owner_team_off_a_matching_binding_is_refused(self, client: TestClient) -> None:
        """A team-private profile whose owner team moves away from its bindings."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"owner_team_id": str(self._TEAM_B)},
            profile=_fake_profile(visibility="team", owner_team_id=self._TEAM_A),
            bound=[self._pipeline_row(self._TEAM_A)],
            queries=queries,
        )
        assert resp.status_code == 422, resp.text
        assert "environment_profile_binding_team_mismatch" in resp.json()["detail"]
        mock_update.assert_not_called()

    def test_assigning_an_owner_team_while_org_visible_is_never_checked(self, client: TestClient) -> None:
        """Org-visible profiles are compatible with every pipeline, so the
        binding query must not even run (and cannot block the change)."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"owner_team_id": str(self._TEAM_A)},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[self._pipeline_row(self._TEAM_B)],
            queries=queries,
        )
        assert resp.status_code == 200, resp.text
        mock_update.assert_called_once()
        assert not any("from pipelines" in q.lower() for q in queries), queries

    def test_a_non_scope_change_never_consults_bindings(self, client: TestClient) -> None:
        """A plain field edit (name) must not query pipelines at all."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"name": "renamed"},
            profile=_fake_profile(visibility="team", owner_team_id=self._TEAM_A),
            bound=[self._pipeline_row(self._TEAM_B)],
            queries=queries,
        )
        assert resp.status_code == 200, resp.text
        mock_update.assert_called_once()
        assert not any("environment_profiles" in q for q in queries), queries
        assert not any("from pipelines" in q.lower() for q in queries), queries

    def test_null_visibility_is_not_treated_as_team_private(self, client: TestClient) -> None:
        """``visibility: null`` cannot satisfy the team branch of the rule —
        it falls through to the org arm and the write path rejects it (NOT
        NULL) instead of being mis-validated here."""
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": None},
            profile=_fake_profile(visibility="org", owner_team_id=None),
            bound=[self._pipeline_row(self._TEAM_B)],
            queries=queries,
        )
        # The guard does not refuse it (org arm), and the CRUD stub accepts it.
        assert resp.status_code == 200, resp.text
        mock_update.assert_called_once()
        assert not any("from pipelines" in q.lower() for q in queries), queries

    def test_scope_change_on_a_missing_profile_404s_before_the_write(self, client: TestClient) -> None:
        """A scope change for a profile that does not exist 404s, no write.

        The route resolves the CURRENT row in-transaction to feed the shared
        transition validator, so the 404 is raised there — with the same
        detail the tail-of-route check uses — and the update call is never
        attempted (FAR-2919: the ownership check must not 403 a row that is
        not there, and nothing must be written). The binding guard still does
        not run its team-blind pipeline scan.
        """
        queries: list[str] = []
        resp, mock_update = self._put(
            client,
            {"visibility": "team", "owner_team_id": str(self._TEAM_A)},
            profile=None,
            bound=[self._pipeline_row(self._TEAM_B)],
            queries=queries,
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "Environment profile not found"
        mock_update.assert_not_called()
        # Early return BEFORE the binding scan: the pipelines query never ran.
        assert not any("from pipelines" in q.lower() for q in queries), queries


class TestDeleteProfile:
    URL = "/api/v1/environment-profiles"

    def test_delete_profile_returns_204(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile", new=AsyncMock(return_value=_fake_profile(visibility="team", owner_team_id=_TEAM_A))),
            patch(f"{_ROUTES}.soft_delete_environment_profile") as mock_delete,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_delete.return_value = _fake_profile()
            resp = client.delete(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 204

    def test_delete_profile_not_found(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile", new=AsyncMock(return_value=_fake_profile())),
            patch(f"{_ROUTES}.soft_delete_environment_profile") as mock_delete,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_delete.return_value = None
            resp = client.delete(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Environment profile not found"

    def test_delete_hidden_cross_team_profile_returns_404_without_reference_scan(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile", new=AsyncMock(return_value=None)),
            patch(f"{_ROUTES}.find_environment_profile_references", new=AsyncMock()) as find_refs,
            patch(f"{_ROUTES}.soft_delete_environment_profile", new=AsyncMock()) as delete,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            resp = client.delete(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Environment profile not found"
        find_refs.assert_not_awaited()
        delete.assert_not_awaited()

    def test_delete_referenced_profile_returns_generic_409_and_logs_full_labels(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        labels = ["pipeline:hidden-pipeline", "composite_template:hidden-template:leaf"]
        with (
            patch(f"{_ROUTES}.get_environment_profile", new=AsyncMock(return_value=_fake_profile())),
            patch(f"{_ROUTES}.find_environment_profile_references", new=AsyncMock(return_value=labels)),
            patch(f"{_ROUTES}.soft_delete_environment_profile", new=AsyncMock()) as delete,
            patch(f"{_ROUTES}.set_rls_org"),
            caplog.at_level(logging.WARNING, logger=_ROUTES),
        ):
            resp = client.delete(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert "environment_profile_in_use" in detail
        assert "hidden-pipeline" not in detail
        assert "hidden-template" not in detail
        assert "hidden-pipeline" in caplog.text
        assert "hidden-template" in caplog.text
        delete.assert_not_awaited()

    def test_delete_race_in_use_conflict_returns_generic_409(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from farna.db.crud.environment_profile import EnvironmentProfileInUseError

        labels = ["pipeline:hidden-pipeline"]
        with (
            patch(f"{_ROUTES}.get_environment_profile", new=AsyncMock(return_value=_fake_profile())),
            patch(f"{_ROUTES}.find_environment_profile_references", new=AsyncMock(return_value=[])),
            patch(
                f"{_ROUTES}.soft_delete_environment_profile",
                new=AsyncMock(side_effect=EnvironmentProfileInUseError(_PROFILE_ID, labels)),
            ),
            patch(f"{_ROUTES}.set_rls_org"),
            caplog.at_level(logging.WARNING, logger=_ROUTES),
        ):
            resp = client.delete(f"{self.URL}/{_PROFILE_ID}")
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert "environment_profile_in_use" in detail
        assert "hidden-pipeline" not in detail
        assert "hidden-pipeline" in caplog.text


class TestRestoreProfile:
    URL = "/api/v1/environment-profiles"

    def test_restore_profile_returns_200(self, client: TestClient) -> None:
        fake = _fake_profile()
        with (
            patch(f"{_ROUTES}.restore_environment_profile") as mock_restore,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_restore.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/restore")
        assert resp.status_code == 200
        assert resp.json()["name"] == "test-profile"

    def test_restore_profile_not_found(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.restore_environment_profile") as mock_restore,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_restore.return_value = None
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/restore")
        assert resp.status_code == 404


class TestProfileTestEndpoint:
    URL = "/api/v1/environment-profiles"

    def test_profile_test_profile_not_found(self, client: TestClient) -> None:
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
        ):
            mock_get.return_value = None
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Environment profile not found"

    @staticmethod
    def _stub_hub(provider_type: str) -> RuntimeProviderHub:
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-ref-001")
        provider.exec_command = AsyncMock(return_value=MagicMock(exit_code=0, stdout="ok", stderr="", duration_ms=1))
        provider.destroy_workspace = AsyncMock()
        provider.close = AsyncMock()
        hub.register(provider_type, provider)
        return hub

    def test_profile_test_streams_sse(self, client: TestClient) -> None:
        fake = _fake_profile()
        hub = self._stub_hub(str(fake.provider_type))
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text

    def test_profile_test_missing_required_capability_refuses_before_provisioning(self, client: TestClient) -> None:
        fake = _fake_profile()
        hub = RuntimeProviderHub()
        provider = SimpleNamespace(
            provider_id="missing-exec",
            create_workspace=AsyncMock(return_value="ws-ref-never"),
            destroy_workspace=AsyncMock(),
            close=AsyncMock(),
        )
        hub.register(str(fake.provider_type), provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        body = resp.text
        assert '"event": "failed"' in body
        assert "does not provide required capabilities" in body
        assert "workspace.exec" in body
        assert '"event": "provisioned"' not in body
        provider.create_workspace.assert_not_called()

    def test_profile_test_unbound_required_slot_refuses_before_provisioning(self, client: TestClient) -> None:
        fake = _fake_profile()
        hub = RuntimeProviderHub()  # real hub: the profile's provider is unbound
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        body = resp.text
        assert '"event": "failed"' in body
        assert "required slot 'execution_environment' is unbound" in body
        assert "workspace.create" in body
        assert "FARNA_CONTROL_DOCKER_HOST" in body
        assert "binding.unbound_slot" not in body
        assert '"event": "provisioned"' not in body

    def test_profile_test_unconfigured_provider_streams_failed_event(self, client: TestClient) -> None:
        """No silent local fallback: an unresolvable profile surfaces the typed error (FAR-587)."""
        fake = _fake_profile()
        hub = RuntimeProviderHub()  # nothing registered
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "failed" in resp.text
        expected = str(ProviderNotConfiguredError("local_docker", "FARNA_CONTROL_DOCKER_HOST"))
        assert expected in resp.text
        assert "provisioning" in resp.text

    def test_profile_test_air_gap_on_e2b_streams_failed_before_provisioning(self, client: TestClient, enable_air_gap: None) -> None:
        """FAR-1784: air-gap ON + a stored E2B profile must refuse, not provision.

        The profile LISTING hides E2B while the mode is on, but a by-id test
        call (or a create-then-test) must not reach ``create_workspace`` — the
        sandbox would be off-perimeter. The refusal names the provider type and
        the remediation, and no hub is even built.
        """
        fake = _fake_profile(provider_type="e2b")
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-ref-air-gap")
        provider.close = AsyncMock()
        hub.register("e2b", provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub) as mock_get_hub,
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")

        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        body = resp.text
        assert "provisioning" in body
        assert '"event": "failed"' in body
        # Names the offending provider type AND the in-perimeter remediation.
        assert "e2b" in body
        assert "runner_docker" in body
        assert "kubernetes" in body
        assert "air-gap" in body.lower()
        # Never provisioned, never even built a hub.
        assert "provisioned" not in body
        assert "command_complete" not in body
        provider.create_workspace.assert_not_awaited()
        mock_get_hub.assert_not_called()

    def test_profile_test_air_gap_on_runner_docker_streams_through(self, client: TestClient, enable_air_gap: None) -> None:
        """FAR-1784: air-gap ON must NOT block the in-perimeter runner_docker path."""
        fake = _fake_profile(provider_type="runner_docker")
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-ref-runner")
        provider.exec_command = AsyncMock(return_value=MagicMock(exit_code=0, stdout="ok", stderr="", duration_ms=1))
        provider.destroy_workspace = AsyncMock()
        provider.close = AsyncMock()
        hub.register("runner_docker", provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")

        assert resp.status_code == 200
        assert "provisioned" in resp.text
        assert "Sandbox created via" in resp.text
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        provider.create_workspace.assert_awaited_once()

    def test_profile_test_air_gap_off_e2b_is_unchanged(self, client: TestClient, disable_air_gap: None) -> None:
        """FAR-1784: with air-gap OFF the E2B sandbox test behaves exactly as before."""
        fake = _fake_profile(provider_type="e2b")
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-ref-e2b")
        provider.exec_command = AsyncMock(return_value=MagicMock(exit_code=0, stdout="ok", stderr="", duration_ms=1))
        provider.destroy_workspace = AsyncMock()
        provider.close = AsyncMock()
        hub.register("e2b", provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")

        assert resp.status_code == 200
        assert "provisioned" in resp.text
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        assert '"event": "failed"' not in resp.text
        provider.create_workspace.assert_awaited_once()

    def test_profile_test_selected_on_docker_refuses_not_fail_open(self, client: TestClient) -> None:
        """FAR-1085 regression: profile 'selected' on a Docker-tier profile must
        refuse (SandboxTierRefusedError) rather than silently granting outbound.

        Before the fix, _build_workspace_spec mapped the refusal to
        egress_policy='outbound' — a fail-open that gave full internet to a
        profile that asked for an allowlist.
        """
        fake = _fake_profile(network_policy="selected")
        hub = self._stub_hub("local_docker")
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        body = resp.text
        assert "failed" in body
        assert "refused" in body.lower()
        # Must NOT have proceeded to provisioning/provisioned — the refusal
        # fires before the provider is called.
        assert "provisioned" not in body
        assert "command_complete" not in body

    def test_profile_test_local_docker_resolves_as_docker_tier(self, client: TestClient) -> None:
        """FAR-1085 regression: local_docker must map to tier 'docker', not 'local'.

        Before the fix, local_docker mapped to 'local' which accepted the
        default posture but refused everything else. As a Docker alias it
        must map to 'docker' — which accepts default+deny_all but refuses
        'selected' (no host-allowlist mechanism).
        """
        # local_docker + outbound (maps to default) should succeed on docker tier
        fake = _fake_profile(network_policy="outbound")
        hub = self._stub_hub("local_docker")
        provider = hub.get("local_docker")
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        spec = provider.create_workspace.await_args.args[0]  # type: ignore[union-attr]
        assert spec.egress_broker_enabled is True
        assert spec.egress_policy == "outbound"

    def test_profile_test_streams_egress_broker_error_code(self, client: TestClient) -> None:
        from farna.core.egress_mediation import EgressMediatorUnavailableError

        fake = _fake_profile(network_policy="outbound")
        hub = self._stub_hub("local_docker")
        provider = hub.get("local_docker")
        provider.create_workspace = AsyncMock(  # type: ignore[union-attr]
            side_effect=EgressMediatorUnavailableError("mediator is down")
        )
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert '"event": "failed"' in resp.text
        assert "egress.mediator_unavailable" in resp.text
        assert "mediator is down" in resp.text
        assert '"event": "provisioned"' not in resp.text
        provider.destroy_workspace.assert_not_awaited()  # type: ignore[union-attr]

    def test_profile_test_unknown_provider_type_refuses_not_fail_open(self, client: TestClient) -> None:
        """FAR-1085 regression: an unrecognised provider_type must refuse, not
        silently default to the enforceable 'e2b' tier.

        Before the fix, _tier_map.get(provider_type, "e2b") mapped any unknown
        provider to e2b — the fail-open the reviewer flagged. An unknown tier
        must fail closed with a refusal. (FAR-1051 note: this uses a type that
        is NOT in the PROVIDER_TYPES vocabulary — ``kubernetes`` is a real
        tier now and is covered by its own test below.)
        """
        fake = _fake_profile(provider_type="quantum_entangler", network_policy="outbound")
        hub = self._stub_hub("quantum_entangler")
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "failed" in resp.text
        assert "refused" in resp.text.lower()
        assert "unknown tier" in resp.text.lower()
        # Must NOT have provisioned — the refusal fires before the provider call.
        assert "provisioned" not in resp.text

    def test_profile_test_kubernetes_resolves_as_the_kubernetes_tier(self, client: TestClient) -> None:
        """FAR-1051: a kubernetes profile is no longer an 'unknown tier'.

        The tier is sourced from the provider registry, so the posture this
        tier CAN enforce (the unrestricted default behind ``outbound``)
        provisions normally instead of refusing a supported configuration.
        """
        fake = _fake_profile(provider_type="kubernetes", network_policy="outbound")
        hub = self._stub_hub("kubernetes")
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        assert "unknown tier" not in resp.text.lower()

    def test_profile_test_kubernetes_none_refuses_naming_networkpolicy(self, client: TestClient) -> None:
        """FAR-1051: the unenforceable posture on Kubernetes refuses (fail
        closed) and the refusal names where the control actually lives —
        never a silent downgrade to outbound."""
        fake = _fake_profile(provider_type="kubernetes", network_policy="none")
        hub = self._stub_hub("kubernetes")
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        body = resp.text.lower()
        assert "failed" in body
        assert "refused" in body
        assert "networkpolicy" in body
        assert "provisioned" not in body

    def test_profile_test_local_missing_sandbox_setting_streams_failed_without_hub(self, client: TestClient) -> None:
        fake = _fake_profile(provider_type="local", config_json={}, network_policy="none")
        hub = self._stub_hub("local")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=fake),
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub) as mock_get_hub,
        ):
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "failed" in resp.text
        assert "must declare an OS sandbox" in resp.text
        assert "provisioned" not in resp.text
        mock_get_hub.assert_not_called()

    def test_profile_test_local_selected_policy_is_refused_without_hub(self, client: TestClient) -> None:
        fake = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="selected")
        hub = self._stub_hub("local")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=fake),
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub) as mock_get_hub,
        ):
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "failed" in resp.text
        assert "cannot enforce" in resp.text
        assert "provisioned" not in resp.text
        mock_get_hub.assert_not_called()

    def test_profile_test_local_missing_executor_streams_failed_without_hub(self, client: TestClient) -> None:
        from farna.core.runtime_provider.process_sandbox import SandboxExecutorUnavailableError

        fake = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="none")
        hub = self._stub_hub("local")
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=fake),
            patch(f"{_ROUTES}.set_rls_org"),
            patch(
                f"{_ROUTES}.discover_executor",
                new_callable=AsyncMock,
                side_effect=SandboxExecutorUnavailableError("No OS-sandbox executor found on this host", reason="missing"),
            ),
            patch(f"{_ROUTES}._get_hub", return_value=hub) as mock_get_hub,
        ):
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "failed" in resp.text
        assert "No OS-sandbox executor" in resp.text
        assert "provisioned" not in resp.text
        mock_get_hub.assert_not_called()

    @pytest.mark.parametrize(
        ("network_policy", "expected_spec_egress"),
        [
            pytest.param("none", "none", id="none-denied"),
            pytest.param("outbound", "outbound", id="outbound-explicit"),
        ],
    )
    def test_profile_test_local_uses_platform_probe_and_same_egress_resolution(
        self,
        client: TestClient,
        network_policy: str,
        expected_spec_egress: str,
    ) -> None:
        import sys

        from farna.core.runtime_provider.process_sandbox import SandboxExecutorInfo

        fake = _fake_profile(provider_type="local", config_json={"sandbox": {"engine": "mxc"}}, network_policy=network_policy)
        hub = self._stub_hub("local")
        provider = hub.get("local")  # type: ignore[union-attr]
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=fake),
            patch(f"{_ROUTES}.set_rls_org"),
            patch(
                f"{_ROUTES}.discover_executor",
                new_callable=AsyncMock,
                return_value=SandboxExecutorInfo(path="wxc-exec.exe", tier="fake", needs_dacl_augmentation=False),
            ),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        spec = provider.create_workspace.await_args.args[0]
        assert spec.egress_policy == expected_spec_egress
        probe_command = provider.exec_command.await_args.args[1]
        if sys.platform == "win32":
            assert probe_command[:3] == ["cmd.exe", "/d", "/c"]
            assert "echo" in probe_command[3].lower()
        else:
            assert probe_command[0] == "echo"

    @pytest.mark.parametrize(
        ("provider_type", "config_json", "network_policy"),
        [
            pytest.param("local", {"sandbox": {"engine": "mxc"}}, "none", id="local-os-sandbox"),
            pytest.param("local_docker", {}, "outbound", id="local-docker"),
            pytest.param("runner_docker", {}, "outbound", id="runner-docker"),
            pytest.param("e2b", {}, "outbound", id="e2b"),
            pytest.param("kubernetes", {}, "outbound", id="kubernetes"),
        ],
    )
    def test_profile_test_probe_command_is_runnable_in_each_profile_sandbox(
        self,
        client: TestClient,
        provider_type: str,
        config_json: dict[str, Any],
        network_policy: str,
    ) -> None:
        """The probe command follows the PROFILE's sandbox OS, not the host's.

        A ``local`` profile executes on this host, so its command must actually
        run here (Windows has no ``echo.exe``). Every container/remote provider
        runs in a POSIX sandbox, so it must always receive the POSIX ``echo``
        argv - never a host-selected ``cmd.exe`` one.
        """
        import subprocess
        import sys

        from farna.core.runtime_provider.process_sandbox import SandboxExecutorInfo

        fake = _fake_profile(provider_type=provider_type, config_json=config_json, network_policy=network_policy)
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-probe")
        provider.exec_command = AsyncMock(return_value=MagicMock(exit_code=0, stdout="Hello from Farna Control sandbox", stderr="", duration_ms=1))
        provider.destroy_workspace = AsyncMock()
        provider.close = AsyncMock()
        hub.register(provider_type, provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile", new_callable=AsyncMock, return_value=fake),
            patch(f"{_ROUTES}.set_rls_org"),
            patch(
                f"{_ROUTES}.discover_executor",
                new_callable=AsyncMock,
                return_value=SandboxExecutorInfo(path="wxc-exec", tier="fake", needs_dacl_augmentation=False),
            ),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")

        assert resp.status_code == 200
        assert "command_complete" in resp.text
        assert "destroyed" in resp.text
        probe_command = provider.exec_command.await_args.args[1]
        if provider_type == "local":
            # The host-native command must actually execute in this host's shell.
            completed = subprocess.run(  # noqa: S603 - fixed argv from the route, no shell, no untrusted input
                probe_command, capture_output=True, text=True, timeout=30, check=False
            )
            assert completed.returncode == 0
            assert "Hello from Farna Control sandbox" in completed.stdout
            if sys.platform == "win32":
                assert probe_command[:3] == ["cmd.exe", "/d", "/c"]
            else:
                assert probe_command == ["echo", "Hello from Farna Control sandbox"]
        else:
            # POSIX sandbox: the exact POSIX argv, never a host-selected shell.
            assert probe_command == ["echo", "Hello from Farna Control sandbox"]

    def test_profile_test_unexpected_provider_error_streams_failed(self, client: TestClient) -> None:
        """An unexpected provider error mid-stream surfaces the generic failed
        event (never a 500) and is not mistaken for a tier refusal."""
        fake = _fake_profile()
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(side_effect=RuntimeError("provider exploded"))
        provider.close = AsyncMock()
        hub.register(str(fake.provider_type), provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")
        assert resp.status_code == 200
        assert "failed" in resp.text
        assert "check server logs" in resp.text

    def test_profile_test_failure_after_provision_destroys_the_workspace(self, client: TestClient) -> None:
        """A failure after provisioning tears the workspace down before the failed event."""
        fake = _fake_profile()
        hub = RuntimeProviderHub()
        provider = MagicMock()
        provider.create_workspace = AsyncMock(return_value="ws-ref-err")
        provider.exec_command = AsyncMock(side_effect=RuntimeError("exec exploded"))
        provider.destroy_workspace = AsyncMock()
        provider.close = AsyncMock()
        hub.register(str(fake.provider_type), provider)
        with (
            patch(f"{_ROUTES}.get_environment_profile") as mock_get,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}._get_hub", return_value=hub),
        ):
            mock_get.return_value = fake
            resp = client.post(f"{self.URL}/{_PROFILE_ID}/test")

        assert resp.status_code == 200
        assert "check server logs" in resp.text
        provider.destroy_workspace.assert_awaited_once_with("ws-ref-err")


class TestSandboxStreamHelpers:
    """Direct coverage of the sandbox-stream teardown helpers."""

    async def test_cleanup_failed_sandbox_reraises_http_exception(self) -> None:
        from fastapi import HTTPException

        from farna.api.routes.environment_profiles import _cleanup_failed_sandbox

        provider = MagicMock()
        provider.destroy_workspace = AsyncMock(side_effect=HTTPException(status_code=503, detail="boom"))

        with pytest.raises(HTTPException):
            await _cleanup_failed_sandbox(provider, "ws-ref")

    async def test_cleanup_failed_sandbox_logs_and_swallows_other_errors(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.api.routes.environment_profiles import _cleanup_failed_sandbox

        provider = MagicMock()
        provider.destroy_workspace = AsyncMock(side_effect=RuntimeError("teardown exploded"))

        await _cleanup_failed_sandbox(provider, "ws-ref")

        assert "Failed to clean up sandbox ws-ref after error" in caplog.text

    async def test_close_runtime_hub_with_no_hub_is_a_noop(self) -> None:
        from farna.api.routes.environment_profiles import _close_runtime_hub

        assert await _close_runtime_hub(None) is None

    async def test_close_runtime_hub_logs_a_close_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.api.routes.environment_profiles import _close_runtime_hub

        hub = MagicMock()
        hub.aclose = AsyncMock(side_effect=RuntimeError("close exploded"))

        await _close_runtime_hub(hub)

        assert "Failed to close runtime provider hub" in caplog.text


_PROBE_CMD_WINDOWS = ["cmd.exe", "/d", "/c", "echo Hello from Farna Control sandbox"]
_PROBE_CMD_POSIX = ["echo", "Hello from Farna Control sandbox"]


class TestSandboxProbeCommand:
    """FAR-3279: the echo probe follows the PROFILE sandbox OS, not the host."""

    def test_local_on_windows_uses_cmd_exe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.routes import environment_profiles as routes

        monkeypatch.setattr(routes.sys, "platform", "win32")
        assert routes._sandbox_probe_command("local") == _PROBE_CMD_WINDOWS

    def test_local_on_windows_normalizes_case_and_whitespace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.routes import environment_profiles as routes

        monkeypatch.setattr(routes.sys, "platform", "win32")
        assert routes._sandbox_probe_command("  LOCAL ") == _PROBE_CMD_WINDOWS

    @pytest.mark.parametrize("provider_type", ["local_docker", "runner_docker", "e2b", "kubernetes", "", None])
    def test_non_local_on_windows_stays_posix(self, monkeypatch: pytest.MonkeyPatch, provider_type: str | None) -> None:
        from farna.api.routes import environment_profiles as routes

        monkeypatch.setattr(routes.sys, "platform", "win32")
        assert routes._sandbox_probe_command(provider_type) == _PROBE_CMD_POSIX

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_local_on_posix_uses_echo(self, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
        from farna.api.routes import environment_profiles as routes

        monkeypatch.setattr(routes.sys, "platform", platform)
        assert routes._sandbox_probe_command("local") == _PROBE_CMD_POSIX


def test_get_hub_builds_fresh_hub() -> None:
    """_get_hub() returns a live RuntimeProviderHub built from process settings."""
    from farna.api.routes.environment_profiles import _get_hub

    hub = _get_hub()

    assert isinstance(hub, RuntimeProviderHub)


def test_get_hub_applies_runs_worker_concurrency_split(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.runtime_config.key_bridge as key_bridge
    import farna.settings as settings_module
    from farna.api.routes import environment_profiles as routes

    captured: list[int] = []
    real_build_hub = routes.build_hub

    def fake_build_hub(max_local_concurrency: int | None = None) -> Any:
        hub = real_build_hub(max_local_concurrency=max_local_concurrency)
        captured.append(hub.get("local")._max_concurrency)
        return hub

    monkeypatch.setattr(routes, "build_hub", fake_build_hub)
    monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
    monkeypatch.setattr(key_bridge, "get_override", lambda key: "3" if key == "FARNA_CONTROL_MAX_LOCAL_CONCURRENCY" else None)
    monkeypatch.setattr(settings_module, "get_settings", lambda: SimpleNamespace(max_local_concurrency=2))
    monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
    monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)

    routes._get_hub()
    monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "0")
    routes._get_hub()

    assert captured == [1, 2]


def test_egress_tier_for_provider_type_sources_aliases_and_fails_closed() -> None:
    """FAR-1085: the egress tier is sourced from the provider registry.

    ``local_docker`` is a Docker alias (``DockerRuntimeProvider.provider_aliases``)
    so it resolves to the 'docker' tier; ``k8s`` is the Kubernetes alias
    (FAR-1051) so it resolves to 'kubernetes'; an empty or unknown provider
    type resolves to ``None`` so the caller fails closed.
    """
    from farna.api.routes.environment_profiles import _egress_tier_for_provider_type

    assert _egress_tier_for_provider_type("e2b") == "e2b"
    assert _egress_tier_for_provider_type("runner_docker") == "docker"
    assert _egress_tier_for_provider_type("local_docker") == "docker"
    assert _egress_tier_for_provider_type("local") == "local"
    assert _egress_tier_for_provider_type("") is None
    assert _egress_tier_for_provider_type("quantum_entangler") is None
    # FAR-1051: the Kubernetes provider maps to its own tier, alias included.
    assert _egress_tier_for_provider_type("kubernetes") == "kubernetes"
    assert _egress_tier_for_provider_type("k8s") == "kubernetes"


def test_egress_tier_for_provider_type_skips_unimportable_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """An optional provider extra that is not installed is skipped, not fatal.

    The Docker provider imports ``aiodocker`` (an optional extra); when that
    module is absent the alias scan must continue rather than raising, so an
    E2B profile still resolves while the unimportable provider is ignored.
    """
    import importlib

    from farna.api.routes.environment_profiles import _egress_tier_for_provider_type

    real_import_module = importlib.import_module

    def _import_module(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "farna.core.runtime_provider.e2b":
            raise ImportError("e2b extra not installed")
        return real_import_module(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", _import_module)

    assert _egress_tier_for_provider_type("e2b") is None
    assert _egress_tier_for_provider_type("local_docker") == "docker"


# ---------------------------------------------------------------------------
# FAR-1050: canonical -> WorkspaceSpec egress mapping must be LOSSLESS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("canonical", "expected_spec_value", "expected_allows_internet"),
    [
        pytest.param(None, "outbound", True, id="default-allows"),
        pytest.param("deny_all", "none", False, id="deny-all-denies"),
        pytest.param("selected", "selected", False, id="selected-denies"),
        pytest.param("bogus_policy", "none", False, id="unknown-fails-closed"),
    ],
)
def test_spec_egress_for_canonical_is_lossless(
    canonical: str | None,
    expected_spec_value: str,
    expected_allows_internet: bool,
) -> None:
    """FAR-1050 regression: canonical 'selected' must NOT collapse into the
    permissive 'outbound' (the ADR 040 fail-open defect class)."""
    from farna.core.pipeline_engine.egress import spec_egress_for_canonical
    from farna.core.runtime_provider.e2b import _egress_allows_internet

    mapped = spec_egress_for_canonical(canonical)

    assert mapped == expected_spec_value
    assert _egress_allows_internet(mapped) is expected_allows_internet


def test_build_workspace_spec_profile_none_denies_internet() -> None:
    """profile network_policy='none' -> canonical deny_all -> spec 'none' -> E2B denies internet."""
    from farna.api.routes.environment_profiles import _build_workspace_spec
    from farna.core.runtime_provider.e2b import _egress_allows_internet

    spec = _build_workspace_spec(_fake_profile(network_policy="none", provider_type="e2b"))

    assert spec.egress_policy == "none"
    assert _egress_allows_internet(spec.egress_policy) is False


def test_build_workspace_spec_profile_outbound_allows_internet() -> None:
    """profile network_policy='outbound' -> canonical None -> spec 'outbound' -> E2B allows internet."""
    from farna.api.routes.environment_profiles import _build_workspace_spec
    from farna.core.runtime_provider.e2b import _egress_allows_internet

    spec = _build_workspace_spec(_fake_profile(network_policy="outbound", provider_type="e2b"))

    assert spec.egress_policy == "outbound"
    assert _egress_allows_internet(spec.egress_policy) is True


def test_build_workspace_spec_timeout_default_matches_template_constant() -> None:
    """FAR-1494: the sandbox-test route's workspace-spec timeout DEFAULT is
    sourced from the shared template constant. This is the coupling guard for
    the site this PR changed (``_build_workspace_spec``, used by the
    ``/environment-profiles/{id}/test`` path): a profile whose ``config_json``
    omits ``timeout_seconds`` must fall back to
    ``TEMPLATE_CONFIG_JSON["timeout_seconds"]``. This catches divergence
    between this site and the constant; a pure constant-value drift is not
    detected here (the site and the assertion move together) and is covered by
    the constant-pinning tests in
    ``tests/unit/core/bundled_runner/test_profile.py``.
    """
    from farna.api.routes.environment_profiles import _build_workspace_spec
    from farna.core.bundled_runner.profile import TEMPLATE_CONFIG_JSON

    spec = _build_workspace_spec(_fake_profile(provider_type="e2b", config_json={"memory_mb": 1024}))

    assert spec.timeout_seconds == TEMPLATE_CONFIG_JSON["timeout_seconds"]


def test_build_workspace_spec_selected_produces_deny_internet_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-1050 end-to-end: a profile with network_policy='selected' must
    produce a WorkspaceSpec whose egress_policy makes
    _egress_allows_internet() return False � never 'outbound'.

    resolve_egress is stubbed to a NON-refusing 'selected' resolution
    (allowlist present) because the sandbox-test route carries no
    profile-level allowlist today, so the real upstream refuses 'selected'
    before the mapper runs. The mapper is what is under test here; the
    refusal behaviour itself is asserted separately by
    test_build_workspace_spec_selected_refuses_without_allowlist.
    """
    from farna.api.routes.environment_profiles import _build_workspace_spec
    from farna.core.pipeline_engine.egress import EgressResolution
    from farna.core.runtime_provider.e2b import _egress_allows_internet

    selected_with_allowlist = EgressResolution(
        policy="selected",
        allowlist=[{"host": "api.github.com", "port": 443}],
        refusal=None,
    )
    monkeypatch.setattr("farna.core.pipeline_engine.egress.resolve_egress", lambda **_kwargs: selected_with_allowlist)

    spec = _build_workspace_spec(_fake_profile(network_policy="selected", provider_type="e2b"))

    assert spec.egress_policy == "selected"
    assert _egress_allows_internet(spec.egress_policy) is False
    # Guard against the pre-fix collapse: the spec value must never be the
    # permissive dialect value for a restrictive canonical policy.
    assert spec.egress_policy != "outbound"
    # FAR-1050 review follow-up: the selected-mode allowlist must ride the
    # WorkspaceSpec metadata carrier (the key the E2B provider reads), not be
    # dropped — otherwise 'selected' would behave as deny_all.
    assert json.loads(spec.workspace_metadata["egress_allowlist"]) == [{"host": "api.github.com", "port": 443}]


def test_build_workspace_spec_selected_refuses_without_allowlist() -> None:
    """Current real-path behaviour: with no profile-level allowlist the
    upstream resolver refuses 'selected' BEFORE the mapper runs � a loud
    refusal, never a silently permissive spec."""
    from farna.api.routes.environment_profiles import _build_workspace_spec
    from farna.core.pipeline_engine.sandbox_errors import SandboxTierRefusedError

    with pytest.raises(SandboxTierRefusedError, match="non-empty allowlist"):
        _build_workspace_spec(_fake_profile(network_policy="selected", provider_type="e2b"))


# ---------------------------------------------------------------------------
# FAR-2919: a client-supplied owner_team_id is an assignment and passes the
# shared owner-team gate on BOTH write paths
# ---------------------------------------------------------------------------
#
# Before this, ``POST``/``PUT /api/v1/environment-profiles`` persisted whatever
# ``owner_team_id`` the request body carried: the routes are JWT-only, so any
# logged-in user could hand a profile to a team they do not belong to. Every
# other owner-team resource was brought through the shared validators by issue
# #1793 and the FAR-2781/FAR-2880 sweeps; environment profiles were missed.
#
# The tests drive the real route (TestClient + the real FastAPI dependency
# stack) with only the session doubled, so the shared validators execute for
# real. The session answers by SQL text (never call order), and the queried
# team id is read out of the compiled statement, so a membership answer cannot
# be handed to the wrong team.

_OPERATOR_ACCOUNT_ID = _USER_ID
_OWNED_TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
_FOREIGN_TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000d4")
_MISSING_TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000e5")

_CREATE_DENIAL = "Cannot assign a resource to a team you are not a member of"
_REASSIGN_DENIAL = "Cannot reassign a resource to a team you are not a member of"
_REQUIRED_TEAM_DENIAL = "owner_team_id is required when visibility is 'team'"
_BINDING_MISMATCH = "environment_profile_binding_team_mismatch"


def _team_scope_result(*, first: Any = None, scalar_one_or_none: Any = None, all_rows: list[Any] | None = None) -> MagicMock:
    result = MagicMock()
    result.first.return_value = first
    result.scalar_one_or_none.return_value = scalar_one_or_none
    # ``all`` must be a real list: MagicMock's default ``__iter__`` yields
    # nothing, which would make the binding guard pass vacuously.
    result.all.return_value = list(all_rows or [])
    result.scalars.return_value.all.return_value = list(all_rows or [])
    return result


def _queried_team_id(stmt: object) -> uuid.UUID | None:
    """The team id a ``team_membership_exists`` statement filters on."""
    compile_ = getattr(stmt, "compile", None)
    if compile_ is None:
        return None
    for value in stmt.compile().params.values():  # type: ignore[union-attr]
        if isinstance(value, uuid.UUID) and value != _OPERATOR_ACCOUNT_ID:
            return value
    return None


def _team_scope_session(
    *,
    member_of: set[uuid.UUID],
    existing_teams: set[uuid.UUID],
    current_profile: Any = None,
    bound_pipelines: list[Any] | None = None,
) -> AsyncMock:
    """Session double that answers the owner-team gate and the CRUD layer.

    * ``authz_enforce`` / ``set_config`` — the permission kill-switch and the
      RLS preamble (the sqlite dialect only writes ``session.info``);
    * ``team_memberships`` — a membership row only for teams in ``member_of``;
    * ``FROM teams`` — an existence row only for teams in ``existing_teams``;
    * ``pipeline_snapshots`` / ``FROM pipelines`` — the binding guard's
      team-blind scan (and its soft-delete-inclusive variant);
    * ``environment_profiles`` — the current-row read (``scalar_one_or_none``)
      and the binding guard's own read (``scalar_one_or_none`` on the same
      table);
    * anything else raises, so an unexpected query is a test failure rather
      than a silently satisfied assertion.
    """
    session = AsyncMock()
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.refresh = AsyncMock(return_value=None)

    async def _execute(stmt: object, *_args: Any, **_kwargs: Any) -> MagicMock:
        sql = str(stmt)
        if "set_config" in sql:
            return _team_scope_result()
        if "authz_enforce" in sql:
            return _team_scope_result(scalar_one_or_none=None)
        if "team_memberships" in sql:
            queried = _queried_team_id(stmt)
            return _team_scope_result(first=queried if queried in member_of else None)
        if "FROM teams" in sql:
            queried = _queried_team_id(stmt)
            return _team_scope_result(first=(queried,) if queried in existing_teams else None)
        if "FROM pipelines" in sql:
            return _team_scope_result(all_rows=bound_pipelines)
        if "composite_templates" in sql:
            return _team_scope_result(all_rows=[])
        if "pipeline_snapshots" in sql:
            result = MagicMock()
            result.all.return_value = list(bound_pipelines or [])
            return result
        if "environment_profiles" in sql:
            return _team_scope_result(scalar_one_or_none=current_profile)
        raise AssertionError(f"Unexpected session.execute(): {sql}")

    session.execute = AsyncMock(side_effect=_execute)
    return session


@contextmanager
def _team_scope_client(session: AsyncMock, *, org_role: str) -> Generator[TestClient, None, None]:
    """TestClient with the real dependency stack and a fixed principal role."""

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="owner-team-test",
        organisation_id=_ORG_ID,
        account_id=_OPERATOR_ACCOUNT_ID,
        org_role=org_role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="owner-team-test",
        organisation_id=_ORG_ID,
        account_id=_OPERATOR_ACCOUNT_ID,
        org_role=org_role,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _bound_pipeline(owner_team_id: uuid.UUID | None) -> MagicMock:
    row = MagicMock()
    row.id = uuid.uuid4()
    row.owner_team_id = owner_team_id
    return row


class TestCreateOwnerTeamValidation:
    """POST /api/v1/environment-profiles must run the shared create validator."""

    URL = "/api/v1/environment-profiles"
    _PAYLOAD: ClassVar[dict[str, Any]] = {"name": "owned", "workspace_id": str(_WORKSPACE_ID), "provider_type": "e2b"}

    def test_non_admin_cannot_create_for_a_team_they_do_not_belong_to(self) -> None:
        session = _team_scope_session(member_of=set(), existing_teams={_FOREIGN_TEAM})
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.post(
                self.URL,
                json={**self._PAYLOAD, "visibility": "team", "owner_team_id": str(_FOREIGN_TEAM)},
            )
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == _CREATE_DENIAL
        # Typed refusal BEFORE the write: no row is created.
        mock_create.assert_not_called()

    def test_org_admin_may_assign_a_team(self) -> None:
        """The validator's admin arm: an org admin bypasses the membership check."""
        profile = _fake_profile(visibility="team", owner_team_id=_FOREIGN_TEAM)
        session = _team_scope_session(member_of=set(), existing_teams={_FOREIGN_TEAM})
        with (
            patch(f"{_ROUTES}.create_environment_profile", new=AsyncMock(return_value=profile)) as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="admin") as http,
        ):
            resp = http.post(
                self.URL,
                json={**self._PAYLOAD, "visibility": "team", "owner_team_id": str(_FOREIGN_TEAM)},
            )
        assert resp.status_code == 201, resp.text
        assert resp.json()["owner_team_id"] == str(_FOREIGN_TEAM)
        mock_create.assert_awaited_once()

    def test_member_may_assign_their_own_team(self) -> None:
        """Positive control: membership in the target team still passes."""
        profile = _fake_profile(visibility="team", owner_team_id=_OWNED_TEAM)
        session = _team_scope_session(member_of={_OWNED_TEAM}, existing_teams={_OWNED_TEAM})
        with (
            patch(f"{_ROUTES}.create_environment_profile", new=AsyncMock(return_value=profile)) as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.post(
                self.URL,
                json={**self._PAYLOAD, "visibility": "team", "owner_team_id": str(_OWNED_TEAM)},
            )
        assert resp.status_code == 201, resp.text
        assert resp.json()["owner_team_id"] == str(_OWNED_TEAM)
        mock_create.assert_awaited_once()

    def test_a_team_outside_the_organisation_is_404(self) -> None:
        """A team that does not exist in this org is refused even for admins."""
        session = _team_scope_session(member_of=set(), existing_teams=set())
        with (
            patch(f"{_ROUTES}.create_environment_profile") as mock_create,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="admin") as http,
        ):
            resp = http.post(
                self.URL,
                json={**self._PAYLOAD, "visibility": "team", "owner_team_id": str(_MISSING_TEAM)},
            )
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == f"Team {_MISSING_TEAM} not found in this organisation."
        mock_create.assert_not_called()


class TestUpdateOwnerTeamValidation:
    """PUT /api/v1/environment-profiles/{id} must run the shared transition validator."""

    URL = "/api/v1/environment-profiles"

    def test_non_admin_cannot_reassign_to_a_team_they_do_not_belong_to(self) -> None:
        """Refused with the validator's typed 403; the CRUD update never runs.

        The profile is already team-private under ``_OWNED_TEAM`` (the caller is
        a member), so the CURRENT-team gate passes and the refusal comes from
        the NEW owner team alone — exactly the reassignment hole.
        """
        session = _team_scope_session(
            member_of={_OWNED_TEAM},
            existing_teams={_OWNED_TEAM, _FOREIGN_TEAM},
            current_profile=_fake_profile(visibility="team", owner_team_id=_OWNED_TEAM),
        )
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.put(f"{self.URL}/{_PROFILE_ID}", json={"owner_team_id": str(_FOREIGN_TEAM)})
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == _REASSIGN_DENIAL
        mock_update.assert_not_called()

    def test_reassign_to_a_team_the_user_belongs_to_succeeds(self) -> None:
        """Positive control: a member may hand the profile to their own team."""
        profile = _fake_profile(visibility="team", owner_team_id=_OWNED_TEAM)
        session = _team_scope_session(
            member_of={_OWNED_TEAM},
            existing_teams={_OWNED_TEAM},
            current_profile=_fake_profile(visibility="org", owner_team_id=None),
            bound_pipelines=[],
        )
        with (
            patch(f"{_ROUTES}.update_environment_profile", new=AsyncMock(return_value=profile)) as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.put(
                f"{self.URL}/{_PROFILE_ID}",
                json={"visibility": "team", "owner_team_id": str(_OWNED_TEAM)},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["owner_team_id"] == str(_OWNED_TEAM)
        mock_update.assert_awaited_once()

    def test_team_visibility_without_an_owner_team_is_422(self) -> None:
        """The shared validator's input invariant fires before any write."""
        session = _team_scope_session(
            member_of=set(),
            existing_teams=set(),
            current_profile=_fake_profile(visibility="org", owner_team_id=None),
        )
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.put(f"{self.URL}/{_PROFILE_ID}", json={"visibility": "team"})
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == _REQUIRED_TEAM_DENIAL
        mock_update.assert_not_called()

    def test_binding_guard_still_422s_a_scope_change_that_strands_a_pipeline(self) -> None:
        """FAR-1558 F2 must not regress: the ownership gate passes, then the
        binding guard refuses the flip that would strand a team-B pipeline."""
        session = _team_scope_session(
            member_of={_OWNED_TEAM},
            existing_teams={_OWNED_TEAM},
            current_profile=_fake_profile(visibility="org", owner_team_id=None),
            bound_pipelines=[_bound_pipeline(_FOREIGN_TEAM)],
        )
        with (
            patch(f"{_ROUTES}.update_environment_profile") as mock_update,
            patch(f"{_ROUTES}.set_rls_org"),
            patch(f"{_ROUTES}.set_rls_user_context"),
            _team_scope_client(session, org_role="operator") as http,
        ):
            resp = http.put(
                f"{self.URL}/{_PROFILE_ID}",
                json={"visibility": "team", "owner_team_id": str(_OWNED_TEAM)},
            )
        assert resp.status_code == 422, resp.text
        assert _BINDING_MISMATCH in resp.json()["detail"]
        mock_update.assert_not_called()


def test_create_profile_requires_workspace_id(client: TestClient) -> None:
    payload = {"name": "no-workspace", "provider_type": "local_docker"}
    with patch(f"{_ROUTES}.create_environment_profile", new_callable=AsyncMock) as create:
        resp = client.post("/api/v1/environment-profiles", json=payload)
    assert resp.status_code == 422
    assert resp.json()["code"] == "workspace_required"
    create.assert_not_awaited()


def test_create_profile_forwards_workspace_and_validates_open(client: TestClient) -> None:
    fake = _fake_profile(name="scoped-profile")
    open_mock = AsyncMock()
    with (
        patch(f"{_ROUTES}.require_workspace_open", new=open_mock),
        patch(f"{_ROUTES}.create_environment_profile", new_callable=AsyncMock, return_value=fake) as create,
        patch(f"{_ROUTES}.set_rls_org"),
    ):
        resp = client.post(
            "/api/v1/environment-profiles",
            json={"name": "scoped-profile", "workspace_id": str(_WORKSPACE_ID), "provider_type": "local_docker"},
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["workspace_id"] == str(_WORKSPACE_ID)
    open_mock.assert_awaited_once()
    assert open_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
    assert create.await_args.kwargs["workspace_id"] == _WORKSPACE_ID


def test_list_profiles_workspace_filter_validates_open_and_forwards(client: TestClient) -> None:
    open_mock = AsyncMock()
    with (
        patch(f"{_ROUTES}.require_workspace_open", new=open_mock),
        patch(f"{_ROUTES}.list_environment_profiles", new_callable=AsyncMock, return_value=PageResult(items=[], total=0, page=1, page_size=20)) as list_mock,
        patch(f"{_ROUTES}.set_rls_org"),
    ):
        resp = client.get("/api/v1/environment-profiles", params={"workspace_id": str(_WORKSPACE_ID)})
    assert resp.status_code == 200, resp.text
    open_mock.assert_awaited_once()
    assert open_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
    assert list_mock.await_args.kwargs["workspace_id"] == _WORKSPACE_ID
