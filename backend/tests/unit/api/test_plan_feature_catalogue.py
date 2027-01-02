"""Backend-owned feature catalogue metadata (FAR-3488).

The Admin Features page reads its display names, grouping and explanatory
non-configurable reason from the backend rather than title-casing feature
identifiers in the client. These tests pin the authoritative catalogue, the
``GET /api/v1/plan`` payload that the page consumes, and the fail-closed
classification for an unknown or unclassified flag.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core import feature_flags
from farna.core.feature_flags import (
    _KNOWN_FLAGS,
    CORE_FEATURE_FLAGS,
    FEATURE_CATEGORIES,
    FEATURE_CATEGORY_CORE,
    FEATURE_CATEGORY_NOT_CONFIGURABLE,
    FEATURE_CATEGORY_OPTIONAL,
    FEATURE_DISPLAY_NAMES,
    FEATURE_NOT_CONFIGURABLE_CONTROLLED_ELSEWHERE,
    FEATURE_NOT_CONFIGURABLE_HARD_DISABLED,
    FEATURE_NOT_CONFIGURABLE_NON_OVERRIDABLE,
    FEATURE_NOT_CONFIGURABLE_REASONS,
    FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY,
    FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT,
    FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED,
    OPTIONAL_FEATURE_FLAGS,
    ORG_ADMIN_SETTABLE_FLAGS,
    FeatureFlag,
    feature_category,
    feature_display_name,
    feature_non_configurable_reason,
)
from farna.core.license import clear_license
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")

_VIEWER = AuthenticatedPrincipal(
    username="viewer",
    organisation_id=_ORG_ID,
    account_id=_USER_ID,
    org_role="viewer",
    is_system_admin=False,
)


@pytest.fixture(autouse=True)
def _clear_license_state() -> Generator[None, None, None]:
    """The in-memory licence is a module global; isolate the plan payload tests."""
    clear_license()
    yield
    clear_license()


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        dev_mode=True,
    )


def _make_org() -> MagicMock:
    org = MagicMock()
    org.id = _ORG_ID
    org.name = "Test Org"
    org.settings_json = {}
    org.daily_spend_limit = None
    return org


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _plan_context(flags: list[FeatureFlag]) -> MagicMock:
    ctx = MagicMock()
    ctx.list_all_features = MagicMock(return_value=flags)
    ctx.tier = MagicMock(return_value="community")
    ctx.entitlements = MagicMock(return_value=frozenset())
    return ctx


@contextmanager
def _plan_client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: _VIEWER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@contextmanager
def _patch_plan_deps(org: MagicMock, plan_ctx: MagicMock) -> Generator[None, None, None]:
    with patch.multiple(
        "farna.api.routes.viewmodel",
        get_organisation=AsyncMock(return_value=org),
        resolve_plan_context=AsyncMock(return_value=plan_ctx),
        set_rls_org=AsyncMock(),
        set_rls_user_context=AsyncMock(),
    ):
        yield


class TestCatalogueMetadata:
    def test_every_known_flag_has_explicit_display_name_and_valid_category(self) -> None:
        names = [flag.name for flag in _KNOWN_FLAGS]
        assert set(FEATURE_DISPLAY_NAMES) == set(names)
        for name in names:
            assert feature_display_name(name)
            category = feature_category(name)
            assert category in FEATURE_CATEGORIES
            reason = feature_non_configurable_reason(name)
            if category == FEATURE_CATEGORY_NOT_CONFIGURABLE:
                assert reason in FEATURE_NOT_CONFIGURABLE_REASONS
            else:
                assert reason is None

    def test_initial_optional_and_core_classification_is_exact(self) -> None:
        assert frozenset({"api_key_grants", "autonomy_gating", "library_collection", "system_maps", "typed_judge"}) == OPTIONAL_FEATURE_FLAGS
        assert frozenset({"dashboard_charts", "analytics_page", "user_scoped_mcp_keys", "webhook_notification_log", "farna_agents"}) == CORE_FEATURE_FLAGS
        assert (OPTIONAL_FEATURE_FLAGS | CORE_FEATURE_FLAGS) == ORG_ADMIN_SETTABLE_FLAGS

    def test_every_org_configurable_flag_has_a_configurable_category(self) -> None:
        for name in ORG_ADMIN_SETTABLE_FLAGS:
            assert feature_category(name) in {FEATURE_CATEGORY_OPTIONAL, FEATURE_CATEGORY_CORE}
            assert feature_non_configurable_reason(name) is None

    def test_display_names_preserve_true_acronym_casing(self) -> None:
        assert feature_display_name("mcp_server") == "MCP server"
        assert feature_display_name("user_scoped_mcp_keys") == "User-scoped MCP keys"
        assert feature_display_name("mcp_human_linked_hitl_authority") == "MCP human-linked HITL authority"
        assert feature_display_name("sso") == "Single sign-on (SSO)"
        assert feature_display_name("scim") == "SCIM provisioning"
        sso = next(flag for flag in _KNOWN_FLAGS if flag.name == "sso")
        assert "OIDC" in sso.description
        assert "SAML" in sso.description
        scim = next(flag for flag in _KNOWN_FLAGS if flag.name == "scim")
        assert "SCIM" in scim.description

    def test_unknown_flag_fails_closed_to_not_configurable(self) -> None:
        assert feature_category("brand_new_flag") == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert feature_non_configurable_reason("brand_new_flag") == FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED
        assert feature_display_name("brand_new_flag") == "brand_new_flag"
        unclassified = FeatureFlag(name="brand_new_flag", description="Unclassified")
        assert unclassified.category == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert unclassified.non_configurable_reason == FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED

    def test_not_configurable_reasons_name_each_known_control(self) -> None:
        assert feature_non_configurable_reason("sso") == FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT
        assert feature_non_configurable_reason("admin_spend_limits") == FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT
        assert feature_non_configurable_reason("assistant") == FEATURE_NOT_CONFIGURABLE_HARD_DISABLED
        assert feature_non_configurable_reason("mcp_human_linked_hitl_authority") == FEATURE_NOT_CONFIGURABLE_CONTROLLED_ELSEWHERE
        assert feature_non_configurable_reason("eval_system") == FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY
        assert feature_non_configurable_reason("sso_unrestricted_provisioning") == FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY

    def test_non_overridable_reason_applies_to_a_non_overridable_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            feature_flags,
            "NON_ORG_OVERRIDABLE_FLAGS",
            frozenset({"assistant", "eval_system"}),
        )
        assert feature_non_configurable_reason("eval_system") == FEATURE_NOT_CONFIGURABLE_NON_OVERRIDABLE

    def test_feature_flag_properties_expose_the_catalogue_metadata(self) -> None:
        optional = FeatureFlag(name="system_maps", description="System Maps authoring")
        assert optional.display_name == "System Maps"
        assert optional.category == FEATURE_CATEGORY_OPTIONAL
        assert optional.non_configurable_reason is None
        blocking = FeatureFlag(name="eval_system", description="Eval runner")
        assert blocking.display_name == "Eval system"
        assert blocking.category == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert blocking.non_configurable_reason == FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY


class TestPlanPayloadFeatureMetadata:
    def test_plan_payload_carries_backend_owned_display_and_grouping_metadata(self) -> None:
        flags = [
            FeatureFlag(name="mcp_server", description="Expose pipelines as MCP tools", currently_active=True),
            FeatureFlag(
                name="sso",
                description="Single sign-on via OIDC / SAML 2.0 providers",
                currently_active=False,
            ),
            FeatureFlag(
                name="scim",
                description="SCIM 2.0 user and group provisioning",
                currently_active=False,
            ),
            FeatureFlag(name="system_maps", description="Beta preview: System Maps authoring", currently_active=False),
            FeatureFlag(name="dashboard_charts", description="Dashboard trend charts", currently_active=True),
            FeatureFlag(name="assistant", description="Assistant in-app AI assistant", currently_active=False),
            FeatureFlag(name="brand_new_flag", description="Unclassified flag", currently_active=True),
        ]
        with _plan_client() as client, _patch_plan_deps(_make_org(), _plan_context(flags)):
            resp = client.get("/api/v1/plan")

        assert resp.status_code == 200
        by_name = {flag["name"]: flag for flag in resp.json()["flags"]}

        mcp = by_name["mcp_server"]
        assert mcp["display_name"] == "MCP server"
        assert mcp["category"] == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert mcp["non_configurable_reason"] == FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY

        sso = by_name["sso"]
        assert sso["display_name"] == "Single sign-on (SSO)"
        assert sso["category"] == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert sso["non_configurable_reason"] == FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT
        assert "OIDC" in sso["description"]
        assert "SAML" in sso["description"]

        scim = by_name["scim"]
        assert scim["display_name"] == "SCIM provisioning"
        assert scim["non_configurable_reason"] == FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT

        system_maps = by_name["system_maps"]
        assert system_maps["display_name"] == "System Maps"
        assert system_maps["category"] == FEATURE_CATEGORY_OPTIONAL
        assert system_maps["non_configurable_reason"] is None

        charts = by_name["dashboard_charts"]
        assert charts["display_name"] == "Dashboard charts"
        assert charts["category"] == FEATURE_CATEGORY_CORE
        assert charts["non_configurable_reason"] is None

        assistant = by_name["assistant"]
        assert assistant["category"] == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert assistant["non_configurable_reason"] == FEATURE_NOT_CONFIGURABLE_HARD_DISABLED

        unclassified = by_name["brand_new_flag"]
        assert unclassified["display_name"] == "brand_new_flag"
        assert unclassified["category"] == FEATURE_CATEGORY_NOT_CONFIGURABLE
        assert unclassified["non_configurable_reason"] == FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED
