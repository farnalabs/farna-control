"""GET /api/v1/runs/{run_id}/authored-values — the run-frozen authored-values read (FAR-1397).

Pins the shape, the snapshot provenance (never live pipeline/parameter-set
state), the read-side masking, the 404/tenancy behaviour and the viewer-level
permission gate shared with the run-detail read.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.middleware.sensitive_mask import SENSITIVE_VALUE_MASK
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import resolve_required
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_rls_preamble
from tests.unit.api.route_introspection import get_all_apiroutes, get_permission_tag

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000cc")
_AUTHENTICATED_VALUES_PATH = "/api/v1/runs/{run_id}/authored-values"
_RUN_DETAIL_PATH = "/api/v1/runs/{run_id}"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",  # nosec - test-only value
    )


def _make_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    authz_result = MagicMock()
    authz_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=authz_result)
    return session


def _make_run(*, owner_team_id: uuid.UUID | None = None) -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.pipeline_id = _PIPELINE_ID
    run.snapshot_id = _SNAPSHOT_ID
    run.organisation_id = _ORG_ID
    run.owner_team_id = owner_team_id
    return run


def _make_snapshot(
    *,
    parameter_bindings_json: Any = None,
    graph_json: Any = None,
    snapshot_version: int | None = 4,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=_SNAPSHOT_ID,
        organisation_id=_ORG_ID,
        snapshot_version=snapshot_version,
        parameter_bindings_json=parameter_bindings_json,
        graph_json=graph_json if graph_json is not None else {"nodes": [], "edges": []},
    )


def _principal(role: str = "admin", *, team_id: uuid.UUID | None = None) -> TenantPrincipal:
    return TenantPrincipal(
        username=f"{role}@test",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
        team_id=team_id,
        via_api_key=team_id is not None,
    )


def _build_client(principal: TenantPrincipal) -> TestClient:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[_get_session_factory] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=principal.organisation_id,
        account_id=principal.account_id,
        org_role=principal.org_role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    return TestClient(app)


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    test_client = _build_client(_principal("admin"))
    try:
        yield test_client
    finally:
        app.dependency_overrides.clear()


def test_returns_frozen_authored_values_with_explicit_provenance(client: TestClient) -> None:
    secret = "ghp_" + "0123456789abcdef" * 3
    bindings = {
        "node-1": {
            "agent_id": "00000000-0000-0000-0000-0000000000d1",
            "parameter_schema_id": "00000000-0000-0000-0000-0000000000d2",
            "parameter_set_id": "00000000-0000-0000-0000-0000000000d3",
            "resolved_values": {
                "allowed_files": ["alpha.py", "beta.py"],
                "api_key": "opaque-token",
                "note": f"token {secret}",
            },
        }
    }
    snapshot = _make_snapshot(parameter_bindings_json=bindings)

    with (
        patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=snapshot)),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == str(_RUN_ID)
    assert body["pipeline_id"] == str(_PIPELINE_ID)
    assert body["snapshot_id"] == str(_SNAPSHOT_ID)
    assert body["snapshot_version"] == 4
    assert body["provenance"] == "run_snapshot"
    node = body["nodes"]["node-1"]
    assert node["agent_id"] == "00000000-0000-0000-0000-0000000000d1"
    assert node["parameter_schema_id"] == "00000000-0000-0000-0000-0000000000d2"
    assert node["parameter_set_id"] == "00000000-0000-0000-0000-0000000000d3"
    assert node["resolved_values"]["allowed_files"] == ["alpha.py", "beta.py"]
    # Read masking: sensitive keys and credential-shaped values never read back raw.
    assert node["resolved_values"]["api_key"] == SENSITIVE_VALUE_MASK
    assert secret not in node["resolved_values"]["note"]


def test_legacy_snapshot_reads_frozen_graph_resolved_parameters(client: TestClient) -> None:
    graph = {
        "nodes": [
            {
                "id": "legacy-node",
                "agent_id": "00000000-0000-0000-0000-0000000000d1",
                "_resolved_parameters": {"allowed_files": ["legacy.py"]},
            }
        ],
        "edges": [],
    }
    snapshot = _make_snapshot(parameter_bindings_json=None, graph_json=graph)

    with (
        patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=snapshot)),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 200
    assert resp.json()["nodes"]["legacy-node"]["resolved_values"] == {"allowed_files": ["legacy.py"]}


def test_run_without_parameter_bindings_returns_empty_nodes(client: TestClient) -> None:
    with (
        patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=_make_snapshot())),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 200
    assert not resp.json()["nodes"]


def test_missing_run_returns_404_without_reading_a_snapshot(client: TestClient) -> None:
    load_snapshot = AsyncMock(return_value=_make_snapshot())

    with (
        patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=load_snapshot),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Run not found"
    load_snapshot.assert_not_awaited()


def test_missing_snapshot_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=None)),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 404
    assert str(_SNAPSHOT_ID) in resp.json()["detail"]


def test_foreign_org_run_is_looked_up_with_the_callers_org(client: TestClient) -> None:
    get_run_mock = AsyncMock(return_value=None)

    with (
        patch("farna.api.routes.runs.get_run", new=get_run_mock),
        patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=_make_snapshot())),
    ):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == 404
    get_run_mock.assert_awaited_once()
    call_args = get_run_mock.await_args
    assert call_args is not None
    assert call_args.args[1] == _RUN_ID
    assert call_args.kwargs["organisation_id"] == _ORG_ID
    assert call_args.kwargs["organisation_id"] != _OTHER_ORG_ID


def test_team_scoped_credential_cannot_read_another_teams_run() -> None:
    principal = _principal("viewer", team_id=_TEAM_A)
    test_client = _build_client(principal)
    try:
        with (
            patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run(owner_team_id=_TEAM_B))),
            patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=_make_snapshot())),
        ):
            resp = test_client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 404


def test_viewer_principal_can_read_authored_values() -> None:
    test_client = _build_client(_principal("viewer"))
    try:
        with (
            patch("farna.api.routes.runs.get_run", new=AsyncMock(return_value=_make_run())),
            patch("farna.api.routes.runs._load_snapshot_for_run", new=AsyncMock(return_value=_make_snapshot())),
        ):
            resp = test_client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200


def _route(path: str) -> Any:
    for route in get_all_apiroutes(app):
        if route.path == path and "GET" in (route.methods or set()):
            return route
    raise AssertionError(f"GET {path} is not registered on the app")


def test_permission_tag_matches_run_detail_and_resolves_to_viewer() -> None:
    authored_tag = get_permission_tag(_route(_AUTHENTICATED_VALUES_PATH))
    detail_tag = get_permission_tag(_route(_RUN_DETAIL_PATH))

    assert authored_tag is not None
    assert detail_tag is not None
    assert authored_tag["permission"] == "run.status"
    assert authored_tag["permission_kind"] == "tenant_or_api_key"
    assert authored_tag["permission"] == detail_tag["permission"]
    assert authored_tag["permission_kind"] == detail_tag["permission_kind"]
    assert resolve_required(authored_tag["permission"]) == "viewer"


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (ProgrammingError("s", {}, Exception()), 501),
        (SQLAlchemyError("boom"), 503),
        (IntegrityError("s", {}, Exception()), 409),
        (RuntimeError("kaboom"), 500),
    ],
)
def test_route_error_convention(client: TestClient, error: Exception, expected_status: int) -> None:
    with patch("farna.api.routes.runs.get_run", new=AsyncMock(side_effect=error)):
        resp = client.get(f"/api/v1/runs/{_RUN_ID}/authored-values")

    assert resp.status_code == expected_status
