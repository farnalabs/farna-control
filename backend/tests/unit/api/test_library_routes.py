"""Unit tests for /api/v1/libraries endpoints — CRUD, export/import, ratings.

Complements test_library_endpoint.py (list filtering + template→pipeline).
Unit tier: no DB — CRUD/service functions are patched at the route-module
boundary and the SQLAlchemy session is a contract-correct AsyncMock.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pydantic
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.pipelines import PipelineGraphNode
from farna.auth.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.library_service import (
    BuiltinPrimitiveReadOnlyError,
)
from farna.core.team_visibility import ConnectorTeamMismatch
from farna.db.crud.base import PageResult
from farna.db.models.pipeline_edge import PipelineEdge
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_NOW = datetime(2025, 1, 1, tzinfo=UTC)


class _ValidationProbe(pydantic.BaseModel):
    value: int


def _validation_error() -> pydantic.ValidationError:
    """Build a real pydantic ``ValidationError`` (a ``ValueError`` subclass)."""
    with pytest.raises(pydantic.ValidationError) as excinfo:
        _ValidationProbe.model_validate({"value": "not-an-int"})
    return excinfo.value


def _install_result(install: MagicMock, *, already_installed: bool = False):
    """Wrap a route-seeded install in the FAR-2883 explicit result object."""
    from farna.core.library_service.install import CollectionInstallResult

    return CollectionInstallResult(install=install, already_installed=already_installed)


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        dev_mode=True,
    )


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _principal(
    *,
    is_system_admin: bool = False,
    org_role: str = "admin",
    key_grants: frozenset[str] | None = None,
) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=org_role,
        is_system_admin=is_system_admin,
        key_grants=key_grants,
    )


def _build_client(principal: AuthenticatedPrincipal) -> tuple[TestClient, AsyncMock]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username=principal.username,
        organisation_id=principal.organisation_id,
        account_id=principal.account_id,
        org_role=principal.org_role,
        is_system_admin=principal.is_system_admin,
        key_grants=principal.key_grants,
    )
    # FAR-2682: the library READ routes resolve via the any-credential
    # dependency; both credential stacks share this principal.
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username=principal.username,
        organisation_id=principal.organisation_id,
        account_id=principal.account_id,
        org_role=principal.org_role,
        is_system_admin=principal.is_system_admin,
        key_grants=principal.key_grants,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    test_client = TestClient(app)
    test_client.mock_session = mock_session  # type: ignore[attr-defined]
    return test_client, mock_session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    test_client, _ = _build_client(_principal())
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def operator_client() -> Generator[TestClient, None, None]:
    test_client, _ = _build_client(_principal(org_role="operator", key_grants=frozenset()))
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _default_lifecycle_map_gate_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated route tests on the ordinary primitive path."""
    monkeypatch.setattr(
        "farna.api.routes.library.get_primitive",
        AsyncMock(return_value=_make_listable_primitive()),
    )


def _make_listable_primitive(
    *,
    pid: uuid.UUID | None = None,
    primitive_type: str = "workflow",
    name: str = "PR Review Workflow",
    source: str = "local",
    verified: bool | None = None,
    source_url: str | None = None,
) -> MagicMock:
    p = MagicMock()
    p.id = pid or uuid.uuid4()
    p.organisation_id = _ORG_ID
    p.source = source
    p.primitive_type = primitive_type
    p.name = name
    p.slug = "pr-review-workflow"
    p.description = "Automated workflow"
    p.author = _USER_ID.hex
    p.version = "1.0"
    p.tags = ["workflow"]
    p.content_json = {"agents": []}
    p.source_url = source_url
    p.forked_from = None
    p.checksum = None
    p.ed25519_signature = None
    p.verified = verified
    p.trust_tier = None
    p.tier = "native"
    p.download_count = 0
    p.average_rating = None
    p.review_count = 0
    p.owner_team_id = None
    p.visibility = "org"
    p.account_id = _USER_ID
    p.auto_update = True
    p.status = None
    p.manifest_pins = None
    p.trust_header = None
    p.created_at = _NOW
    p.updated_at = _NOW
    return p


# ---------------------------------------------------------------------------
# ping / get
# ---------------------------------------------------------------------------


def test_ping_returns_pong(client: TestClient) -> None:
    resp = client.get("/api/v1/libraries/ping")
    assert resp.status_code == 200
    assert resp.json() == {"pong": True}


def test_get_primitive_returns_validated_response(client: TestClient) -> None:
    prim = _make_listable_primitive()
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get(f"/api/v1/libraries/{prim.id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == str(prim.id)
    assert body["name"] == "PR Review Workflow"
    assert body["trust_tier"] is None


def test_get_primitive_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_get_primitive_missing_table_returns_501(client: TestClient) -> None:
    err = ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))
    with patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, side_effect=err):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}")
    assert resp.status_code == 501


def test_get_primitive_db_error_returns_503(client: TestClient) -> None:
    with patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, side_effect=SQLAlchemyError()):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}")
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# create / update / delete / restore
# ---------------------------------------------------------------------------


def _create_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "primitive_type": "workflow",
        "name": "New Workflow",
        "slug": "new-workflow",
        "content_json": {"agents": []},
    }
    payload.update(overrides)
    return payload


def test_get_lifecycle_map_primitive_returns_404_when_dev_mode_off(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get(f"/api/v1/libraries/{prim.id}")
    assert resp.status_code == 404


def test_create_lifecycle_map_primitive_returns_403_when_dev_mode_off(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock) as create_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries", json=_create_payload(primitive_type="lifecycle_map"))
    assert resp.status_code == 403
    create_mock.assert_not_awaited()


def test_create_lifecycle_map_primitive_rejects_ordinary_operator(operator_client: TestClient) -> None:
    # Pin dev_mode False so the changed-module batch stays environment
    # independent: the integration conftest imported into the same process sets
    # FARNA_CONTROL_DEV_MODE=true, which would otherwise flip the gate's input.
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock) as create_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = operator_client.post("/api/v1/libraries", json=_create_payload(primitive_type="lifecycle_map"))
    assert resp.status_code == 403
    create_mock.assert_not_awaited()


def test_create_lifecycle_map_primitive_allows_internal_operator(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=True)),
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries", json=_create_payload(primitive_type="lifecycle_map"))
    assert resp.status_code == 201, resp.text


def test_create_primitive_returns_201(client: TestClient) -> None:
    prim = _make_listable_primitive(name="New Workflow", primitive_type="workflow")
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries", json=_create_payload())
    assert resp.status_code == 201, resp.text
    assert resp.json()["name"] == "New Workflow"


def test_create_primitive_slug_collision_returns_409(client: TestClient) -> None:
    existing = _make_listable_primitive()
    with patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=existing):
        resp = client.post("/api/v1/libraries", json=_create_payload())
    assert resp.status_code == 409


def test_create_primitive_integrity_error_returns_409(client: TestClient) -> None:
    err = IntegrityError("INSERT", {}, Exception("unique constraint"))
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock, side_effect=err),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries", json=_create_payload())
    assert resp.status_code == 409


def test_create_primitive_invalid_type_rejected(client: TestClient) -> None:
    resp = client.post("/api/v1/libraries", json=_create_payload(primitive_type="bogus"))
    assert resp.status_code == 422


def test_create_composite_with_empty_content_json_rejected(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/libraries",
        json=_create_payload(primitive_type="composite", content_json={}),
    )
    assert resp.status_code == 422


def test_create_composite_with_missing_nodes_rejected(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/libraries",
        json=_create_payload(primitive_type="composite", content_json={"edges": []}),
    )
    assert resp.status_code == 422


def test_create_composite_with_missing_edges_rejected(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/libraries",
        json=_create_payload(primitive_type="composite", content_json={"nodes": [{"id": "n1"}]}),
    )
    assert resp.status_code == 422


def test_create_composite_with_graph_content_json_returns_201(client: TestClient) -> None:
    prim = _make_listable_primitive(name="New Composite", primitive_type="composite")
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(
            "/api/v1/libraries",
            json=_create_payload(
                primitive_type="composite",
                content_json={"nodes": [{"id": "n1"}], "edges": []},
            ),
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["primitive_type"] == "composite"


def test_update_lifecycle_map_primitive_returns_404_when_dev_mode_off(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim) as update_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{prim.id}", json={"name": "Hidden"})
    assert resp.status_code == 404
    update_mock.assert_not_awaited()


def test_update_primitive_returns_200(client: TestClient) -> None:
    prim = _make_listable_primitive(name="Renamed Workflow")
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{prim.id}", json={"name": "Renamed Workflow"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed Workflow"


def test_update_primitive_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{uuid.uuid4()}", json={"name": "Whatever"})
    assert resp.status_code == 404


def test_update_composite_with_empty_content_json_rejected(client: TestClient) -> None:
    prim = _make_listable_primitive(name="Existing Composite", primitive_type="composite")
    prim.content_json = {"nodes": [], "edges": []}
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{prim.id}", json={"content_json": {}})
    assert resp.status_code == 422


def test_update_composite_with_missing_nodes_rejected(client: TestClient) -> None:
    prim = _make_listable_primitive(name="Existing Composite", primitive_type="composite")
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{prim.id}", json={"content_json": {"edges": []}})
    assert resp.status_code == 422


def test_update_composite_with_graph_content_json_returns_200(client: TestClient) -> None:
    prim = _make_listable_primitive(name="Existing Composite", primitive_type="composite")
    prim.content_json = {"nodes": [{"id": "n1"}], "edges": []}
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(
            f"/api/v1/libraries/{prim.id}",
            json={"content_json": {"nodes": [{"id": "n1"}], "edges": []}},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["primitive_type"] == "composite"


def test_update_non_composite_content_json_skips_graph_validation(client: TestClient) -> None:
    prim = _make_listable_primitive(name="Some Workflow")
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{prim.id}", json={"content_json": {"agents": []}})
    assert resp.status_code == 200, resp.text


def test_update_content_json_missing_primitive_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.update_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.patch(f"/api/v1/libraries/{uuid.uuid4()}", json={"content_json": {}})
    assert resp.status_code == 404


def test_delete_lifecycle_map_primitive_returns_404_when_dev_mode_off(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.soft_delete_library_primitive", new_callable=AsyncMock, return_value=prim) as delete_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.delete(f"/api/v1/libraries/{prim.id}")
    assert resp.status_code == 404
    delete_mock.assert_not_awaited()


def test_delete_primitive_returns_200(client: TestClient) -> None:
    prim = _make_listable_primitive()
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.soft_delete_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.delete(f"/api/v1/libraries/{prim.id}")
    assert resp.status_code == 200, resp.text


def test_delete_primitive_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.soft_delete_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.delete(f"/api/v1/libraries/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_restore_lifecycle_map_primitive_returns_404_when_dev_mode_off(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.restore_library_primitive", new_callable=AsyncMock) as restore_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/restore")
    assert resp.status_code == 404
    restore_mock.assert_not_awaited()


def test_restore_lifecycle_map_gate_reads_through_include_deleted(client: TestClient) -> None:
    """The gate's row lookup must opt out of the soft-delete filter.

    A restore restores a row that IS soft-deleted, so a filter-scoped read can
    never see it and the lifecycle-map gate would be bypassed entirely.
    """
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim) as get_mock,
        patch("farna.api.routes.library.restore_library_primitive", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        client.post(f"/api/v1/libraries/{prim.id}/restore")

    get_mock.assert_awaited_once()
    assert get_mock.await_args.kwargs["include_deleted"] is True


def test_restore_primitive_returns_200(client: TestClient) -> None:
    prim = _make_listable_primitive()
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.restore_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/restore")
    assert resp.status_code == 200, resp.text


def test_restore_primitive_not_deleted_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.restore_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/restore")
    assert resp.status_code == 404


def test_restore_primitive_without_existing_row_skips_gate(client: TestClient) -> None:
    """A row the lookup cannot see skips the lifecycle-map gate and restores normally."""
    prim = _make_listable_primitive()
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.restore_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/restore")
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# copy-to-adapt
# ---------------------------------------------------------------------------


def test_copy_to_adapt_lifecycle_map_primitive_returns_404_when_dev_mode_off(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)),
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.copy_to_adapt", new_callable=AsyncMock, return_value=prim) as copy_mock,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/adapt", json={})
    assert resp.status_code == 404
    copy_mock.assert_not_awaited()


def test_copy_to_adapt_returns_200(client: TestClient) -> None:
    prim = _make_listable_primitive()
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.copy_to_adapt", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/adapt", json={})
    assert resp.status_code == 200, resp.text


def test_copy_to_adapt_builtin_read_only_returns_403(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch(
            "farna.api.routes.library.copy_to_adapt",
            new_callable=AsyncMock,
            side_effect=BuiltinPrimitiveReadOnlyError("read only"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/adapt", json={})
    assert resp.status_code == 403


def test_copy_to_adapt_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_library_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.copy_to_adapt", new_callable=AsyncMock, side_effect=LookupError("nope")),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/adapt", json={})
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def _make_pipeline_mock() -> MagicMock:
    p = MagicMock()
    p.id = uuid.uuid4()
    p.name = "My Pipeline/v1"
    return p


def test_export_pipeline_v1_returns_zip(client: TestClient) -> None:
    pipeline = _make_pipeline_mock()
    with (
        patch("farna.api.routes.library.get_pipeline", new_callable=AsyncMock, return_value=pipeline),
        patch("farna.api.routes.library.export_pipeline_bundle", new_callable=AsyncMock, return_value=b"zipbytes"),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/export/{pipeline.id}", params={"format": "v1"})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    assert "My_Pipeline_v1.modulo.zip" in resp.headers["content-disposition"]


def test_export_pipeline_v2_returns_yaml(client: TestClient) -> None:
    pipeline = _make_pipeline_mock()
    with (
        patch("farna.api.routes.library.get_pipeline", new_callable=AsyncMock, return_value=pipeline),
        patch("farna.api.routes.library.export_pipeline_bundle_v2", new_callable=AsyncMock, return_value="a: 1"),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/export/{pipeline.id}", params={"format": "v2"})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/x-yaml"


def test_export_pipeline_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_pipeline", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/export/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_export_pipeline_invalid_format_rejected(client: TestClient) -> None:
    resp = client.post(f"/api/v1/libraries/export/{uuid.uuid4()}", params={"format": "v9"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# import: upload-zip / analyse / confirm
# ---------------------------------------------------------------------------


def _bundle_resolution(**overrides: Any) -> Any:
    from farna.api.routes.library import _BundleResolution

    defaults: dict[str, Any] = {
        "pipeline_name": "Imported Pipeline",
        "warnings": ["Watch out"],
        "resolved_schemas": [],
        "resolved_connectors": [],
        "resolved_model_backends": [],
        "name_conflicts": [],
        "available_teams": [{"id": str(uuid.uuid4()), "name": "Team A"}],
    }
    defaults.update(overrides)
    return _BundleResolution(**defaults)


def test_upload_zip_happy_path_returns_analysis(client: TestClient) -> None:
    bundle = {"pipeline": {"name": "Zipped"}}
    with (
        patch("farna.api.routes.library.extract_bundle_json_from_zip", return_value=bundle),
        patch(
            "farna.api.routes.library._resolve_import_bundle",
            new_callable=AsyncMock,
            return_value=_bundle_resolution(pipeline_name="Zipped"),
        ),
    ):
        resp = client.post(
            "/api/v1/libraries/import/upload-zip",
            files={"file": ("bundle.modulo.zip", b"PK", "application/zip")},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pipeline_name"] == "Zipped"
    assert body["warnings"] == ["Watch out"]


def test_upload_zip_rejects_non_zip_filename(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/libraries/import/upload-zip",
        files={"file": ("bundle.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 400
    assert ".zip" in resp.json()["detail"]


def test_upload_zip_missing_bundle_json_returns_400(client: TestClient) -> None:
    with patch(
        "farna.api.routes.library.extract_bundle_json_from_zip",
        side_effect=LookupError("bundle.json not found in zip"),
    ):
        resp = client.post(
            "/api/v1/libraries/import/upload-zip",
            files={"file": ("bundle.zip", b"PK", "application/zip")},
        )
    assert resp.status_code == 400


def test_upload_zip_value_error_returns_400(client: TestClient) -> None:
    """A ``ValueError`` from extraction (bad ZIP / malformed JSON / zip bomb) maps to 400.

    The extractor raises ``ValueError`` for every malformed archive and for an
    oversized decompressed manifest; the route must surface that as a 400 rather
    than letting it fall through to a generic 500. The sibling LookupError test
    covers only the missing-manifest path.
    """
    with patch(
        "farna.api.routes.library.extract_bundle_json_from_zip",
        side_effect=ValueError("Invalid bundle: bundle.json decompresses to 999 bytes (max 100)"),
    ):
        resp = client.post(
            "/api/v1/libraries/import/upload-zip",
            files={"file": ("bundle.zip", b"PK", "application/zip")},
        )
    assert resp.status_code == 400, resp.text
    assert "decompresses to 999 bytes" in resp.json()["detail"]


def test_read_zip_upload_enforces_size_limit() -> None:
    from farna.api.routes.library import _MAX_UPLOAD_SIZE, _read_zip_upload

    oversized = MagicMock()
    oversized.filename = "big.zip"
    oversized.size = _MAX_UPLOAD_SIZE + 1
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_read_zip_upload(oversized))
    assert exc_info.value.status_code == 413


def test_analyse_bundle_returns_resolution(client: TestClient) -> None:
    with patch(
        "farna.api.routes.library._resolve_import_bundle",
        new_callable=AsyncMock,
        return_value=_bundle_resolution(),
    ):
        resp = client.post("/api/v1/libraries/import/analyse", json={"bundle": {"pipeline": {"name": "X"}}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pipeline_name"] == "Imported Pipeline"
    assert body["bundle_json"]


def test_analyse_bundle_db_error_returns_503(client: TestClient) -> None:
    with patch(
        "farna.api.routes.library._resolve_import_bundle",
        new_callable=AsyncMock,
        side_effect=SQLAlchemyError(),
    ):
        resp = client.post("/api/v1/libraries/import/analyse", json={"bundle": {}})
    assert resp.status_code == 503


def test_confirm_import_returns_summary(client: TestClient) -> None:
    materialized = {
        "pipeline_id": uuid.uuid4(),
        "pipeline_name": "Imported",
        "primitive_id": uuid.uuid4(),
        "agent_count": 2,
        "edge_count": 1,
        "schema_count": 1,
        "warnings": [],
    }
    with (
        patch("farna.api.routes.library.materialize_import", new_callable=AsyncMock, return_value=materialized),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": json.dumps({"pipeline": {}})})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "imported"
    assert body["agent_count"] == 2


def test_confirm_import_invalid_json_returns_400(client: TestClient) -> None:
    resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{not json"})
    assert resp.status_code == 400


def test_confirm_import_missing_table_returns_501(client: TestClient) -> None:
    err = ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))
    with (
        patch("farna.api.routes.library.materialize_import", new_callable=AsyncMock, side_effect=err),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert resp.status_code == 501


def test_confirm_import_git_content_ref_returns_422(client: TestClient) -> None:
    """An unpinned/malformed git-content agent prompt maps to 422 (FAR-220).

    The materialize path raises the typed ``GitContentRefError``; without the
    endpoint mapping it would escape as a raw 500 because it is not a DB error.
    """
    from farna.core.pipeline_engine.git_content import GitContentRefError

    with (
        patch(
            "farna.api.routes.library.materialize_import",
            new_callable=AsyncMock,
            side_effect=GitContentRefError("Agent 'Ref Agent' prompt_template git content ref 'git+https://github.com/org/repo#prompts/ref.md' is not pinned"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert resp.status_code == 422
    assert "not pinned" in resp.json()["detail"]


def test_confirm_import_egress_policy_on_non_sandbox_node_returns_422(client: TestClient) -> None:
    """FAR-1846: a bundle smuggling a sandbox-only field onto a non-sandbox node
    is rejected by the real import engine and the route maps that typed
    ``ValueError`` to a 422 naming the offending node and field.

    Pre-fix the uncaught ``ValueError`` escaped the endpoint and the shared
    ``handle_db_errors`` backstop answered a generic 500, so the caller never
    learned which node/field to repair.
    """
    from farna.core.workflow_import_export import BUNDLE_FORMAT_VERSION

    bundle = {
        "format_version": BUNDLE_FORMAT_VERSION,
        "pipeline": {
            "name": "Egress Smuggle",
            "graph_nodes_json": [
                {"id": "node-1", "node_type": "agent", "agent_id": "agent-1", "egress_policy": "none"},
            ],
        },
        "agents": [],
        "schemas": [],
        "edges": [],
    }
    with (
        # Only the engine's two existence lookups are stubbed; every other step
        # (bundle parsing, graph normalisation, the sandbox-only placement
        # check) is the real code, so the assertion below proves the engine's
        # own rejection message reaches the caller.
        patch(
            "farna.core.workflow_import_export.get_existing_agent_names",
            new_callable=AsyncMock,
            return_value=set(),
        ),
        patch(
            "farna.core.workflow_import_export.get_existing_pipeline_names",
            new_callable=AsyncMock,
            return_value=set(),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(
            "/api/v1/libraries/import/confirm",
            json={"bundle_json": json.dumps(bundle)},
        )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "egress_policy" in detail
    assert "node-1" in detail


def test_confirm_import_unsupported_bundle_format_returns_422(client: TestClient) -> None:
    """The pre-existing "Unsupported bundle format" rejection shares the same
    ``ValueError`` arm and maps to 422, not the backstop's generic 500.

    The format check is the FIRST statement of ``materialize_import``, so the
    real engine runs here with no internal stubs at all.
    """
    with (
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(
            "/api/v1/libraries/import/confirm",
            json={"bundle_json": json.dumps({"format_version": "999", "pipeline": {"name": "Legacy"}})},
        )
    assert resp.status_code == 422, resp.text
    assert "Unsupported bundle format" in resp.json()["detail"]


def test_confirm_import_pydantic_validation_error_uses_generic_backstop(client: TestClient) -> None:
    """FAR-1846 M2: a ``pydantic.ValidationError`` (a ``ValueError`` subclass)
    raised by the import engine must NOT be remapped by the invalid-bundle arm
    — it re-raises into the shared ``handle_db_errors`` backstop and keeps that
    established generic mapping, never surfacing the raw exception string.

    Pins the guard so the ``except ValueError`` arm cannot silently widen to
    swallow every ValidationError.
    """
    with (
        patch(
            "farna.api.routes.library.materialize_import",
            new_callable=AsyncMock,
            side_effect=_validation_error(),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "Data validation failed."


def test_install_collection_egress_policy_on_non_sandbox_node_returns_422(client: TestClient) -> None:
    """A collection install flows through ``materialize_import`` too, so the
    same invalid-bundle ``ValueError`` (FAR-1846 egress rejection) must map to
    422 on the install route rather than the backstop's generic 500.
    """
    from farna.core.workflow_import_export import _reject_sandbox_only_fields_off_sandbox

    # Derive the rejection from the REAL engine check so the test pins the
    # engine's message, not a hand-written string.
    with pytest.raises(ValueError, match=r"sandbox-only node fields") as excinfo:
        _reject_sandbox_only_fields_off_sandbox(
            [{"id": "node-1", "node_type": "agent", "egress_policy": "none"}],
        )
    rejection = excinfo.value

    with patch(
        "farna.api.routes.library.install_collection",
        new_callable=AsyncMock,
        side_effect=rejection,
    ):
        resp = client.post(f"/api/v1/libraries/collections/{uuid.uuid4()}/install")
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "egress_policy" in detail
    assert "node-1" in detail


def test_install_collection_pydantic_validation_error_uses_generic_backstop(client: TestClient) -> None:
    """FAR-1846 M2: the install route's invalid-bundle arm keeps the same
    ``pydantic.ValidationError`` exclusion as the confirm route — the error
    re-raises to the shared backstop's generic 422 rather than the raw string.
    """
    with patch(
        "farna.api.routes.library.install_collection",
        new_callable=AsyncMock,
        side_effect=_validation_error(),
    ):
        resp = client.post(f"/api/v1/libraries/collections/{uuid.uuid4()}/install")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "Data validation failed."


def test_install_collection_malformed_manifest_pipeline_id_returns_500(client: TestClient) -> None:
    """FAR-1846 M6: a corrupt ``resolved_manifest`` (a malformed ``pipeline_id``)
    is SERVER data, so parsing it must not fall into the caller-blaming 422 arm
    — it surfaces as a 500 with a server-defect detail.
    """
    install = MagicMock()
    install.resolved_manifest = {"pipeline_id": "not-a-uuid"}

    with patch(
        "farna.api.routes.library.install_collection",
        new_callable=AsyncMock,
        return_value=_install_result(install),
    ):
        resp = client.post(f"/api/v1/libraries/collections/{uuid.uuid4()}/install")
    assert resp.status_code == 500, resp.text
    assert "corrupt" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# ratings
# ---------------------------------------------------------------------------


def _make_rating() -> MagicMock:
    r = MagicMock()
    r.id = uuid.uuid4()
    r.primitive_id = uuid.uuid4()
    r.account_id = _USER_ID
    r.thumbs_up = True
    r.comment = "Great"
    r.created_at = _NOW
    return r


def test_list_ratings_returns_items(client: TestClient) -> None:
    primitive = _make_listable_primitive(primitive_type="workflow")
    page = PageResult(items=[_make_rating()], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=primitive),
        patch("farna.api.routes.library.list_ratings_for_primitive", new_callable=AsyncMock, return_value=page),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}/ratings")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert len(body["items"]) == 1


def test_lifecycle_map_ratings_are_hidden_from_ordinary_callers(client: TestClient) -> None:
    lifecycle_map = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=lifecycle_map),
        patch(
            "farna.api.routes.library.get_settings",
            return_value=Settings(
                database_url="postgresql+asyncpg://localhost/test",
                secret_key=_VALID_32,
                fernet_key=_VALID_32,
                admin_password="testpass",
                dev_mode=False,
            ),
        ),
    ):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}/ratings/aggregate")
    assert resp.status_code == 404


def test_rating_aggregate_returns_values(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_rating_aggregate", new_callable=AsyncMock, return_value=(4.5, 2)),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get(f"/api/v1/libraries/{uuid.uuid4()}/ratings/aggregate")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["average_rating"] == 4.5
    assert body["review_count"] == 2


def test_submit_rating_returns_201(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.submit_rating", new_callable=AsyncMock, return_value=_make_rating()),
        patch("farna.api.routes.library.update_primitive_ratings_aggregate", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings", json={"thumbs_up": True})
    assert resp.status_code == 201, resp.text


def test_submit_rating_self_rating_forbidden(client: TestClient) -> None:
    from farna.db.crud.rating import SelfRatingError

    with (
        patch(
            "farna.api.routes.library.submit_rating",
            new_callable=AsyncMock,
            side_effect=SelfRatingError("cannot rate own primitive"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings", json={"thumbs_up": True})
    assert resp.status_code == 403


def test_submit_rating_duplicate_returns_409(client: TestClient) -> None:
    from farna.db.crud.rating import DuplicateRatingError

    with (
        patch(
            "farna.api.routes.library.submit_rating",
            new_callable=AsyncMock,
            side_effect=DuplicateRatingError("already rated"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings", json={"thumbs_up": True})
    assert resp.status_code == 409


def test_submit_rating_cooldown_returns_429(client: TestClient) -> None:
    from farna.db.crud.rating import RatingCooldownError

    with (
        patch(
            "farna.api.routes.library.submit_rating",
            new_callable=AsyncMock,
            side_effect=RatingCooldownError("slow down"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings", json={"thumbs_up": True})
    assert resp.status_code == 429


def test_submit_rating_overlong_comment_rejected(client: TestClient) -> None:
    resp = client.post(
        f"/api/v1/libraries/{uuid.uuid4()}/ratings",
        json={"thumbs_up": True, "comment": "x" * 2001},
    )
    assert resp.status_code == 422


def test_lifecycle_map_abuse_reports_are_hidden_from_ordinary_callers(client: TestClient) -> None:
    lifecycle_map = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=lifecycle_map),
        patch(
            "farna.api.routes.library.get_settings",
            return_value=Settings(
                database_url="postgresql+asyncpg://localhost/test",
                secret_key=_VALID_32,
                fernet_key=_VALID_32,
                admin_password="testpass",
                dev_mode=False,
            ),
        ),
    ):
        resp = client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/ratings/abuse",
            json={"reason": "Inappropriate content here"},
        )
    assert resp.status_code == 404


def test_submit_abuse_report_returns_201(client: TestClient) -> None:
    report = MagicMock()
    report.id = uuid.uuid4()
    report.primitive_id = uuid.uuid4()
    report.rating_id = None
    report.reporter_account_id = _USER_ID
    report.reason = "Inappropriate content here"
    report.status = "open"
    report.created_at = _NOW
    with (
        patch("farna.api.routes.library.submit_abuse_report", new_callable=AsyncMock, return_value=report),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/ratings/abuse",
            json={"reason": "Inappropriate content here"},
        )
    assert resp.status_code == 201, resp.text


def test_submit_abuse_report_short_reason_rejected(client: TestClient) -> None:
    resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings/abuse", json={"reason": "short"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Response-model serialization against REAL ORM rows (regression)
#
# The route tests above mock the crud and hand back a MagicMock, which happily
# carries any attribute name the response model asks for — that is how a
# response field with no ORM counterpart (``reporter_user_id`` / ``user_id``)
# survived green CI while every real row failed ``model_validate``: the raise
# is translated to 422 by ``handle_db_errors``, so filing a report persisted
# the row and answered 422 instead of 201. These two build the actual ORM
# classes, so they fail if a response field ever drifts from its column again.
# ---------------------------------------------------------------------------


def test_abuse_report_response_validates_a_real_orm_row() -> None:
    from farna.api.routes.library import AbuseReportResponse
    from farna.db.models.primitive_abuse_report import PrimitiveAbuseReport

    report = PrimitiveAbuseReport(
        organisation_id=_ORG_ID,
        primitive_id=uuid.uuid4(),
        rating_id=None,
        reporter_account_id=_USER_ID,
        reason="Inappropriate content here",
        status="pending",
    )
    # A row read back from the DB carries its flushed id + server-default timestamp.
    report.id = uuid.uuid4()
    report.created_at = _NOW

    validated = AbuseReportResponse.model_validate(report)

    assert validated.reporter_account_id == _USER_ID
    assert validated.status == "pending"


def test_rating_response_validates_a_real_orm_row() -> None:
    from farna.api.routes.library import RatingResponse
    from farna.db.models.primitive_rating import PrimitiveRating

    rating = PrimitiveRating(
        organisation_id=_ORG_ID,
        primitive_id=uuid.uuid4(),
        account_id=_USER_ID,
        thumbs_up=True,
        comment="Great",
    )
    rating.id = uuid.uuid4()
    rating.created_at = _NOW

    validated = RatingResponse.model_validate(rating)

    assert validated.account_id == _USER_ID
    assert validated.thumbs_up is True


# ---------------------------------------------------------------------------
# create-lifecycle-map
# ---------------------------------------------------------------------------


def _make_lifecycle_map_mock() -> MagicMock:
    lm = MagicMock()
    lm.id = uuid.uuid4()
    lm.organisation_id = _ORG_ID
    lm.name = "Imported Map"
    lm.description = None
    lm.owner_team_id = None
    lm.visibility = "org"
    lm.workspace_id = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
    lm.version = 1
    lm.content_json = {"stages": []}
    lm.archived_at = None
    lm.created_at = _NOW
    lm.updated_at = _NOW
    return lm


def test_create_lifecycle_map_returns_201(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map", name="Map Template")
    lifecycle_map = _make_lifecycle_map_mock()
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch(
            "farna.api.routes.library.materialize_map_from_primitive",
            new_callable=AsyncMock,
            return_value=lifecycle_map,
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-lifecycle-map")
    assert resp.status_code == 201, resp.text
    assert resp.json()["name"] == "Imported Map"


def test_create_lifecycle_map_wrong_type_returns_422(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="workflow")
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-lifecycle-map")
    assert resp.status_code == 422


def test_create_lifecycle_map_missing_returns_404(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=None),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/create-lifecycle-map")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def test_split_primitive_types_variants() -> None:
    from farna.api.routes.library import _split_primitive_types

    assert _split_primitive_types("workflow, agent") == ["workflow", "agent"]
    assert _split_primitive_types("workflow,agent,schema") == ["workflow", "agent", "schema"]
    assert _split_primitive_types(",  ,") is None
    assert _split_primitive_types("") is None
    assert _split_primitive_types(None) is None


def test_trust_tier_for_provenance() -> None:
    from farna.api.routes.library import _trust_tier_for

    assert _trust_tier_for("farna_control", None) == "farna_control"
    assert _trust_tier_for("registry", True) == "green"
    assert _trust_tier_for("registry", False) == "amber"
    assert _trust_tier_for("local", None) is None


def test_require_organisation_id_rejects_missing_org() -> None:
    from farna.api.routes.library import _require_organisation_id

    anon = AuthenticatedPrincipal(username="u", organisation_id=None, account_id=_USER_ID, org_role=None)
    with pytest.raises(HTTPException) as exc_info:
        _require_organisation_id(anon)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 400


def test_warn_duplicate_agent_names() -> None:
    from farna.api.routes.library import _warn_duplicate_agent_names

    bundle: dict[str, Any] = {"agents": [{"name": "A"}, {"name": "A"}, {"name": "B"}]}
    warnings: list[str] = []
    _warn_duplicate_agent_names(bundle, warnings)
    assert len(warnings) == 1
    assert "A" in warnings[0]


# ---------------------------------------------------------------------------
# Error-convention mapping (ProgrammingError→501, SQLAlchemyError→503,
# IntegrityError→409) per endpoint family
# ---------------------------------------------------------------------------

_PROGRAMMING = ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))
_INTEGRITY = IntegrityError("INSERT", {}, Exception("unique constraint"))


def _rls_patches() -> tuple[Any, Any]:
    return (
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    )


def _request(method: str, path: str, *, json_body: Any = None, params: Any = None, files: Any = None) -> Any:
    def _call(c: TestClient) -> Any:
        kwargs: dict[str, Any] = {}
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        if files is not None:
            kwargs["files"] = files
        return getattr(c, method)(path, **kwargs)

    return _call


def _assert_error_mapping(client: TestClient, patch_target: str, call: Any, cases: list[tuple[Exception, int]]) -> None:
    for exc, expected in cases:
        with ExitStack() as stack:
            if patch_target.endswith(
                (
                    "update_library_primitive",
                    "soft_delete_library_primitive",
                    "restore_library_primitive",
                    "copy_to_adapt",
                )
            ):
                stack.enter_context(
                    patch(
                        "farna.api.routes.library.get_library_primitive",
                        new_callable=AsyncMock,
                        return_value=_make_listable_primitive(),
                    )
                )
            stack.enter_context(patch(patch_target, new_callable=AsyncMock, side_effect=exc))
            if "set_rls_org" not in patch_target:
                stack.enter_context(patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock))
            if "set_rls_user_context" not in patch_target:
                stack.enter_context(patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock))
            resp = call(client)
        assert resp.status_code == expected, f"{patch_target} with {type(exc).__name__}: got {resp.status_code}"


_GET_409_501_503 = [(_INTEGRITY, 409), (_PROGRAMMING, 501), (SQLAlchemyError(), 503)]
_GET_501_503 = [(_PROGRAMMING, 501), (SQLAlchemyError(), 503)]


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_get_library_primitive_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.get_primitive",
        _request("get", f"/api/v1/libraries/{uuid.uuid4()}"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_501_503, ids=["501", "503"])
def test_list_library_primitives_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.set_rls_org",
        _request("get", "/api/v1/libraries"),
        [(exc, expected)],
    )


def test_list_library_primitives_unexpected_error_returns_500(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock, side_effect=RuntimeError),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get("/api/v1/libraries")
    assert resp.status_code == 500


def test_list_library_primitives_invalid_item_returns_500(client: TestClient) -> None:
    result = PageResult(items=[MagicMock()], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.get("/api/v1/libraries")
    assert resp.status_code == 500
    assert "out of sync" in resp.json()["detail"]


def test_build_primitive_list_response_invalid_result_returns_500() -> None:
    from farna.api.routes.library import _build_primitive_list_response

    bogus = SimpleNamespace(total="not-an-int", page="x", page_size="y", next_cursor=None, has_more=False)
    with pytest.raises(HTTPException) as exc_info:
        _build_primitive_list_response([], bogus)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 500


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_create_library_primitive_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    with_exit = patch("farna.api.routes.library.create_library_primitive", new_callable=AsyncMock, side_effect=exc)
    with (
        with_exit,
        patch("farna.api.routes.library.get_primitive_by_slug", new_callable=AsyncMock, return_value=None),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post("/api/v1/libraries", json=_create_payload())
    assert resp.status_code == expected


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_update_library_primitive_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.update_library_primitive",
        _request("patch", f"/api/v1/libraries/{uuid.uuid4()}", json_body={"name": "X"}),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_delete_library_primitive_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.soft_delete_library_primitive",
        _request("delete", f"/api/v1/libraries/{uuid.uuid4()}"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_501_503, ids=["501", "503"])
def test_restore_library_primitive_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.restore_library_primitive",
        _request("post", f"/api/v1/libraries/{uuid.uuid4()}/restore"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_copy_to_adapt_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.copy_to_adapt",
        _request("post", f"/api/v1/libraries/{uuid.uuid4()}/adapt", json_body={}),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_export_pipeline_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.get_pipeline",
        _request("post", f"/api/v1/libraries/export/{uuid.uuid4()}"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_confirm_import_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.materialize_import",
        _request("post", "/api/v1/libraries/import/confirm", json_body={"bundle_json": "{}"}),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_list_ratings_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.list_ratings_for_primitive",
        _request("get", f"/api/v1/libraries/{uuid.uuid4()}/ratings"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_rating_aggregate_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.get_rating_aggregate",
        _request("get", f"/api/v1/libraries/{uuid.uuid4()}/ratings/aggregate"),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_submit_rating_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.submit_rating",
        _request("post", f"/api/v1/libraries/{uuid.uuid4()}/ratings", json_body={"thumbs_up": True}),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_submit_abuse_report_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    _assert_error_mapping(
        client,
        "farna.api.routes.library.submit_abuse_report",
        _request("post", f"/api/v1/libraries/{uuid.uuid4()}/ratings/abuse", json_body={"reason": "x" * 20}),
        [(exc, expected)],
    )


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_create_lifecycle_map_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map")
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch(
            "farna.api.routes.library.materialize_map_from_primitive",
            new_callable=AsyncMock,
            side_effect=exc,
        ),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-lifecycle-map")
    assert resp.status_code == expected


@pytest.mark.parametrize(("exc", "expected"), _GET_409_501_503, ids=["409", "501", "503"])
def test_create_pipeline_from_template_error_mapping(client: TestClient, exc: Exception, expected: int) -> None:
    prim = _make_listable_primitive(primitive_type="pipeline_template")
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.create_pipeline", new_callable=AsyncMock, side_effect=exc),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-pipeline", json={})
    assert resp.status_code == expected


def test_submit_rating_copy_to_adapt_error_returns_403(client: TestClient) -> None:
    from farna.db.crud.rating import CopyToAdaptError

    with (
        patch(
            "farna.api.routes.library.submit_rating",
            new_callable=AsyncMock,
            side_effect=CopyToAdaptError("not allowed"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/ratings", json={"thumbs_up": True})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Bundle resolution (real _resolve_import_bundle with sub-resolvers patched)
# ---------------------------------------------------------------------------


def _full_bundle() -> dict[str, Any]:
    return {
        "pipeline": {
            "name": "Existing",
            "graph_nodes_json": [{"connector_binding": {"connector_type_id": "ct-1"}}],
        },
        "schemas": [{"name": "S1"}],
        "agents": [
            {
                "name": "AgentA",
                "connector_type_refs": [{"connector_type_id": "ct-1"}],
                "model_backend_name": "MB1",
            },
            {"name": "AgentA"},
        ],
        "model_backends": [{"name": "MB1"}],
    }


def test_resolve_import_bundle_stamps_ids_and_warnings(client: TestClient) -> None:
    import farna.api.routes.library as lib

    team = MagicMock()
    team.id = uuid.uuid4()
    team.name = "Team A"

    async def _fake_teams(session: Any, principal: Any) -> list[MagicMock]:
        return [team]

    with (
        patch(
            "farna.api.routes.library.get_existing_pipeline_names",
            new_callable=AsyncMock,
            return_value={"Existing"},
        ),
        patch(
            "farna.api.routes.library.resolve_schema",
            new_callable=AsyncMock,
            return_value={"schema_id": "s-1", "version": 1, "warning": "schema warning"},
        ),
        patch(
            "farna.api.routes.library.resolve_connector_type",
            new_callable=AsyncMock,
            return_value={"instance_id": "i-1", "warning": None},
        ),
        patch(
            "farna.api.routes.library.resolve_model_backend",
            new_callable=AsyncMock,
            return_value={"model_backend_id": "mb-1", "warning": "backend warning"},
        ),
        patch("farna.api.routes.library.get_existing_agent_names", new_callable=AsyncMock, return_value={"AgentA"}),
        patch("farna.api.routes.library._fetch_available_teams", side_effect=_fake_teams),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resolution = asyncio.run(
            lib._resolve_import_bundle(client.mock_session, _principal(), _full_bundle())  # type: ignore[attr-defined]
        )

    assert resolution.pipeline_name == "Existing"
    assert resolution.resolved_schemas == [{"schema_id": "s-1", "version": 1, "warning": "schema warning"}]
    assert resolution.resolved_connectors == [{"instance_id": "i-1", "warning": None}]
    assert resolution.resolved_model_backends == [{"model_backend_id": "mb-1", "warning": "backend warning"}]
    assert {"type": "pipeline", "original": "Existing", "suggested": "Existing (imported)"} in resolution.name_conflicts
    assert {"type": "agent", "original": "AgentA"} in [{"type": nc["type"], "original": nc["original"]} for nc in resolution.name_conflicts]
    assert "Duplicate agent name 'AgentA' found in bundle. Each agent must have a unique name." in resolution.warnings
    assert resolution.available_teams[0]["name"] == "Team A"
    assert client.mock_session.add.call_count == 0  # type: ignore[attr-defined]


def test_analyse_endpoint_with_real_resolver_returns_conflicts(client: TestClient) -> None:
    team = MagicMock()
    team.id = uuid.uuid4()
    team.name = "Team A"

    async def _fake_teams(session: Any, principal: Any) -> list[MagicMock]:
        return [team]

    with (
        patch("farna.api.routes.library.get_existing_pipeline_names", new_callable=AsyncMock, return_value=set()),
        patch(
            "farna.api.routes.library.resolve_schema",
            new_callable=AsyncMock,
            return_value={"schema_id": "s-1", "version": 1},
        ),
        patch(
            "farna.api.routes.library.resolve_connector_type",
            new_callable=AsyncMock,
            return_value={"instance_id": "i-1"},
        ),
        patch(
            "farna.api.routes.library.resolve_model_backend",
            new_callable=AsyncMock,
            return_value={"model_backend_id": "mb-1"},
        ),
        patch("farna.api.routes.library.get_existing_agent_names", new_callable=AsyncMock, return_value=set()),
        patch("farna.api.routes.library._fetch_available_teams", side_effect=_fake_teams),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/analyse", json={"bundle": _full_bundle()})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pipeline_name"] == "Existing"
    assert "Duplicate agent name 'AgentA'" in " ".join(body["warnings"])
    binding_node = json.loads(body["bundle_json"])["pipeline"]["graph_nodes_json"][0]
    assert binding_node["connector_binding"]["instance_id"] == "i-1"


def test_analyse_bundle_integrity_error_returns_409(client: TestClient) -> None:
    with patch(
        "farna.api.routes.library._resolve_import_bundle",
        new_callable=AsyncMock,
        side_effect=_INTEGRITY,
    ):
        resp = client.post("/api/v1/libraries/import/analyse", json={"bundle": {}})
    assert resp.status_code == 409


def test_analyse_bundle_missing_table_returns_501(client: TestClient) -> None:
    with patch(
        "farna.api.routes.library._resolve_import_bundle",
        new_callable=AsyncMock,
        side_effect=_PROGRAMMING,
    ):
        resp = client.post("/api/v1/libraries/import/analyse", json={"bundle": {}})
    assert resp.status_code == 501


# ---------------------------------------------------------------------------
# Remaining helper coverage
# ---------------------------------------------------------------------------


def test_read_zip_upload_rejects_oversized_content() -> None:
    from farna.api.routes.library import _MAX_UPLOAD_SIZE, _read_zip_upload

    big_file = MagicMock()
    big_file.filename = "big.zip"
    big_file.size = None
    big_file.read = AsyncMock(return_value=b"x" * (_MAX_UPLOAD_SIZE + 1))
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_read_zip_upload(big_file))
    assert exc_info.value.status_code == 413


def test_node_label_and_edge_helpers() -> None:
    from farna.api.routes.library import _convert_template_edges, _node_label

    agents: list[dict[str, Any]] = [{"name": "A1"}]
    assert _node_label({"node_type": "manual", "label": "Gate"}, agents, None) == "Gate"
    assert _node_label({"agent_index": 0}, agents, 0) == "A1"
    assert _node_label({"label": "Custom"}, agents, 0) == "Custom"
    assert _node_label({}, agents, None) == "Node"
    node_map = {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())}
    retry = {"max_attempts": 2, "backoff": 1.0, "on": ["error"]}
    edges = _convert_template_edges(
        [
            {"source": "a", "target": "b", "edge_type": "normal", "hitl_review_config": {"timeout": 1}},
            {"source_node_id": "missing", "target_node_id": "b"},
            # FAR-2927: failure policy survives conversion, and the compensation
            # target is remapped onto the materialised node id.
            {"source": "b", "target": "a", "edge_type": "normal", "retry": retry},
            {"source": "a", "target": "b", "edge_type": "normal", "on_failure_target": "b"},
            {"source": "a", "target": "b", "edge_type": "loop", "max_iterations": 4, "default_target": "a"},
        ],
        node_map,
    )
    assert edges[0]["source_node_id"] == node_map["a"]
    assert edges[0]["hitl_review_config"] == {"timeout": 1}
    assert edges[1]["edge_type"] == "normal"
    assert edges[1]["source_node_id"] == "missing"
    assert edges[2]["retry"] == retry
    assert edges[3]["on_failure_target"] == node_map["b"]
    assert edges[4]["max_iterations"] == 4
    assert edges[4]["default_target"] == node_map["a"]


def test_add_pipeline_edges_persists_failure_policy() -> None:
    """FAR-2927: the template-install edge writer persists retry and compensation."""
    from farna.api.routes.library import _add_pipeline_edges

    retry = {"max_attempts": 2, "backoff": 1.0, "on": ["stall"]}
    added: list[Any] = []

    class _Session:
        def add(self, obj: Any) -> None:
            added.append(obj)

    source, target = str(uuid.uuid4()), str(uuid.uuid4())
    _add_pipeline_edges(
        cast(Any, _Session()),
        _ORG_ID,
        SimpleNamespace(id=uuid.uuid4(), owner_team_id=None),
        [
            {"source_node_id": source, "target_node_id": target, "edge_type": "normal", "retry": retry},
            {"source_node_id": target, "target_node_id": source, "edge_type": "normal", "on_failure_target": source},
            {
                "source_node_id": source,
                "target_node_id": target,
                "edge_type": "loop",
                "max_iterations": 5,
                "default_target": source,
            },
        ],
    )

    assert len(added) == 3
    assert added[0].retry == retry
    assert added[1].on_failure_target == source
    assert added[2].max_iterations == 5
    assert added[2].default_target == source


def test_bind_helpers_stamp_resolved_ids() -> None:
    from farna.api.routes.library import _bind_connector_instances_to_graph, _bind_model_backends_to_agents

    pipeline_info: dict[str, Any] = {"graph_nodes_json": [{"connector_binding": {"connector_type_id": "ct-1"}}]}
    _bind_connector_instances_to_graph(pipeline_info, {"ct-1": "i-1"})
    assert pipeline_info["graph_nodes_json"][0]["connector_binding"]["instance_id"] == "i-1"

    bundle: dict[str, Any] = {"agents": [{"model_backend_name": "MB1"}]}
    _bind_model_backends_to_agents(bundle, {"MB1": "mb-1"})
    assert bundle["agents"][0]["model_backend_id"] == "mb-1"


# ---------------------------------------------------------------------------
# FAR-2887: create-pipeline materialisation must carry the live graph contract
# ---------------------------------------------------------------------------


def _live_field_template_content(*, triggers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    content: dict[str, Any] = {
        "agents": [],
        "graph_nodes": [
            {
                "id": "connector",
                "node_type": "connector",
                "label": "GitHub",
                "position": {"x": 0, "y": 0},
                "connector_binding": {"connector_type_id": "github", "instance_id": "inst-1", "operation": "query", "resource": "issues"},
            },
            {
                "id": "router",
                "node_type": "router",
                "label": "Route",
                "position": {"x": 100, "y": 0},
                "router_config": {"mode": "classifier", "rules": [{"guard": "ok", "target": "hitl"}]},
            },
            {
                "id": "hitl",
                "node_type": "hitl",
                "label": "Approve",
                "position": {"x": 200, "y": 0},
                "hitl_config": {"mode": "manual", "human_only": True},
            },
            {
                "id": "sandbox",
                "node_type": "sandbox_agent",
                "label": "Code",
                "position": {"x": 300, "y": 0},
                "template_id": "opencode",
                "agent_commands": ["echo hi"],
                "agent_prompt": "Do the work",
                "env_vars": {"FOO": "bar"},
                "read_only": True,
            },
        ],
        "edges": [
            {"source_node_id": "connector", "target_node_id": "router", "edge_type": "conditional", "condition_expression": "status == 'ok'"},
            {
                "source_node_id": "hitl",
                "target_node_id": "sandbox",
                "edge_type": "normal",
                "hitl_review_config": {"label": "Approve", "human_only": True},
            },
        ],
    }
    if triggers is not None:
        content["triggers"] = triggers
    return content


def _template_pipeline_mock() -> MagicMock:
    pipeline = MagicMock()
    pipeline.id = uuid.uuid4()
    pipeline.organisation_id = _ORG_ID
    pipeline.name = "Live Fields"
    pipeline.description = "From template"
    pipeline.visibility = "org"
    pipeline.owner_team_id = None
    pipeline.created_at = _NOW
    pipeline.updated_at = _NOW
    return pipeline


def _connector_resolver(instance_id: uuid.UUID | None) -> AsyncMock:
    """Stub for the shared connector-type resolver (``install`` module seam)."""
    return AsyncMock(return_value={"instance_id": str(instance_id) if instance_id else None, "instance_name": "GitHub", "warning": None})


def test_create_pipeline_from_template_preserves_live_graph_fields(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="pipeline_template", name="Live Fields")
    prim.content_json = _live_field_template_content()
    pipeline = _template_pipeline_mock()
    instance_id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.create_pipeline", new_callable=AsyncMock, return_value=pipeline),
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(instance_id)),
        patch("farna.api.routes._connector_team_gate.find_connector_team_mismatches", new_callable=AsyncMock, return_value=[]),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-pipeline", json={})

    assert resp.status_code == 201, resp.text
    nodes = pipeline.graph_nodes_json
    by_type = {node["node_type"]: node for node in nodes}
    # The portable template binding is rewritten to the LIVE shape: the type
    # name plus THIS org's instance id — the export-time id never persists.
    assert by_type["connector"]["connector_binding"]["type"] == "github"
    assert by_type["connector"]["connector_binding"]["instance_id"] == str(instance_id)
    assert "connector_type_id" not in by_type["connector"]["connector_binding"]
    # The persisted graph is USABLE: every node validates against the live model.
    for node in nodes:
        PipelineGraphNode.model_validate(node)
    # Router rule targets are node-id references. Materialisation regenerates
    # every node id, so the target must be remapped onto the materialised HITL
    # node, never left dangling at the template's pre-remap id.
    assert by_type["router"]["router_config"]["rules"][0]["target"] == by_type["hitl"]["id"]
    assert by_type["hitl"]["hitl_config"]["human_only"] is True
    assert by_type["sandbox_agent"]["template_id"] == "opencode"
    assert by_type["sandbox_agent"]["agent_commands"] == ["echo hi"]
    assert by_type["sandbox_agent"]["env_vars"] == {"FOO": "bar"}
    assert by_type["sandbox_agent"]["read_only"] is True

    edges = [call.args[0] for call in client.mock_session.add.call_args_list if call.args and isinstance(call.args[0], PipelineEdge)]  # type: ignore[attr-defined]
    conditional = next(edge for edge in edges if edge.edge_type == "conditional")
    assert conditional.condition_expression == "status == 'ok'"
    gated = next(edge for edge in edges if edge.hitl_review_config)
    assert gated.hitl_review_config == {"label": "Approve", "human_only": True}


def test_create_pipeline_from_template_refuses_an_unresolvable_connector(client: TestClient) -> None:
    """No ACTIVE instance of the bound connector type is a loud 422, not a graph."""
    prim = _make_listable_primitive(primitive_type="pipeline_template", name="Live Fields")
    prim.content_json = _live_field_template_content()

    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.create_pipeline", new_callable=AsyncMock) as create_mock,
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(None)),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-pipeline", json={})

    assert resp.status_code == 422
    assert "github" in resp.json()["detail"]
    create_mock.assert_not_awaited()


def test_create_pipeline_from_template_refuses_a_team_private_connector(client: TestClient) -> None:
    """A binding to another team's private connector is the named 409 (FAR-1515)."""
    prim = _make_listable_primitive(primitive_type="pipeline_template", name="Live Fields")
    prim.content_json = _live_field_template_content()
    pipeline = _template_pipeline_mock()
    other_team = uuid.uuid4()
    mismatch = ConnectorTeamMismatch(
        connector_id=uuid.uuid4(),
        connector_name="Team B GitHub",
        connector_owner_team_id=other_team,
        pipeline_owner_team_id=None,
        node_id="connector",
    )

    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.create_pipeline", new_callable=AsyncMock, return_value=pipeline),
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(uuid.uuid4())),
        patch("farna.api.routes._connector_team_gate.find_connector_team_mismatches", new_callable=AsyncMock, return_value=[mismatch]),
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-pipeline", json={})

    assert resp.status_code == 409
    assert "connector_team_mismatch" in resp.json()["detail"]


def test_create_pipeline_from_template_declaring_triggers_is_refused(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="pipeline_template", name="Live Fields")
    prim.content_json = _live_field_template_content(triggers=[{"trigger_type": "cron", "cron_expression": "0 * * * *"}])

    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.create_pipeline", new_callable=AsyncMock) as create_mock,
        _rls_patches()[0],
        _rls_patches()[1],
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-pipeline", json={})

    assert resp.status_code == 422
    assert "triggers" in resp.json()["detail"]
    create_mock.assert_not_awaited()


def test_convert_template_nodes_and_edges_carry_live_fields() -> None:
    from farna.api.routes.library import _convert_template_edges, _convert_template_nodes

    content = _live_field_template_content()
    node_map = {node["id"]: str(uuid.uuid4()) for node in content["graph_nodes"]}
    nodes = _convert_template_nodes(content["graph_nodes"], content["agents"], node_map)
    by_type = {node["node_type"]: node for node in nodes}
    assert by_type["connector"]["connector_binding"]["instance_id"] == "inst-1"
    assert by_type["router"]["router_config"]["mode"] == "classifier"
    assert by_type["hitl"]["hitl_config"]["human_only"] is True
    assert by_type["sandbox_agent"]["read_only"] is True

    edges = _convert_template_edges(content["edges"], node_map)
    conditional = next(edge for edge in edges if edge["edge_type"] == "conditional")
    assert conditional["condition_expression"] == "status == 'ok'"


def test_confirm_import_threads_effective_secret_use_permission(client: TestClient) -> None:
    from farna.auth.permissions import PermissionDenied

    materialized = {
        "pipeline_id": uuid.uuid4(),
        "pipeline_name": "Imported",
        "primitive_id": uuid.uuid4(),
        "agent_count": 1,
        "edge_count": 0,
        "schema_count": 0,
        "warnings": [],
    }
    allowed = AsyncMock(return_value=materialized)
    with (
        patch("farna.api.routes.library.materialize_import", allowed),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert resp.status_code == 200, resp.text
    assert allowed.await_args.kwargs["secret_use_allowed"] is True

    restricted_client, _ = _build_client(
        _principal(org_role="operator", key_grants=frozenset({"library.manage"})),
    )
    denied_grant = AsyncMock(return_value=materialized)
    with (
        patch("farna.api.routes.library.materialize_import", denied_grant),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = restricted_client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert resp.status_code == 200, resp.text
    assert denied_grant.await_args.kwargs["secret_use_allowed"] is False

    with (
        patch(
            "farna.api.routes.library.materialize_import",
            new_callable=AsyncMock,
            side_effect=PermissionDenied(permission="secret.use", required_role="operator", actual_role=None, reason="not_granted"),
        ),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        denied = client.post("/api/v1/libraries/import/confirm", json={"bundle_json": "{}"})
    assert denied.status_code == 403
    assert "secret.use" in denied.json()["detail"]


def test_create_lifecycle_map_forwards_default_workspace(client: TestClient) -> None:
    prim = _make_listable_primitive(primitive_type="lifecycle_map", name="Map Template")
    lifecycle_map = _make_lifecycle_map_mock()
    workspace_id = uuid.uuid4()
    materialize = AsyncMock(return_value=lifecycle_map)
    with (
        patch("farna.api.routes.library.get_primitive", new_callable=AsyncMock, return_value=prim),
        patch("farna.api.routes.library.ensure_default_workspace", new_callable=AsyncMock, return_value=MagicMock(id=workspace_id)),
        patch("farna.api.routes.library.materialize_map_from_primitive", new=materialize),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.post(f"/api/v1/libraries/{prim.id}/create-lifecycle-map")
    assert resp.status_code == 201, resp.text
    assert materialize.await_args.kwargs["workspace_id"] == workspace_id
