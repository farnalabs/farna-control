"""Route tests for POST /api/v1/libraries/{primitive_id}/onboarding-pipeline (FAR-2838).

Unit tier: no DB. The install service, the entity load, the readiness read and
the pipeline read are patched at the route-module boundary, so these tests pin
the endpoint's WIRE CONTRACT (response shape, 201-vs-200 status, failure
mapping) rather than the materialiser, which the service-level tests cover.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.library_service.install import CollectionInstallError, CollectionNotPublishedError, PinResolutionError
from farna.core.library_service.runnability import Readiness, ReadinessRequirement
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _principal(*, org_role: str = "admin") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=org_role,
    )


def _build_client(principal: AuthenticatedPrincipal) -> TestClient:
    session = configure_mock_session(AsyncMock())

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: principal
    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: plan
    return TestClient(app)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    yield _build_client(_principal())
    app.dependency_overrides.clear()


@pytest.fixture
def runner_client() -> Generator[TestClient, None, None]:
    yield _build_client(_principal(org_role="runner"))
    app.dependency_overrides.clear()


def _install_record(
    *,
    version: str = "1.0",
    checklist: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> MagicMock:
    record = MagicMock()
    record.install_id = uuid.uuid4()
    record.collection_id = uuid.uuid4()
    record.collection_version = version
    record.organisation_id = _ORG_ID
    record.status = "installed"
    record.resolved_manifest = {"pipeline_id": str(uuid.uuid4()), "warnings": warnings or []}
    record.connector_checklist = checklist
    record.created_at = _NOW
    # Explicit None: a bare MagicMock auto-creates deleted_at as a truthy mock.
    record.deleted_at = None
    return record


def _pipeline_row(name: str, *, graph_nodes: list[dict[str, Any]] | None = None) -> MagicMock:
    """A ``Pipeline`` double.

    ``name`` is set as an ATTRIBUTE, never via ``MagicMock(name=...)`` — that
    constructor keyword names the mock itself and leaves ``.name`` a child mock.
    """
    pipeline = MagicMock()
    pipeline.name = name
    pipeline.graph_nodes_json = graph_nodes if graph_nodes is not None else []
    return pipeline


def _pipeline_entity(pipeline_id: uuid.UUID) -> list[dict[str, Any]]:
    return [
        {"entity_type": "agent", "entity_id": str(uuid.uuid4())},
        {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
    ]


def _route_patches(
    *,
    install: MagicMock,
    already_installed: bool,
    installed_entities: list[dict[str, Any]],
    pipeline: MagicMock | None,
    readiness: Readiness | None = None,
) -> Any:
    """Patch every DB-facing seam the endpoint drives."""
    return (
        patch(
            "farna.api.routes.library.install_library_item",
            new_callable=AsyncMock,
            return_value=(install, already_installed),
        ),
        patch(
            "farna.api.routes.library._load_installed_entities",
            new_callable=AsyncMock,
            return_value=installed_entities,
        ),
        patch(
            "farna.api.routes.library.compute_readiness",
            new_callable=AsyncMock,
            return_value=readiness if readiness is not None else Readiness(runnable=True, unmet=[]),
        ),
        patch(
            "farna.api.routes.library.get_pipeline",
            new_callable=AsyncMock,
            return_value=pipeline,
        ),
        patch(
            "farna.api.routes.library._enforce_imported_connector_team_gate",
            new_callable=AsyncMock,
        ),
    )


class TestOnboardingPipelineEndpoint:
    def test_creates_a_pipeline_and_returns_the_materialised_facts(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record(warnings=["agent 'ref' used a git content ref"])
        installed_entities = _pipeline_entity(pipeline_id)

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=installed_entities,
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with install_patch as install_call, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "description": "Created by the wizard"},
            )

        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["pipeline_id"] == str(pipeline_id)
        assert data["pipeline_name"] == "Onboarding Pipeline"
        assert data["primitive_id"] == str(primitive_id)
        assert data["bundle_version"] == "1.0"
        assert data["already_installed"] is False
        assert data["readiness"] == {"runnable": True, "unmet": []}
        assert data["installed_entities"] == installed_entities
        assert data["warnings"] == ["agent 'ref' used a git content ref"]

        kwargs = install_call.await_args.kwargs
        assert kwargs["primitive_id"] == primitive_id
        assert kwargs["pipeline_name"] == "Onboarding Pipeline"
        assert kwargs["pipeline_description"] == "Created by the wizard"

    def test_already_installed_answers_200(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=True,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Existing Pipeline"),
        )
        with install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Whatever The Caller Sends"},
            )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["already_installed"] is True
        # The reported name is the INSTALLED pipeline's, not the request's.
        assert data["pipeline_name"] == "Existing Pipeline"
        assert data["pipeline_id"] == str(pipeline_id)

    def test_readiness_unmet_requirements_are_reported(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record(
            checklist=[{"connector_type_id": "github", "status": "pending"}],
        )
        readiness = Readiness(
            runnable=False,
            unmet=[ReadinessRequirement(code="connector.unbound", detail="Connector 'github' is not configured and bound in this organisation")],
        )

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Onboarding Pipeline"),
            readiness=readiness,
        )
        with install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["readiness"]["runnable"] is False
        assert data["readiness"]["unmet"] == [
            {
                "code": "connector.unbound",
                "detail": "Connector 'github' is not configured and bound in this organisation",
            }
        ]

    def test_install_without_a_pipeline_entity_answers_500(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        install = _install_record()

        with (
            patch(
                "farna.api.routes.library.install_library_item",
                new_callable=AsyncMock,
                return_value=(install, False),
            ),
            patch(
                "farna.api.routes.library._load_installed_entities",
                new_callable=AsyncMock,
                return_value=[{"entity_type": "agent", "entity_id": str(uuid.uuid4())}],
            ),
            patch(
                "farna.api.routes.library.compute_readiness",
                new_callable=AsyncMock,
                return_value=Readiness(runnable=True, unmet=[]),
            ),
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 500
        assert "no pipeline entity" in resp.json()["detail"]

    def test_runner_is_denied(self, runner_client: TestClient) -> None:
        resp = runner_client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
            json={"name": "Onboarding Pipeline"},
        )
        assert resp.status_code in (401, 403)


class TestOnboardingPipelineFailureMapping:
    @pytest.mark.parametrize(
        ("error", "expected_status"),
        [
            (CollectionInstallError("version mismatch — use the collection upgrade flow"), 422),
            (PinResolutionError("pin does not resolve"), 422),
            (ValueError("unsupported bundle format version"), 422),
            (CollectionNotPublishedError("collection must be published"), 400),
            (IntegrityError("stmt", {}, RuntimeError("duplicate")), 409),
            (ProgrammingError("stmt", {}, RuntimeError("missing table")), 501),
            (SQLAlchemyError("db down"), 503),
        ],
        ids=["install-error", "pin-error", "invalid-bundle", "not-published", "integrity", "programming", "sqlalchemy"],
    )
    def test_errors_map_to_their_http_status(
        self,
        client: TestClient,
        error: Exception,
        expected_status: int,
    ) -> None:
        with patch(
            "farna.api.routes.library.install_library_item",
            new_callable=AsyncMock,
            side_effect=error,
        ):
            resp = client.post(
                f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == expected_status, resp.text
