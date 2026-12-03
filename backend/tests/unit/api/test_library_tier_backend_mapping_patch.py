"""Route tests for PATCH /api/v1/libraries/collections/{id}/installs/{install_id}/tier-backend-mapping (FAR-2973).

Unit tier: no DB. The install service, the entity load and the facts read are
patched at the route-module boundary, so these tests pin the endpoint's WIRE
CONTRACT (status codes, failure mapping, the response reflecting the completed
mapping) rather than the writer, which the service-level tests cover.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.library.risk_tiered_review import TierBackendMappingError
from farna.core.library_service.install import (
    InstallTierBackendMappingNotFoundError,
    TierBackendMappingNotApplicableError,
)
from farna.core.library_service.runnability import Readiness, ReadinessRequirement
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)

_MAPPING = {"light": "b-light", "standard": "b-standard", "deep": "b-deep"}


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _principal(*, org_role: str = "admin", team_id: uuid.UUID | None = None) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=org_role,
        team_id=team_id,
    )


def _build_client(principal: AuthenticatedPrincipal) -> TestClient:
    session = configure_mock_session(AsyncMock())
    # FAR-2883: the install-scoped routes load the install through the shared
    # resolver before touching it. Serve a live, org-visible row by default;
    # boundary tests stub ``session.get`` explicitly.
    live_install = MagicMock(name="live-install")
    live_install.deleted_at = None
    live_install.organisation_id = _ORG_ID
    live_install.owner_team_id = None
    session.get = AsyncMock(return_value=live_install)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: principal
    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: plan
    test_client = TestClient(app)
    test_client.mock_session = session  # type: ignore[attr-defined]
    return test_client


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    yield _build_client(_principal())
    app.dependency_overrides.clear()


@pytest.fixture
def runner_client() -> Generator[TestClient, None, None]:
    yield _build_client(_principal(org_role="runner"))
    app.dependency_overrides.clear()


def _install_record(*, mapping: dict[str, str] | None = None) -> MagicMock:
    record = MagicMock()
    record.install_id = uuid.uuid4()
    record.collection_id = uuid.uuid4()
    record.collection_version = "1.0"
    record.organisation_id = _ORG_ID
    record.status = "installed"
    record.owner_team_id = None
    record.registry_sourced = False
    record.agents_granted = False
    record.resolved_manifest = {"tier_backend_mapping": mapping if mapping is not None else _MAPPING}
    record.connector_checklist = None
    record.created_at = _NOW
    # Explicit None: a bare MagicMock auto-creates deleted_at as a truthy mock.
    record.deleted_at = None
    return record


def _facts(runnable: bool, unmet: list[ReadinessRequirement] | None = None) -> Any:
    from farna.api.routes.library import _InstallFacts

    return _InstallFacts(
        runnable=runnable,
        readiness=Readiness(runnable=runnable, unmet=unmet or []),
        update_available=False,
        available_version=None,
    )


def _patches(*, install: MagicMock, facts: Any, entities: list[dict[str, Any]] | None = None) -> Any:
    return (
        patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            return_value=install,
        ),
        patch(
            "farna.api.routes.library._load_installed_entities",
            new_callable=AsyncMock,
            return_value=entities or [],
        ),
        patch(
            "farna.api.routes.library._load_install_facts",
            new_callable=AsyncMock,
            return_value=facts,
        ),
    )


def _url(install: MagicMock) -> str:
    return f"/api/v1/libraries/collections/{install.collection_id}/installs/{install.install_id}/tier-backend-mapping"


class TestSetTierBackendMappingEndpoint:
    def test_completes_the_mapping_and_reports_the_new_readiness(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))

        with write_patch as write_call, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["install_id"] == str(install.install_id)
        assert data["runnable"] is True
        assert data["readiness"] == {"runnable": True, "unmet": []}

        kwargs = write_call.await_args.kwargs
        assert kwargs["install_id"] == install.install_id
        assert kwargs["collection_id"] == install.collection_id
        assert kwargs["org_id"] == _ORG_ID
        assert kwargs["tier_backend_mapping"] == _MAPPING

    def test_a_still_unbound_tier_is_named_in_the_response(self, client: TestClient) -> None:
        install = _install_record(mapping={"light": "b-light"})
        unmet = [
            ReadinessRequirement(
                code="tier_backend.unmapped",
                detail="Review tier 'standard' has no model backend bound on this install; bind one before running",
            )
        ]
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(False, unmet))

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": {"light": "b-light"}})

        assert resp.status_code == 200, resp.text
        assert resp.json()["runnable"] is False
        assert "'standard'" in resp.json()["readiness"]["unmet"][0]["detail"]

    def test_a_missing_install_is_404(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))
        write_patch = patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            side_effect=InstallTierBackendMappingNotFoundError("Install not found"),
        )

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 404, resp.text
        assert "not found" in resp.json()["detail"].lower()

    def test_an_entry_without_the_step_is_400(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))
        write_patch = patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            side_effect=TierBackendMappingNotApplicableError("does not declare a review-tier backend mapping"),
        )

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 400, resp.text
        assert "does not declare" in resp.json()["detail"]

    def test_an_unknown_tier_is_422_not_400(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))
        write_patch = patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            side_effect=TierBackendMappingError("unknown review tier(s) in mapping: ['paranoid']"),
        )

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": {**_MAPPING, "paranoid": "x"}})

        assert resp.status_code == 422, resp.text
        assert "unknown review tier" in resp.json()["detail"]

    def test_a_missing_body_is_422(self, client: TestClient) -> None:
        install = _install_record()

        resp = client.patch(_url(install), json={})

        assert resp.status_code == 422, resp.text

    def test_a_database_failure_is_503(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))
        write_patch = patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            side_effect=SQLAlchemyError("connection reset"),
        )

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 503, resp.text

    def test_a_schema_drift_failure_is_501(self, client: TestClient) -> None:
        install = _install_record()
        write_patch, entities_patch, facts_patch = _patches(install=install, facts=_facts(True))
        write_patch = patch(
            "farna.api.routes.library.set_install_tier_backend_mapping",
            new_callable=AsyncMock,
            side_effect=ProgrammingError("column missing", None, None),
        )

        with write_patch, entities_patch, facts_patch:
            resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 501, resp.text

    def test_a_runner_role_cannot_manage_the_install(self, runner_client: TestClient) -> None:
        install = _install_record()

        resp = runner_client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})

        assert resp.status_code == 403, resp.text

    def test_an_out_of_team_install_is_404_and_never_rewritten(self) -> None:
        """FAR-2883 finding 5: the tier-mapping route is install-scoped, so a
        team-bound credential outside the owner team gets the same 404 as an
        absent install and the writer never runs."""
        client = _build_client(_principal(team_id=_TEAM_B))
        # Browser JWTs are team-less; the team boundary is a team-scoped
        # credential attribute, modelled by overriding the tenant dependency
        # ``require_permission`` actually reads.
        tenant = TenantPrincipal(
            username="testuser",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role="admin",
            team_id=_TEAM_B,
        )
        app.dependency_overrides[get_current_tenant_user] = lambda: tenant
        try:
            install = _install_record()
            install.owner_team_id = _TEAM_A
            client.mock_session.get = AsyncMock(return_value=install)  # type: ignore[attr-defined]
            write = AsyncMock(return_value=install)
            with patch(
                "farna.api.routes.library.set_install_tier_backend_mapping",
                new=write,
            ):
                resp = client.patch(_url(install), json={"tier_backend_mapping": _MAPPING})
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 404, resp.text
        assert "not found" in resp.json()["detail"].lower()
        assert write.await_count == 0
