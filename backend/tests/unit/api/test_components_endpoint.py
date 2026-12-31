"""GET /api/v1/components and selection interface tests (COMP-01, COMP-02, COMP-04, COMP-05)."""

from __future__ import annotations

import copy
import uuid
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.components import COMPONENTS_READ_PERMISSION
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import PERMISSIONS, resolve_required
from farna.components_inventory import ComponentsInventoryError, build_components_inventory, load_generated_components_inventory
from farna.version_manifest import validate_manifest_data
from tests.unit.api.mock_session import configure_rls_preamble
from tests.unit.api.route_introspection import get_all_apiroutes, get_credential_kind, get_permission_tag

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_MODULE = "farna.api.routes.components"
_ROUTE_PATH = "/api/v1/components"
_SELECTION_PATH = "/api/v1/components/compatibility/selection"
_MANIFEST_PATH = next(parent for parent in Path(__file__).resolve().parents if (parent / "scripts" / "generate_version_manifest_tables.py").exists()) / "backend" / "src" / "farna" / "version_manifest" / "manifest.yaml"


def _make_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    configure_rls_preamble(session)
    authz_result = MagicMock()
    authz_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=authz_result)
    return session


def _build_client(role: str = "viewer") -> TestClient:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[_get_session_factory] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    return TestClient(app)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    test_client = _build_client("viewer")
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()


def _seeded_manifest() -> Any:
    data = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8"))
    seeded: dict[str, Any] = copy.deepcopy(data)
    components = {entry["id"]: entry for entry in seeded["components"]}
    components["control_plane"]["version"] = "9.9.9"
    components["control_plane"]["version_source"] = None
    components["control_plane"]["digest"] = "sha256:" + "c" * 64
    components["queue"]["note"] = "The reference licence policy blocks this component."
    seeded["capability_deltas"][0]["reason"] = "The tracker is addressed by issue reference and does not list work items."
    seeded["capability_deltas"][0]["effect"] = "The run proceeds without work-item listing; ticket read, link and write remain available."
    return validate_manifest_data(seeded)


def test_get_components_interface_against_a_seeded_installation_shows_every_listed_field(client: TestClient) -> None:
    inventory = build_components_inventory(_seeded_manifest())
    with patch(f"{_MODULE}.load_generated_components_inventory", return_value=inventory):
        resp = client.get(_ROUTE_PATH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["schema_version"] == 3
    assert body["curatorial_health_signal"] == "curation_only"
    assert "not a readiness assessment" in body["curatorial_health_note"]
    assert body["reference_stack"]["name"] == "Beta reference stack"
    assert body["reference_stack"]["version"] == "1.0.0"
    assert body["reference_stack"]["stack_tuple"] == "python-uv-pytest"
    assert [tuple["id"] for tuple in body["supported_stack_tuples"]] == ["typescript-pnpm-vitest"]
    assert body["supported_stack_tuples"][0]["versions"]["language"] == "6.0.2"
    assert [tuple["id"] for tuple in body["declared_stack_tuples"]] == ["python-uv-pytest"]

    components = {component["id"]: component for component in body["components"]}
    assert len(body["components"]) == 8
    application = components["control_plane"]
    assert application["name"] == "Farna Control application"
    assert application["status"] == "present"
    assert application["version"] == "9.9.9"
    assert application["digest"] == "sha256:" + "c" * 64
    assert application["digest_pinned"] is True
    assert application["licence"] == "BUSL-1.1"
    assert application["licence_links"] == [
        {
            "licence": "BUSL-1.1",
            "url": "https://github.com/farnalabs/farna-control/blob/main/LICENSE",
        }
    ]
    assert application["pin_source"] == "published image ghcr.io/farnalabs/farna-control"
    assert application["curatorial_health"]["state"] == "complete"
    compatibility = application["compatibility"]
    assert [entry["stack_tuple"] for entry in compatibility] == ["python-uv-pytest", "typescript-pnpm-vitest"]
    assert compatibility[0]["stack_name"] == "Python with uv and pytest"
    assert compatibility[0]["stack_status"] == "not_yet_supported"
    assert compatibility[0]["stack_versions"]["language"] == "3.12.4"
    assert compatibility[0]["status"] == "compatible"
    assert compatibility[0]["compatible"] is True
    assert compatibility[0]["versions"] == ["3.12.4"]
    assert compatibility[0]["reason"] is None
    assert compatibility[0]["reference"] == "version_manifest.components.control_plane.compatibility:python-uv-pytest"
    assert compatibility[1]["stack_status"] == "supported"
    assert compatibility[1]["versions"] == ["6.0.2"]
    queue = components["queue"]
    assert queue["curatorial_health"]["state"] == "needs_attention"
    assert "image digest is not pinned" in queue["curatorial_health"]["reasons"]
    assert "curator note recorded" in queue["curatorial_health"]["reasons"]
    assert [entry["compatible"] for entry in queue["compatibility"]] == [False, False]
    assert queue["compatibility"][1]["status"] == "incompatible"
    assert "licence policy blocks the Redis 8 queue" in queue["compatibility"][1]["reason"]
    runner = components["runner_service"]
    assert runner["status"] == "pending"
    assert runner["pending_reason"]
    assert runner["curatorial_health"]["state"] == "pending"
    assert "MIT" in components["farna_router"]["licence"]
    for component in body["components"]:
        assert [entry["stack_tuple"] for entry in component["compatibility"]] == ["python-uv-pytest", "typescript-pnpm-vitest"]
        for entry in component["compatibility"]:
            assert entry["stack_name"]
            assert entry["stack_versions"]
            assert entry["reference"].startswith("version_manifest.")
            if entry["compatible"]:
                assert entry["status"] == "compatible"
                assert entry["versions"]
                assert entry["reason"] is None
            else:
                assert entry["status"] == "incompatible"
                assert not entry["versions"]
                assert entry["reason"]
    assert components["farna_router"]["licence_links"] == [
        {"licence": "MIT (wrapped gateway)", "url": "https://opensource.org/license/mit"},
        {"licence": "BUSL-1.1 (wrapper)", "url": "https://github.com/farnalabs/farna-control/blob/main/LICENSE"},
    ]

    deltas = body["capability_deltas"]
    assert deltas
    delta = deltas[0]
    assert delta["port"] == "tracker"
    assert delta["adapter_identifier"] == "linear"
    assert delta["adapter_version"] == "1"
    assert delta["contract_version"] == "1.0"
    assert delta["capability"] == "work_item.list"
    assert delta["requirement"] == "optional"
    assert delta["source_identity"] == "linear tracker"
    assert delta["reason"] == "The tracker is addressed by issue reference and does not list work items."
    assert delta["effect"] == "The run proceeds without work-item listing; ticket read, link and write remain available."
    assert delta["reference"] == "version_manifest.capability_deltas:tracker:linear:work_item.list"


def test_get_components_serves_the_committed_generated_inventory(client: TestClient) -> None:
    resp = client.get(_ROUTE_PATH)

    assert resp.status_code == 200
    body = resp.json()
    expected = json_body(load_generated_components_inventory())
    assert body == expected
    assert [component["id"] for component in body["components"]] == [component["id"] for component in expected["components"]]
    assert [delta["source_identity"] for delta in body["capability_deltas"]] == ["linear tracker", "jira tracker"]


def test_get_components_fails_closed_when_the_inventory_artifact_is_unavailable(client: TestClient) -> None:
    with patch(f"{_MODULE}.load_generated_components_inventory", side_effect=ComponentsInventoryError("artifact missing")):
        resp = client.get(_ROUTE_PATH)

    assert resp.status_code == 500
    assert "Components inventory is unavailable" in resp.json()["detail"]
    assert "artifact missing" in resp.json()["detail"]


def test_edit_attempts_to_the_components_inventory_are_rejected(client: TestClient) -> None:
    with patch(f"{_MODULE}.load_generated_components_inventory", return_value=build_components_inventory()) as loader:
        for method in (client.put, client.patch, client.delete, client.post):
            resp = method(_ROUTE_PATH)
            assert resp.status_code == 405, f"{method.__name__} edit attempt was not rejected"

    loader.assert_not_called()


def _seeded_inventory() -> Any:
    return build_components_inventory(_seeded_manifest())


def _select(client: TestClient, payload: dict[str, str]) -> Any:
    with patch(f"{_MODULE}.load_generated_components_inventory", return_value=_seeded_inventory()):
        return client.post(_SELECTION_PATH, json=payload)


def test_selection_of_a_compatible_component_returns_the_declaration_it_relied_on(client: TestClient) -> None:
    resp = _select(client, {"component_id": "postgres", "stack_tuple": "typescript-pnpm-vitest", "version": "6.0.2"})

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "component_id": "postgres",
        "component_name": "PostgreSQL",
        "stack_tuple": "typescript-pnpm-vitest",
        "stack_name": "TypeScript with pnpm and vitest",
        "version": "6.0.2",
        "compatible": True,
        "reason": None,
        "declared_versions": ["6.0.2"],
        "reference": "version_manifest.components.postgres.compatibility:typescript-pnpm-vitest",
    }


def test_selection_is_refused_with_the_declared_reason_for_an_incompatible_component(client: TestClient) -> None:
    resp = _select(client, {"component_id": "queue", "stack_tuple": "typescript-pnpm-vitest", "version": "6.0.2"})

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "Queue" in detail
    assert "TypeScript with pnpm and vitest" in detail
    assert "licence policy blocks the Redis 8 queue" in detail


def test_selection_is_refused_for_a_declared_but_unsupported_stack(client: TestClient) -> None:
    resp = _select(client, {"component_id": "postgres", "stack_tuple": "python-uv-pytest", "version": "3.12.4"})

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "Python with uv and pytest" in detail
    assert "not supported yet" in detail
    assert "passing base end-to-end proof cell" in detail


def test_selection_is_refused_for_an_undeclared_stack(client: TestClient) -> None:
    resp = _select(client, {"component_id": "postgres", "stack_tuple": "rust-cargo", "version": "1.0.0"})

    assert resp.status_code == 409
    assert "rust-cargo" in resp.json()["detail"]
    assert "not declared in the pinned version manifest" in resp.json()["detail"]


def test_selection_is_refused_for_an_unsupported_version_naming_the_supported_versions(client: TestClient) -> None:
    resp = _select(client, {"component_id": "postgres", "stack_tuple": "typescript-pnpm-vitest", "version": "9.9.9"})

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "PostgreSQL" in detail
    assert "9.9.9" in detail
    assert "6.0.2" in detail


def test_selection_of_an_unknown_component_returns_404(client: TestClient) -> None:
    resp = _select(client, {"component_id": "widget", "stack_tuple": "typescript-pnpm-vitest", "version": "6.0.2"})

    assert resp.status_code == 404
    assert "Unknown component 'widget'" in resp.json()["detail"]


def test_selection_rejects_an_empty_request_field(client: TestClient) -> None:
    resp = _select(client, {"component_id": "", "stack_tuple": "typescript-pnpm-vitest", "version": "6.0.2"})

    assert resp.status_code == 422


def test_selection_fails_closed_when_the_inventory_artifact_is_unavailable(client: TestClient) -> None:
    with patch(f"{_MODULE}.load_generated_components_inventory", side_effect=ComponentsInventoryError("artifact missing")):
        resp = client.post(_SELECTION_PATH, json={"component_id": "postgres", "stack_tuple": "typescript-pnpm-vitest", "version": "6.0.2"})

    assert resp.status_code == 500
    assert "Components inventory is unavailable" in resp.json()["detail"]


def test_components_read_permission_resolves_to_viewer() -> None:
    assert COMPONENTS_READ_PERMISSION == "components.read"
    assert PERMISSIONS[COMPONENTS_READ_PERMISSION] == "viewer"
    assert resolve_required(COMPONENTS_READ_PERMISSION) == "viewer"


def _assert_components_read_gate(method: str) -> None:
    expected_path = _ROUTE_PATH if method == "GET" else _SELECTION_PATH
    matches = [route for route in get_all_apiroutes(app) if route.path == expected_path and method in (route.methods or set())]
    assert len(matches) == 1
    route = matches[0]
    tag = get_permission_tag(route)
    assert tag is not None
    assert tag["permission"] == COMPONENTS_READ_PERMISSION
    assert tag["permission_kind"] == "tenant_or_api_key"
    assert get_credential_kind(route) == "any_credential"


def test_components_route_is_gated_only_by_the_components_read_permission() -> None:
    _assert_components_read_gate("GET")


def test_selection_route_is_gated_only_by_the_components_read_permission() -> None:
    _assert_components_read_gate("POST")


def json_body(inventory: Any) -> dict[str, Any]:
    return inventory.model_dump(mode="json")
