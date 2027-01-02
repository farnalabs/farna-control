from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import farna.catalogue_bundle_content as catalogue_bundle_content
import farna.catalogue_bundle_requirements as catalogue_requirements
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.agent_catalogue import (
    AgentCatalogueBundle,
    AgentCatalogueBundleContent,
    bundle_digest,
    get_agent_catalogue_bundle,
)
from farna.core.exceptions import SnapshotLockNotAvailableError
from farna.core.pipeline_engine.git_content import GitContentRefError
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_AGENT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")

_PREFIX = "farna.api.routes.agent_catalogue."


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_session() -> AsyncMock:
    return configure_mock_session(AsyncMock(), allow_empty_execute=True)


@pytest.fixture
def client() -> Generator[tuple[TestClient, AsyncMock], None, None]:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app), session
    app.dependency_overrides.clear()


def _locked_pipeline(config_json: dict[str, object] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        owner_team_id=None,
        environment_profile_id=None,
        workspace_id=_WORKSPACE_ID,
        run_context_defaults={},
        config_json=config_json if config_json is not None else {},
    )


def test_list_catalogue_returns_bundles(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    response = http.get("/api/v1/agents/catalogue")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == len(body["items"])
    assert body["total"] >= 2
    identifiers = {item["identifier"] for item in body["items"]}
    assert "runtime-repository" in identifiers
    assert "persona-pull-request-reviewer" in identifiers


def test_copy_unknown_bundle_returns_404(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    response = http.post("/api/v1/agents/catalogue/not-a-bundle/copy")
    assert response.status_code == 404
    assert response.json()["detail"] == "Catalogue bundle not found"


def test_add_unknown_bundle_returns_404(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    response = http.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/not-a-bundle")
    assert response.status_code == 404
    assert response.json()["detail"] == "Catalogue bundle not found"


def _agent_row() -> SimpleNamespace:
    return SimpleNamespace(
        id=_AGENT_ID,
        organisation_id=_ORG_ID,
        name="Specification Implementer",
        description="desc",
        is_executable=True,
        input_schema_id=None,
        input_schema_version=None,
        output_schema_id=None,
        output_schema_version=None,
        prompt_template="prompt",
        prompt_version_history=[],
        model_backend_id=None,
        connector_type_refs=[],
        checks=None,
        retry_policy={},
        token_budget=None,
        max_input_length=None,
        library_id=None,
        prompt_always_visible=False,
        required_environment_capabilities=[],
        template_id=None,
        agent_commands=None,
        schema_profile=None,
        parameter_schema_id=None,
        visibility="org",
        owner_team_id=None,
        workspace_id=_WORKSPACE_ID,
        catalogue_source={
            "identifier": "persona-specification-implementer",
            "version": "1.0.0",
            "digest": "sha256:" + "a" * 64,
            "provenance_class": "observed",
        },
        account_id=_USER_ID,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def test_add_to_pipeline_maps_snapshot_lock_busy_to_503(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    with (
        patch(f"{_PREFIX}_set_rls_context", new_callable=AsyncMock),
        patch(
            f"{_PREFIX}_reapply_team_gate_inside_mutation_txn",
            new_callable=AsyncMock,
            side_effect=SnapshotLockNotAvailableError(),
        ),
        patch(f"{_PREFIX}_raise_snapshot_lock_busy", side_effect=HTTPException(status_code=503, detail="busy")),
    ):
        response = http.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer")
    assert response.status_code == 503


def test_add_to_pipeline_maps_graph_write_error_through_finalizer(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    with (
        patch(f"{_PREFIX}_set_rls_context", new_callable=AsyncMock),
        patch(f"{_PREFIX}_reapply_team_gate_inside_mutation_txn", new_callable=AsyncMock, return_value=_locked_pipeline()),
        patch(f"{_PREFIX}_load_locked_pipeline_graph", new_callable=AsyncMock, return_value=([], [])),
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, return_value=_agent_row()),
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
        patch(f"{_PREFIX}_save_locked_graph", new_callable=AsyncMock, side_effect=GitContentRefError("bad content")),
        patch(
            f"{_PREFIX}_finalize_locked_graph_save",
            new_callable=AsyncMock,
            side_effect=HTTPException(status_code=422, detail="bad content"),
        ) as finalizer,
    ):
        response = http.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer")
    assert response.status_code == 422
    finalizer.assert_awaited_once()


def test_add_to_pipeline_passes_stored_policy_config_to_save(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    policy = {"onboarding_job": {"job": "review-a-pr", "credential_scopes": ["pr.review"]}}
    save = AsyncMock(return_value=([], [], []))
    with (
        patch(f"{_PREFIX}_set_rls_context", new_callable=AsyncMock),
        patch(f"{_PREFIX}_reapply_team_gate_inside_mutation_txn", new_callable=AsyncMock, return_value=_locked_pipeline(config_json=policy)),
        patch(f"{_PREFIX}_load_locked_pipeline_graph", new_callable=AsyncMock, return_value=([], [])),
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, return_value=_agent_row()),
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
        patch(f"{_PREFIX}_save_locked_graph", new=save),
    ):
        response = http.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer")
    assert response.status_code == 201, response.text
    assert save.await_args.kwargs["pipeline_config"] == policy


def test_add_to_pipeline_saved_none_returns_404(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    with (
        patch(f"{_PREFIX}_set_rls_context", new_callable=AsyncMock),
        patch(f"{_PREFIX}_reapply_team_gate_inside_mutation_txn", new_callable=AsyncMock, return_value=_locked_pipeline()),
        patch(f"{_PREFIX}_load_locked_pipeline_graph", new_callable=AsyncMock, return_value=([], [])),
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, return_value=_agent_row()),
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
        patch(f"{_PREFIX}_save_locked_graph", new_callable=AsyncMock, return_value=None),
    ):
        response = http.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer")
    assert response.status_code == 404
    assert response.json()["detail"] == "Pipeline not found"


def test_copy_unknown_bundle_version_returns_404(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    response = http.post("/api/v1/agents/catalogue/persona-pull-request-reviewer/copy", params={"version": "9.9.9"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Catalogue bundle version not found"


def test_add_unknown_bundle_version_returns_404(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    response = http.post(
        f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer",
        params={"version": "9.9.9"},
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "Catalogue bundle version not found"


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/agents/catalogue/persona-pull-request-reviewer/copy", "post"),
        (f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer", "post"),
    ],
)
def test_catalogue_selection_refuses_an_incompatible_stack_tuple(
    client: tuple[TestClient, AsyncMock],
    path: str,
    method: str,
) -> None:
    http, _session = client
    with patch(f"{_PREFIX}current_run_stack_tuple", return_value="typescript-pnpm-vitest"):
        response = getattr(http, method)(path)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "catalogue_bundle.stack_tuple_mismatch" in detail
    assert "python-uv-pytest" in detail
    assert "typescript-pnpm-vitest" in detail


def _register_historical_version(monkeypatch: pytest.MonkeyPatch, identifier: str) -> tuple[str, str]:
    """Make version 1.1.0 current (typescript-only) and deprecate compatible 1.0.0."""
    old_bundle = get_agent_catalogue_bundle(identifier, "1.0.0")
    old_requirements = catalogue_requirements.get_catalogue_bundle_requirements(identifier, "1.0.0")
    assert old_bundle is not None
    assert old_requirements is not None
    new_content = AgentCatalogueBundleContent(
        identifier=old_bundle.identifier,
        name=old_bundle.name,
        kind=old_bundle.kind,
        description="Current bundle content.",
        prompt_template=old_bundle.prompt_template,
        agent_commands=old_bundle.agent_commands,
        required_environment_capabilities=old_bundle.required_environment_capabilities,
        connector_type_refs=old_bundle.connector_type_refs,
    )
    provisional = AgentCatalogueBundle(
        identifier=new_content.identifier,
        name=new_content.name,
        kind=new_content.kind,
        version="1.1.0",
        description=new_content.description,
        prompt_template=new_content.prompt_template,
        agent_commands=new_content.agent_commands,
        required_environment_capabilities=new_content.required_environment_capabilities,
        connector_type_refs=new_content.connector_type_refs,
    )
    new_requirements = catalogue_requirements.CatalogueBundleRequirements(
        identifier=identifier,
        version="1.1.0",
        compatible_stack_tuples=("typescript-pnpm-vitest",),
        required_capabilities=old_requirements.required_capabilities,
        content_digest=bundle_digest(provisional),
    )
    deprecated_old = replace(
        old_requirements,
        deprecated=True,
        deprecation_notice="Version 1.0.0 is deprecated. Use version 1.1.0.",
        replaced_by_version="1.1.0",
    )
    updated_requirements = dict(catalogue_requirements.CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(identifier, "1.0.0")] = deprecated_old
    updated_requirements[(identifier, "1.1.0")] = new_requirements
    updated_versions = dict(catalogue_requirements.CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions[identifier] = "1.1.0"
    updated_content = dict(catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS)
    updated_content[(identifier, "1.1.0")] = new_content
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    monkeypatch.setattr(catalogue_requirements, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    monkeypatch.setattr(catalogue_bundle_content, "CATALOGUE_BUNDLE_CONTENT_VERSIONS", updated_content)
    return bundle_digest(old_bundle), old_bundle.description


def _created_row_for_bundle(bundle: AgentCatalogueBundle) -> SimpleNamespace:
    row = _agent_row()
    row.catalogue_source = {
        "identifier": bundle.identifier,
        "version": bundle.version,
        "digest": bundle_digest(bundle),
        "provenance_class": "observed",
    }
    return row


def test_copy_selects_and_pins_the_requested_version(
    client: tuple[TestClient, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, session = client
    identifier = "persona-specification-implementer"
    old_digest, old_description = _register_historical_version(monkeypatch, identifier)

    with patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock):
        current_response = http.post(f"/api/v1/agents/catalogue/{identifier}/copy")
    assert current_response.status_code == 409, current_response.text
    assert "typescript-pnpm-vitest" in current_response.json()["detail"]

    def create_for_bundle(
        session: object,
        *,
        org_id: uuid.UUID,
        workspace_id: object,
        account_id: uuid.UUID,
        bundle: AgentCatalogueBundle,
    ) -> SimpleNamespace:
        del session, org_id, workspace_id, account_id
        return _created_row_for_bundle(bundle)

    with (
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, side_effect=create_for_bundle) as create,
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
    ):
        response = http.post(f"/api/v1/agents/catalogue/{identifier}/copy", params={"version": "1.0.0"})
    assert response.status_code == 201, response.text
    selected = create.await_args.kwargs["bundle"]
    assert selected.version == "1.0.0"
    assert selected.deprecated is True
    assert selected.description == old_description
    body = response.json()
    assert body["catalogue_source"]["version"] == "1.0.0"
    assert body["catalogue_source"]["digest"] == old_digest
    assert body["catalogue_source"]["identifier"] == identifier
    assert session.begin.called


def test_add_selects_the_requested_version(
    client: tuple[TestClient, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, _session = client
    identifier = "persona-specification-implementer"
    old_digest, old_description = _register_historical_version(monkeypatch, identifier)

    def create_for_bundle(
        session: object,
        *,
        org_id: uuid.UUID,
        workspace_id: object,
        account_id: uuid.UUID,
        bundle: AgentCatalogueBundle,
    ) -> SimpleNamespace:
        del session, org_id, workspace_id, account_id
        return _created_row_for_bundle(bundle)

    with (
        patch(f"{_PREFIX}_set_rls_context", new_callable=AsyncMock),
        patch(f"{_PREFIX}_reapply_team_gate_inside_mutation_txn", new_callable=AsyncMock, return_value=_locked_pipeline()),
        patch(f"{_PREFIX}_load_locked_pipeline_graph", new_callable=AsyncMock, return_value=([], [])),
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, side_effect=create_for_bundle) as create,
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
        patch(f"{_PREFIX}_save_locked_graph", new_callable=AsyncMock, return_value=([], [], [])),
    ):
        response = http.post(
            f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/{identifier}",
            params={"version": "1.0.0"},
        )
    assert response.status_code == 201, response.text
    selected = create.await_args.kwargs["bundle"]
    assert selected.version == "1.0.0"
    assert selected.deprecated is True
    assert selected.description == old_description
    body = response.json()
    assert body["agent"]["catalogue_source"]["version"] == "1.0.0"
    assert body["agent"]["catalogue_source"]["digest"] == old_digest


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/agents/catalogue/persona-pull-request-reviewer/copy", "post"),
        (f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/persona-specification-implementer", "post"),
    ],
)
def test_catalogue_mutations_require_operator_role(
    client: tuple[TestClient, AsyncMock],
    path: str,
    method: str,
) -> None:
    http, _session = client
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="viewer@test",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )
    response = getattr(http, method)(path)
    assert response.status_code == 403, response.text
    assert "requires 'operator' role" in response.json()["detail"]


def test_copy_with_blank_selection_params_uses_defaults(client: tuple[TestClient, AsyncMock]) -> None:
    http, _session = client
    with (
        patch(f"{_PREFIX}create_agent_from_catalogue_bundle", new_callable=AsyncMock, return_value=_agent_row()) as create,
        patch(f"{_PREFIX}append_audit_event", new_callable=AsyncMock),
    ):
        response = http.post(
            "/api/v1/agents/catalogue/persona-specification-implementer/copy",
            params={"version": " "},
        )
    assert response.status_code == 201, response.text
    bundle = create.await_args.kwargs["bundle"]
    assert bundle.identifier == "persona-specification-implementer"
    assert bundle.version == "1.0.0"
