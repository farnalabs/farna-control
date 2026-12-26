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
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.feature_flags import FeatureFlagRegistry
from farna.core.library.risk_tiered_review import TierBackendMappingError
from farna.core.library_service.install import (
    CollectionInstallError,
    CollectionNotPublishedError,
    LibraryItemInstallResult,
    PinResolutionError,
)
from farna.core.library_service.runnability import Readiness, ReadinessRequirement
from farna.core.pipeline_engine.git_content import GitContentRefError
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


@pytest.fixture(autouse=True)
def _stub_agent_version_append(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.library.append_published_version", AsyncMock())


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


def _pydantic_validation_error() -> ValidationError:
    """Build a real pydantic ``ValidationError`` for the passthrough arm."""

    class _Payload(BaseModel):
        count: int

    try:
        _Payload(count="not-an-int")
    except ValidationError as exc:  # pragma: no branch - construction always raises
        return exc
    raise AssertionError("expected a pydantic ValidationError")


def _set_collection_flag(enabled: bool) -> None:
    """Set the process-wide ``library_collection`` override (class-level)."""
    FeatureFlagRegistry(current_tier="community").set_override("library_collection", enabled)


def _route_patches(
    *,
    install: MagicMock,
    already_installed: bool,
    installed_entities: list[dict[str, Any]],
    pipeline: MagicMock | None,
    readiness: Readiness | None = None,
    primitive_type: str = "workflow",
) -> Any:
    """Patch every DB-facing seam the endpoint drives."""
    return (
        patch(
            "farna.api.routes.library.install_library_item",
            new_callable=AsyncMock,
            return_value=LibraryItemInstallResult(install=install, already_installed=already_installed, primitive_type=primitive_type),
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
                return_value=LibraryItemInstallResult(install=install, already_installed=False, primitive_type="workflow"),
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

    def test_installed_pipeline_deleted_answers_422(self, client: TestClient) -> None:
        """MINOR 6: a soft-deleted pipeline behind an install is refused, not replayed."""
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=True,
            installed_entities=_pipeline_entity(pipeline_id),
            # get_pipeline returns None when the row is missing/soft-deleted.
            pipeline=None,
        )
        with install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 422, resp.text
        assert "has been deleted" in resp.json()["detail"]

    def test_runner_is_denied(self, runner_client: TestClient) -> None:
        resp = runner_client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
            json={"name": "Onboarding Pipeline"},
        )
        assert resp.status_code in (401, 403)


class TestOnboardingPipelineFeatureGate:
    """FAR-2839: a ``library_collection`` install is consumption, so it is ungated.

    The onboarding wizard lists shipped collections as installable, so a default
    organisation (``library_collection`` flag OFF) must still be able to
    materialise one into a real pipeline.
    """

    def test_collection_install_is_not_gated_when_the_flag_is_off(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        _set_collection_flag(False)
        try:
            install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
                install=install,
                already_installed=False,
                installed_entities=_pipeline_entity(pipeline_id),
                pipeline=_pipeline_row("Onboarding Pipeline"),
                primitive_type="library_collection",
            )
            with install_patch as install_call, entities_patch, readiness_patch, pipeline_patch, gate_patch:
                resp = client.post(
                    f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                    json={"name": "Onboarding Pipeline"},
                )
        finally:
            _set_collection_flag(True)

        # Ungated at the shipped default state: the collection install proceeds.
        assert resp.status_code == 201, resp.text
        install_call.assert_awaited_once()

    @pytest.mark.parametrize("primitive_type", ["pipeline_template", "workflow"], ids=["template", "workflow"])
    def test_non_collection_install_is_not_gated(self, client: TestClient, primitive_type: str) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        _set_collection_flag(False)
        try:
            install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
                install=install,
                already_installed=False,
                installed_entities=_pipeline_entity(pipeline_id),
                pipeline=_pipeline_row("Onboarding Pipeline"),
                primitive_type=primitive_type,
            )
            with install_patch as install_call, entities_patch, readiness_patch, pipeline_patch, gate_patch:
                resp = client.post(
                    f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                    json={"name": "Onboarding Pipeline"},
                )
        finally:
            _set_collection_flag(True)

        assert resp.status_code == 201, resp.text
        install_call.assert_awaited_once()


class TestOnboardingPipelineAudit:
    """MINOR 3: an already-installed replay writes nothing and must not log a create."""

    def test_create_records_a_success_audit_event(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch("farna.core.audit_coverage._emit", new_callable=AsyncMock) as emit,
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 201, resp.text
        emit.assert_awaited_once()
        assert emit.await_args.kwargs["payload"]["outcome"] == "success"

    def test_replay_suppresses_the_success_audit_event(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=True,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Existing Pipeline"),
        )
        with (
            patch("farna.core.audit_coverage._emit", new_callable=AsyncMock) as emit,
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 200, resp.text
        # ``request.state.audit_no_change`` was set, so the audited dependency
        # skipped the success event entirely (a failure would still be recorded).
        emit.assert_not_awaited()

    def test_replay_with_backend_binding_records_the_write_audit_event(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        backend_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": str(agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        bound_agent = MagicMock()
        bound_agent.organisation_id = _ORG_ID
        bound_agent.model_backend_id = None
        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=True,
            installed_entities=installed_entities,
            pipeline=_pipeline_row("Existing Pipeline"),
        )
        with (
            patch("farna.core.audit_coverage._emit", new_callable=AsyncMock) as emit,
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=_backend_row(backend_id=backend_id),
            ),
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                return_value=bound_agent,
            ),
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Existing Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 200, resp.text
        assert bound_agent.model_backend_id == backend_id
        emit.assert_awaited_once()
        assert emit.await_args.kwargs["payload"]["outcome"] == "success"


class TestOnboardingPipelineFailureMapping:
    @pytest.mark.parametrize(
        ("error", "expected_status"),
        [
            (CollectionInstallError("version mismatch — use the collection upgrade flow"), 422),
            (PinResolutionError("pin does not resolve"), 422),
            (ValueError("unsupported bundle format version"), 422),
            (_pydantic_validation_error(), 422),
            (GitContentRefError("unpinned git-content prompt"), 422),
            (CollectionNotPublishedError("collection must be published"), 400),
            (IntegrityError("stmt", {}, RuntimeError("duplicate")), 409),
            (ProgrammingError("stmt", {}, RuntimeError("missing table")), 501),
            (SQLAlchemyError("db down"), 503),
        ],
        ids=["install-error", "pin-error", "invalid-bundle", "pydantic-validation", "git-content-ref", "not-published", "integrity", "programming", "sqlalchemy"],
    )
    def test_errors_map_to_their_http_status(
        self,
        client: TestClient,
        error: Exception,
        expected_status: int,
    ) -> None:
        with (
            patch(
                "farna.api.routes.library.install_library_item",
                new_callable=AsyncMock,
                side_effect=error,
            ),
        ):
            resp = client.post(
                f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == expected_status, resp.text


def _backend_row(
    *,
    backend_id: uuid.UUID,
    org_id: uuid.UUID = _ORG_ID,
    status_value: str = "active",
    tier: str = "native",
    credentials: bytes = b"ciphertext",
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
) -> MagicMock:
    backend = MagicMock()
    backend.id = backend_id
    backend.name = f"backend-{backend_id}"
    backend.organisation_id = org_id
    backend.status = status_value
    backend.tier = tier
    backend.credentials_ciphertext = credentials
    backend.visibility = visibility
    backend.owner_team_id = owner_team_id
    return backend


class TestOnboardingPipelineModelBackendSelection:
    def test_selected_backend_is_validated_and_bound_to_unbound_installed_agents(
        self,
        client: TestClient,
    ) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        backend_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": "not-a-uuid"},
            {"entity_type": "agent", "entity_id": str(agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        bound_agent = MagicMock()
        bound_agent.organisation_id = _ORG_ID
        bound_agent.model_backend_id = None

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=installed_entities,
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=_backend_row(backend_id=backend_id),
            ) as get_backend,
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                return_value=bound_agent,
            ) as get_agent_mock,
            patch("farna.api.routes.library.append_published_version", new_callable=AsyncMock) as append_version,
            install_patch as install_call,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 201, resp.text
        assert get_backend.await_args.args[1] == backend_id
        get_agent_mock.assert_awaited_once()
        assert bound_agent.model_backend_id == backend_id
        append_version.assert_awaited_once()
        assert append_version.await_args.args[1] is bound_agent
        assert append_version.await_args.kwargs["source"] == "authored"
        assert install_call.await_args.kwargs["primitive_id"] == primitive_id

    def test_missing_or_foreign_org_agents_are_skipped_when_binding(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        backend_id = uuid.uuid4()
        missing_agent_id = uuid.uuid4()
        foreign_agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": str(missing_agent_id)},
            {"entity_type": "agent", "entity_id": str(foreign_agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        foreign_agent = MagicMock()
        foreign_agent.organisation_id = uuid.uuid4()
        foreign_agent.model_backend_id = None

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=installed_entities,
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=_backend_row(backend_id=backend_id),
            ),
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                side_effect=[None, foreign_agent],
            ) as get_agent_mock,
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 201, resp.text
        assert get_agent_mock.await_count == 2
        assert foreign_agent.model_backend_id is None
        assert "onboarding_model_backend" not in install.resolved_manifest

    def test_explicit_agent_backend_binding_is_not_overwritten(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        backend_id = uuid.uuid4()
        explicit_backend_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": str(agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        bound_agent = MagicMock()
        bound_agent.organisation_id = _ORG_ID
        bound_agent.model_backend_id = explicit_backend_id

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=installed_entities,
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=_backend_row(backend_id=backend_id),
            ),
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                return_value=bound_agent,
            ),
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 201, resp.text
        assert bound_agent.model_backend_id == explicit_backend_id

    def test_repeat_onboarding_with_new_backend_rebinds_previous_selection(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        first_backend_id = uuid.uuid4()
        second_backend_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": str(agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        bound_agent = MagicMock()
        bound_agent.organisation_id = _ORG_ID
        bound_agent.model_backend_id = None

        with (
            patch(
                "farna.api.routes.library.install_library_item",
                new_callable=AsyncMock,
                side_effect=[
                    LibraryItemInstallResult(install=install, already_installed=False, primitive_type="workflow"),
                    LibraryItemInstallResult(install=install, already_installed=True, primitive_type="workflow"),
                ],
            ),
            patch(
                "farna.api.routes.library._load_installed_entities",
                new_callable=AsyncMock,
                return_value=installed_entities,
            ),
            patch(
                "farna.api.routes.library.compute_readiness",
                new_callable=AsyncMock,
                return_value=Readiness(runnable=True, unmet=[]),
            ),
            patch(
                "farna.api.routes.library.get_pipeline",
                new_callable=AsyncMock,
                return_value=_pipeline_row("Onboarding Pipeline"),
            ),
            patch(
                "farna.api.routes.library._enforce_imported_connector_team_gate",
                new_callable=AsyncMock,
            ),
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                side_effect=[
                    _backend_row(backend_id=first_backend_id),
                    _backend_row(backend_id=second_backend_id),
                ],
            ),
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                return_value=bound_agent,
            ),
        ):
            first = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(first_backend_id)},
            )
            assert first.status_code == 201, first.text
            assert bound_agent.model_backend_id == first_backend_id
            second = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(second_backend_id)},
            )

        assert second.status_code == 200, second.text
        assert second.json()["already_installed"] is True
        assert bound_agent.model_backend_id == second_backend_id

    def test_repeat_onboarding_preserves_an_operator_changed_agent_backend(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        first_backend_id = uuid.uuid4()
        second_backend_id = uuid.uuid4()
        operator_backend_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        install = _install_record()
        installed_entities = [
            {"entity_type": "agent", "entity_id": str(agent_id)},
            {"entity_type": "pipeline", "entity_id": str(pipeline_id)},
        ]
        bound_agent = MagicMock()
        bound_agent.organisation_id = _ORG_ID
        bound_agent.model_backend_id = None

        with (
            patch(
                "farna.api.routes.library.install_library_item",
                new_callable=AsyncMock,
                side_effect=[
                    LibraryItemInstallResult(install=install, already_installed=False, primitive_type="workflow"),
                    LibraryItemInstallResult(install=install, already_installed=True, primitive_type="workflow"),
                ],
            ),
            patch(
                "farna.api.routes.library._load_installed_entities",
                new_callable=AsyncMock,
                return_value=installed_entities,
            ),
            patch(
                "farna.api.routes.library.compute_readiness",
                new_callable=AsyncMock,
                return_value=Readiness(runnable=True, unmet=[]),
            ),
            patch(
                "farna.api.routes.library.get_pipeline",
                new_callable=AsyncMock,
                return_value=_pipeline_row("Onboarding Pipeline"),
            ),
            patch(
                "farna.api.routes.library._enforce_imported_connector_team_gate",
                new_callable=AsyncMock,
            ),
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                side_effect=[
                    _backend_row(backend_id=first_backend_id),
                    _backend_row(backend_id=second_backend_id),
                ],
            ),
            patch(
                "farna.api.routes.library.get_agent",
                new_callable=AsyncMock,
                return_value=bound_agent,
            ),
        ):
            first = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(first_backend_id)},
            )
            assert first.status_code == 201, first.text
            assert bound_agent.model_backend_id == first_backend_id
            bound_agent.model_backend_id = operator_backend_id
            second = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(second_backend_id)},
            )

        assert second.status_code == 200, second.text
        assert bound_agent.model_backend_id == operator_backend_id

    def test_omitted_backend_skips_validation_and_binding(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch("farna.api.routes.library.get_model_backend", new_callable=AsyncMock) as get_backend,
            patch("farna.api.routes.library.get_agent", new_callable=AsyncMock) as get_agent_mock,
            install_patch,
            entities_patch,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline"},
            )

        assert resp.status_code == 201, resp.text
        get_backend.assert_not_awaited()
        get_agent_mock.assert_not_awaited()

    @pytest.mark.parametrize(
        ("backend_factory", "expected_code"),
        [
            (lambda backend_id: None, "model_backend_not_found"),
            (
                lambda backend_id: _backend_row(backend_id=backend_id, org_id=uuid.uuid4()),
                "model_backend_not_found",
            ),
            (
                lambda backend_id: _backend_row(backend_id=backend_id, status_value="disabled"),
                "model_backend_inactive",
            ),
            (
                lambda backend_id: _backend_row(backend_id=backend_id, tier="in_dev"),
                "model_backend_unusable",
            ),
            (
                lambda backend_id: _backend_row(backend_id=backend_id, credentials=b""),
                "model_backend_unusable",
            ),
        ],
        ids=["missing", "other-org", "inactive", "in-dev", "no-credentials"],
    )
    def test_invalid_backend_is_rejected_with_a_typed_error_before_any_write(
        self,
        client: TestClient,
        backend_factory: Any,
        expected_code: str,
    ) -> None:
        primitive_id = uuid.uuid4()
        backend_id = uuid.uuid4()

        with (
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=backend_factory(backend_id),
            ),
            patch(
                "farna.api.routes.library.install_library_item",
                new_callable=AsyncMock,
            ) as install_call,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["code"] == expected_code
        assert isinstance(body["detail"], str)
        install_call.assert_not_awaited()

    def test_a_team_scoped_caller_cannot_select_another_teams_backend(self) -> None:
        team_a = uuid.uuid4()
        backend_id = uuid.uuid4()
        team_client = _build_client(_principal())
        app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
            username="testuser",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role="admin",
            team_id=team_a,
        )
        try:
            with (
                patch(
                    "farna.api.routes.library.get_model_backend",
                    new_callable=AsyncMock,
                    return_value=_backend_row(
                        backend_id=backend_id,
                        visibility="team",
                        owner_team_id=uuid.uuid4(),
                    ),
                ),
                patch(
                    "farna.api.routes.library.install_library_item",
                    new_callable=AsyncMock,
                ) as install_call,
            ):
                resp = team_client.post(
                    f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
                    json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
                )
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "model_backend_not_found"
        install_call.assert_not_awaited()

    def test_a_team_private_backend_is_refused_for_an_org_owned_install(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        backend_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Onboarding Pipeline"),
        )
        with (
            patch(
                "farna.api.routes.library.get_model_backend",
                new_callable=AsyncMock,
                return_value=_backend_row(
                    backend_id=backend_id,
                    visibility="team",
                    owner_team_id=uuid.uuid4(),
                ),
            ),
            install_patch,
            entities_patch as entities_call,
            readiness_patch,
            pipeline_patch,
            gate_patch,
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Onboarding Pipeline", "model_backend_id": str(backend_id)},
            )

        assert resp.status_code == 409, resp.text
        assert "model_backend_team_mismatch" in resp.json()["detail"]
        entities_call.assert_not_awaited()


class TestOnboardingPipelineCarriesTheTierMapping:
    """FAR-2973: the install step's tier -> backend binding reaches the install."""

    def test_the_mapping_is_forwarded_to_the_install(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()
        mapping = {"light": "b-light", "standard": "b-standard", "deep": "b-deep"}

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Tiered Review"),
        )
        with install_patch as install_call, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Tiered Review", "tier_backend_mapping": mapping},
            )

        assert resp.status_code == 201, resp.text
        assert install_call.await_args.kwargs["tier_backend_mapping"] == mapping

    def test_an_omitted_mapping_stays_omitted(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        install = _install_record()

        install_patch, entities_patch, readiness_patch, pipeline_patch, gate_patch = _route_patches(
            install=install,
            already_installed=False,
            installed_entities=_pipeline_entity(pipeline_id),
            pipeline=_pipeline_row("Plain Install"),
        )
        with install_patch as install_call, entities_patch, readiness_patch, pipeline_patch, gate_patch:
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Plain Install"},
            )

        assert resp.status_code == 201, resp.text
        assert install_call.await_args.kwargs["tier_backend_mapping"] is None

    def test_an_unknown_tier_is_refused_as_caller_input_not_a_bundle_error(self, client: TestClient) -> None:
        primitive_id = uuid.uuid4()

        with patch(
            "farna.api.routes.library.install_library_item",
            new_callable=AsyncMock,
            side_effect=TierBackendMappingError("unknown review tier(s) in mapping: ['paranoid']"),
        ):
            resp = client.post(
                f"/api/v1/libraries/{primitive_id}/onboarding-pipeline",
                json={"name": "Tiered Review", "tier_backend_mapping": {"paranoid": "x"}},
            )

        assert resp.status_code == 422, resp.text
        assert "unknown review tier" in resp.json()["detail"]
        assert "bundle" not in resp.json()["detail"].lower()


def test_onboarding_pipeline_permission_denied_is_403(client: TestClient) -> None:
    from farna.auth.permissions import PermissionDenied

    with patch(
        "farna.api.routes.library.install_library_item",
        new_callable=AsyncMock,
        side_effect=PermissionDenied(permission="secret.use", required_role="operator", actual_role=None, reason="not_granted"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/onboarding-pipeline",
            json={"name": "Onboarding Pipeline"},
        )
    assert resp.status_code == 403
    assert "secret.use" in resp.json()["detail"]
