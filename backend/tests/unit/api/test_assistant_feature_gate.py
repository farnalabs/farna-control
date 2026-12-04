"""Feature-gate the assistant API for Alpha (FAR-2993).

The assistant is out of scope for Alpha and must be totally disabled. Hiding
its routes in the manifest makes the UI unreachable but leaves the API open, so
``main.py`` mounts both assistant routers behind ``require_feature("assistant")``.
That gate is PLAN-ONLY: it reads the tier/licence-derived plan state and
deliberately ignores ``organisations.settings_json.feature_overrides``, so there
is no per-organisation enable path. These tests drive the REAL app, middleware
and auth/permission dependency chain (only the DB session, engine and plan
context are doubled) and prove:

* a default plan is rejected with 402 FEATURE_REQUIRED on both the user and the
  admin surface, with a principal that WOULD pass the route's permission gate;
* a plan that enables the feature lifts the gate; a viewer is then denied by the
  ``assistant.use`` permission gate, not by the feature gate;
* an org ``feature_overrides`` row does NOT enable the feature - the plan-only
  gate ignores it by design.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.jwt import CLIENT_KIND_BROWSER, create_access_token
from farna.core.demo import DEMO_ORG_ROLE
from farna.core.feature_flags import CommunityTier, LicenseKeyTier
from farna.core.license import LicenseData
from farna.settings import Settings, get_settings
from tests.helpers.plan_context import AllFeaturesPlanContext
from tests.unit.api.mock_session import configure_mock_session

_SECRET = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)

_SESSIONS = "/api/v1/assistant/sessions"
_ADMIN_CONFIG = "/api/v1/admin/assistant/config"
_ME_SKILLS = "/api/v1/me/assistant/skills"
_ME_CONTEXT_SOURCES = "/api/v1/me/assistant/context-sources"
_CREATE_SESSION_BODY = {"context_window_tokens": 200000, "provider": "openai", "model": "gpt-4o"}
_CREATE_SKILL_BODY = {"name": "skill", "body": "body"}
_DENIED_DETAIL = "Permission 'assistant.use' requires 'runner' role"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_SECRET,
        fernet_key=_SECRET,
        admin_password="testpass",
    )


def _stamp_new_row(row: Any) -> None:
    row.id = row.id or uuid.uuid4()
    row.created_at = row.created_at or _NOW
    if hasattr(type(row), "updated_at"):
        row.updated_at = row.updated_at or _NOW


def _mock_session() -> AsyncMock:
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

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    # The REAL community plan context: ``assistant`` ships default-OFF, so
    # ``feature_enabled("assistant")`` is False and the router gate must reject.
    app.dependency_overrides[get_plan_context] = lambda: CommunityTier()
    with (
        patch("farna.api.routes.assistant.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.assistant.set_rls_user_context", new_callable=AsyncMock),
        patch("farna.api.routes.me.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.admin_assistant.set_rls_org", new_callable=AsyncMock),
    ):
        yield session
    app.dependency_overrides.clear()


def _use_plan(plan: Any) -> None:
    """Point the plan-context dependency at ``plan`` for the next request."""
    app.dependency_overrides[get_plan_context] = lambda: plan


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


def _org_with_override(enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(settings_json={"feature_overrides": {"assistant": enabled}})


def test_community_plan_defaults_the_assistant_off() -> None:
    """The owner decision: the assistant must be OFF with no override.

    This pins the registry default the router gate depends on. ``assistant``
    has no covering entitlement, so ``_refresh`` would resolve it ACTIVE unless
    it is in ``DEFAULT_OFF_FLAGS`` - which is exactly the hole FAR-2993 closes.
    """
    assert CommunityTier().feature_enabled("assistant") is False


def test_default_org_gets_402_on_the_assistant_session_route(db: AsyncMock) -> None:
    # ``runner`` WOULD pass ``require_permission("assistant.use")``; the 402
    # therefore can only come from the feature gate, not a permission denial.
    response = _request("runner", "POST", _SESSIONS, _CREATE_SESSION_BODY)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402
    db.add.assert_not_called()


def test_default_org_gets_402_on_the_admin_assistant_config_route(db: AsyncMock) -> None:
    # ``admin`` WOULD pass ``require_permission("admin.assistant.manage")``.
    response = _request("admin", "GET", _ADMIN_CONFIG)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def test_enabled_plan_lifts_the_gate_on_the_assistant_session_route(db: AsyncMock) -> None:
    db.flush = AsyncMock(side_effect=lambda: [_stamp_new_row(call.args[0]) for call in db.add.call_args_list])
    _use_plan(AllFeaturesPlanContext())

    response = _request("runner", "POST", _SESSIONS, _CREATE_SESSION_BODY)

    assert response.status_code == 201, response.text


def test_enabled_plan_lifts_the_gate_on_the_admin_assistant_config_route(db: AsyncMock) -> None:
    _use_plan(AllFeaturesPlanContext())

    response = _request("admin", "GET", _ADMIN_CONFIG)

    assert response.status_code == 200, response.text


def test_default_org_gets_402_on_the_me_assistant_skills_get(db: AsyncMock) -> None:
    """The READ routes carry the gate too, not only the mutating ones.

    ``permission_gated_router`` gates only mutating methods, so before FAR-2993
    the ``/me/assistant/*`` GETs stayed reachable for any authenticated viewer
    even with the assistant disabled. The plan-only feature gate now guards
    every route in the surface.
    """
    response = _request("viewer", "GET", "/api/v1/me/assistant/skills")

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def test_default_org_gets_402_on_the_me_assistant_context_sources_get(db: AsyncMock) -> None:
    response = _request("viewer", "GET", "/api/v1/me/assistant/context-sources")

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def _license_with_assistant() -> LicenseData:
    return LicenseData(
        tier="team",
        features=["assistant"],
        expires_at="",
        org_id=str(_ORG_ID),
        raw_payload={},
        raw_key="k",
    )


def test_assistant_stays_inactive_in_the_plan_payload_under_a_licence_and_org_override(db: AsyncMock) -> None:
    """A licence naming ``assistant`` and an org override must both be ignored.

    FAR-2993: the assistant is an Alpha-scope hard disable, not a commercial
    flag, so the plan payload must agree with the plan-only gate even when the
    licence lists it or the org stored ``{"assistant": true}``.
    """
    org = SimpleNamespace(
        id=_ORG_ID,
        name="Test Org",
        settings_json={"feature_overrides": {"assistant": True}},
        daily_spend_limit=None,
    )
    plan_ctx = LicenseKeyTier(_license_with_assistant())
    with (
        patch("farna.api.routes.viewmodel.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.viewmodel.set_rls_user_context", new_callable=AsyncMock),
        patch("farna.api.routes.viewmodel.get_organisation", AsyncMock(return_value=org)),
        patch("farna.api.routes.viewmodel.resolve_plan_context", AsyncMock(return_value=plan_ctx)),
    ):
        response = _request("runner", "GET", "/api/v1/plan")

    assert response.status_code == 200, response.text
    by_name = {flag["name"]: flag for flag in response.json()["flags"]}
    assert by_name["assistant"]["currently_active"] is False


def test_org_override_does_not_enable_the_assistant(db: AsyncMock) -> None:
    """The gate is plan-only, so an org ``feature_overrides`` row is ignored.

    FAR-2993 requires the assistant to be TOTALLY disabled for Alpha with no
    per-organisation enable path. Unlike ``require_org_feature``, the
    plan-only gate never reads ``settings_json.feature_overrides``: an org that
    stored ``{"assistant": true}`` still gets 402.
    """
    with patch("farna.db.crud.organisation.get_organisation", AsyncMock(return_value=_org_with_override(True))):
        response = _request("runner", "POST", _SESSIONS, _CREATE_SESSION_BODY)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402
    db.add.assert_not_called()


def test_viewer_is_denied_by_the_feature_gate_when_the_assistant_is_off(db: AsyncMock) -> None:
    response = _request(DEMO_ORG_ROLE, "POST", _SESSIONS, _CREATE_SESSION_BODY)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def test_viewer_is_denied_by_the_permission_gate_when_the_assistant_is_enabled(db: AsyncMock) -> None:
    # With the feature enabled the router gate passes, so the ROLE gate decides:
    # a viewer (including the read-only demo user) is refused with 403.
    _use_plan(AllFeaturesPlanContext())

    response = _request(DEMO_ORG_ROLE, "POST", _SESSIONS, _CREATE_SESSION_BODY)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _DENIED_DETAIL
    db.add.assert_not_called()


def test_default_org_gets_402_on_the_me_assistant_skills_read(db: AsyncMock) -> None:
    """The broad ``me_router`` must not leave the /me/assistant reads open.

    ``runner`` WOULD pass ``require_permission("assistant.use")``, so a 402 can
    only come from the feature gate carried on the route itself.
    """
    response = _request("runner", "GET", _ME_SKILLS)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def test_default_org_gets_402_on_the_me_assistant_context_sources_read(db: AsyncMock) -> None:
    response = _request("runner", "GET", _ME_CONTEXT_SOURCES)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402


def test_default_org_gets_402_on_the_me_assistant_skill_write(db: AsyncMock) -> None:
    response = _request("runner", "POST", _ME_SKILLS, _CREATE_SKILL_BODY)

    body = response.json()
    assert response.status_code == 402, response.text
    assert body["type"].endswith(":feature_required")
    assert body["instance"] == "assistant"
    assert body["status"] == 402
    db.add.assert_not_called()


def test_viewer_gets_402_on_the_me_assistant_reads_when_the_assistant_is_off(db: AsyncMock) -> None:
    # Reads stay open to viewers only when the feature is ON (``assistant.use``
    # gates writes); with the flag OFF the feature gate must reject first.
    for path in (_ME_SKILLS, _ME_CONTEXT_SOURCES):
        response = _request(DEMO_ORG_ROLE, "GET", path)

        body = response.json()
        assert response.status_code == 402, response.text
        assert body["type"].endswith(":feature_required")
        assert body["instance"] == "assistant"
