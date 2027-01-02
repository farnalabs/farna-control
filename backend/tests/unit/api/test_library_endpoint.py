"""Unit tests for /api/v1/libraries endpoints."""

import logging
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.crud.base import PageResult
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


@pytest.fixture(autouse=True)
def _stub_default_workspace() -> Generator[None, None, None]:
    with patch(
        "farna.api.routes.library.ensure_default_workspace",
        new=AsyncMock(return_value=SimpleNamespace(id=uuid.UUID("00000000-0000-0000-0000-0000000000d1"))),
    ):
        yield


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    # FAR-2682: the library READ routes resolve via the any-credential
    # dependency; both credential stacks share this admin principal.
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    test_client = TestClient(app)
    # Expose the session double so a test can stub a specific SELECT result
    # (the strict mock raises on an un-stubbed query).
    test_client.mock_session = mock_session  # type: ignore[attr-defined]
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="vieweruser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )
    # FAR-2682: same viewer principal for the any-credential read stack.
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="vieweruser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="viewer",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def _make_primitive(
    *,
    pid: uuid.UUID | None = None,
    primitive_type: str = "pipeline_template",
    name: str = "PR Review Pipeline",
    tags: list[str] | None = None,
) -> MagicMock:
    p = MagicMock()
    p.id = pid or uuid.uuid4()
    p.organisation_id = _ORG_ID
    p.source = "local"
    p.primitive_type = primitive_type
    p.name = name
    p.slug = "pr-review-pipeline"
    p.description = "Automated PR review pipeline"
    p.author = "modulo"
    p.version = "1.0"
    p.tags = tags or ["pipeline_template", "code-review"]
    p.content_json = {
        "agents": [
            {
                "name": "Issue Reader",
                "description": "Reads a GitHub issue and extracts structured spec",
                "prompt_template": "Read the following issue:\n{{ input }}",
                "connector_type_refs": [{"connector_type": "github", "capabilities": ["issue_read"]}],
            },
            {
                "name": "Code Analyzer",
                "description": "Analyzes code diff for issues",
                "prompt_template": "Analyze this code:\n{{ input }}",
                "connector_type_refs": [],
            },
        ],
        "graph_nodes": [
            {
                "id": "reader-node",
                "agent_index": 0,
                "label": "Issue Reader",
                "position": {"x": 50, "y": 100},
            },
            {
                "id": "analyzer-node",
                "agent_index": 1,
                "label": "Code Analyzer",
                "position": {"x": 350, "y": 100},
            },
            {
                "id": "review-gate",
                "node_type": "manual",
                "label": "Review Gate",
                "position": {"x": 650, "y": 100},
                "output_schema_json": {"type": "object", "description": "Review decision."},
            },
        ],
        "edges": [
            {"source": "reader-node", "target": "analyzer-node", "edge_type": "normal"},
            {"source": "analyzer-node", "target": "review-gate", "edge_type": "normal"},
        ],
        "connector_type_refs": ["github"],
        "schema_refs": [],
        "category": "code-review",
    }
    p.visibility = "community"
    p.created_at = _NOW
    p.updated_at = _NOW
    p.status = None
    p.manifest_pins = None
    p.trust_header = None
    return p


def test_viewer_library_list_excludes_lifecycle_maps(viewer_client: TestClient) -> None:
    result = PageResult(items=[], total=0, page=1, page_size=20)
    with patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result) as list_mock:
        response = viewer_client.get("/api/v1/libraries")

    assert response.status_code == 200, response.text
    assert not response.json()["items"]
    assert response.json()["total"] == 0
    kwargs = list_mock.await_args.kwargs
    assert kwargs["primitive_types"]
    assert "lifecycle_map" not in kwargs["primitive_types"]


def _make_listable_primitive(
    *,
    pid: uuid.UUID | None = None,
    primitive_type: str = "workflow",
    name: str = "PR Review Workflow",
    tier: str = "native",
) -> MagicMock:
    p = _make_primitive(pid=pid, primitive_type=primitive_type, name=name)
    p.source_url = None
    p.forked_from = None
    p.checksum = None
    p.ed25519_signature = None
    p.verified = None
    p.trust_tier = None
    p.tier = tier
    p.download_count = 0
    p.average_rating = None
    p.review_count = 0
    p.owner_team_id = None
    p.account_id = _USER_ID
    p.auto_update = True
    return p


def _make_pipeline() -> MagicMock:
    p = MagicMock()
    p.id = uuid.uuid4()
    p.organisation_id = _ORG_ID
    p.name = "Pipeline from Template"
    p.description = None
    p.visibility = "org"
    p.graph_nodes_json = []
    p.max_concurrent_runs = 5
    p.queue_priority = 5
    p.lock_wait_timeout_seconds = 300
    p.node_timeout_seconds = 300
    p.run_context_defaults = {}
    p.default_autonomy_level = "manual_approval"
    p.rate_limit_config = None
    p.max_duration_seconds = None
    p.archived_at = None
    p.snapshot_count = 0
    p.created_by = _USER_ID
    p.created_at = _NOW
    p.updated_at = _NOW
    return p


# ---------------------------------------------------------------------------
# GET /api/v1/libraries — multi-type filtering
# ---------------------------------------------------------------------------


def _stub_list_call(
    *,
    primitive_type: str | None = None,
    primitive_types: str | None = None,
    source: str | None = None,
    search: str | None = None,
    client: TestClient,
    prims: list[MagicMock] | None = None,
) -> MagicMock:
    result = PageResult(
        items=prims or [_make_listable_primitive()],
        total=1,
        page=1,
        page_size=20,
    )
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result) as mock_list,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        params: dict[str, str] = {}
        if primitive_type is not None:
            params["primitive_type"] = primitive_type
        if primitive_types is not None:
            params["primitive_types"] = primitive_types
        if source is not None:
            params["source"] = source
        if search is not None:
            params["search"] = search
        resp = client.get("/api/v1/libraries", params=params)
        assert resp.status_code == 200, resp.text
        return mock_list


def test_list_libraries_parses_multi_type_query_param(client: TestClient) -> None:
    mock_list = _stub_list_call(client=client, primitive_types="workflow,agent,schema")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_types"] == ["workflow", "agent", "schema"]
    assert call_kwargs["primitive_type"] is None


def test_list_libraries_multi_type_whitespace_normalized(client: TestClient) -> None:
    mock_list = _stub_list_call(client=client, primitive_types=" workflow , agent ,, schema ")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_types"] == ["workflow", "agent", "schema"]


def test_list_libraries_separator_only_primitive_types_narrow_to_visible_types(client: TestClient) -> None:
    """A separator-only value must never clear the type filter (FAR-2200 review)."""
    # The admin fixture carries no explicit grant, so whether it retains the
    # internal lifecycle-map grant depends on the ambient dev-mode setting. Pin
    # dev mode off so this asserts the non-privileged narrowing path regardless
    # of what set FARNA_CONTROL_DEV_MODE in the same pytest process (the
    # integration conftest sets it globally when both modules share a run).
    with patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=False)):
        mock_list = _stub_list_call(client=client, primitive_types=",  ,")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] is None
    assert call_kwargs["primitive_types"]
    assert "lifecycle_map" not in call_kwargs["primitive_types"]


@pytest.mark.parametrize("raw", [",", ",,", ", ,", "  ,  "])
def test_list_libraries_separator_only_types_hide_lifecycle_maps_from_viewer(viewer_client: TestClient, raw: str) -> None:
    """Regression: separator-only primitive_types leaked lifecycle_map primitives."""
    mock_list = _stub_list_call(client=viewer_client, primitive_types=raw)

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] is None
    assert call_kwargs["primitive_types"]
    assert "lifecycle_map" not in call_kwargs["primitive_types"]


def test_list_libraries_backwards_compatible_single_primitive_type(client: TestClient) -> None:
    mock_list = _stub_list_call(client=client, primitive_type="workflow")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] == "workflow"
    assert call_kwargs["primitive_types"] is None


def test_list_libraries_singular_lifecycle_map_filter_is_hidden_for_ordinary_user(viewer_client: TestClient) -> None:
    mock_list = _stub_list_call(client=viewer_client, primitive_type="lifecycle_map")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] == "__hidden_lifecycle_map__"
    assert call_kwargs["primitive_types"] is None


def test_list_libraries_dev_mode_viewer_still_excludes_lifecycle_maps(viewer_client: TestClient) -> None:
    """Developer mode alone is not the grant: a viewer stays below the operator floor."""
    with patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=True)):
        mock_list = _stub_list_call(client=viewer_client, primitive_type="lifecycle_map")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] == "__hidden_lifecycle_map__"
    assert call_kwargs["primitive_types"] is None


def test_list_libraries_multi_type_only_lifecycle_map_is_hidden(viewer_client: TestClient) -> None:
    mock_list = _stub_list_call(client=viewer_client, primitive_types="lifecycle_map")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] == "__hidden_lifecycle_map__"
    assert call_kwargs["primitive_types"] is None


def test_list_libraries_internal_operator_keeps_requested_types(client: TestClient) -> None:
    with patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=True)):
        mock_list = _stub_list_call(client=client, primitive_types="workflow,lifecycle_map")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_types"] == ["workflow", "lifecycle_map"]
    assert call_kwargs["primitive_type"] is None


def test_list_libraries_internal_operator_singular_type_passes_through(client: TestClient) -> None:
    with patch("farna.api.routes.library.get_settings", return_value=MagicMock(dev_mode=True)):
        mock_list = _stub_list_call(client=client, primitive_type="lifecycle_map")

    assert mock_list.await_args is not None
    call_kwargs = mock_list.await_args.kwargs
    assert call_kwargs["primitive_type"] == "lifecycle_map"
    assert call_kwargs["primitive_types"] is None


def test_list_libraries_default_excludes_in_dev(client: TestClient) -> None:
    """The list endpoint defaults to the service in_dev exclusion (excluded_tiers=None)."""
    result = PageResult(items=[_make_listable_primitive()], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result) as mock_list,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get("/api/v1/libraries")
    assert resp.status_code == 200, resp.text
    assert mock_list.await_args is not None
    assert mock_list.await_args.kwargs["excluded_tiers"] is None


def test_list_libraries_include_in_dev_passes_empty_exclusions(client: TestClient) -> None:
    """?include_in_dev=true reveals In-Dev primitives in the actual response JSON."""
    in_dev = _make_listable_primitive(tier="in_dev")
    result = PageResult(items=[in_dev], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result) as mock_list,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get("/api/v1/libraries", params={"include_in_dev": "true"})
    assert resp.status_code == 200, resp.text
    assert mock_list.await_args is not None
    assert not mock_list.await_args.kwargs["excluded_tiers"]
    tiers = [item["tier"] for item in resp.json()["items"]]
    assert "in_dev" in tiers, f"Expected an in_dev primitive in the response, got tiers: {tiers}"


def test_list_libraries_include_in_dev_denied_for_viewer(viewer_client: TestClient) -> None:
    """Viewers can search the library but must NOT be able to reveal In-Dev items."""
    resp = viewer_client.get("/api/v1/libraries", params={"include_in_dev": "true"})
    assert resp.status_code == 403
    assert "library.search.in_dev" in resp.json()["detail"]


def test_list_libraries_include_in_dev_operator_reveals_in_dev(client: TestClient) -> None:
    """An operator+ principal (admin fixture) can list In-Dev library primitives."""
    in_dev = _make_listable_primitive(tier="in_dev")
    result = PageResult(items=[in_dev], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result),
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get("/api/v1/libraries", params={"include_in_dev": "true"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["tier"] == "in_dev"


def test_list_libraries_include_in_dev_false_keeps_exclusion(client: TestClient) -> None:
    """?include_in_dev=false behaves exactly like omitting the parameter."""
    result = PageResult(items=[_make_listable_primitive()], total=1, page=1, page_size=20)
    with (
        patch("farna.api.routes.library.list_primitives", new_callable=AsyncMock, return_value=result) as mock_list,
        patch("farna.api.routes.library.set_rls_org", new_callable=AsyncMock),
        patch("farna.api.routes.library.set_rls_user_context", new_callable=AsyncMock),
    ):
        resp = client.get("/api/v1/libraries", params={"include_in_dev": "false"})
    assert resp.status_code == 200, resp.text
    assert mock_list.await_args is not None
    assert mock_list.await_args.kwargs["excluded_tiers"] is None


# ---------------------------------------------------------------------------
# POST /api/v1/libraries/{id}/create-pipeline
# ---------------------------------------------------------------------------


def test_create_pipeline_from_template_returns_201(client: TestClient) -> None:
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id)
    pipeline = _make_pipeline()
    pipeline.name = "PR Review Pipeline"
    pipeline.description = "My custom PR pipeline"

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline) as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={"name": "PR Review Pipeline", "description": "My custom PR pipeline"},
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "PR Review Pipeline"
    assert body["description"] == "My custom PR pipeline"
    assert body["template_source_id"] == str(primitive_id)
    assert body["agent_count"] == 2
    assert body["edge_count"] == 2
    assert body["ready_to_run"] is True

    # Verify create_pipeline was called with correct args
    call_kwargs = create_mock.await_args.kwargs
    assert call_kwargs["org_id"] == _ORG_ID
    assert call_kwargs["account_id"] == _USER_ID
    # FAR-3746 / ADR 077 §10: the route resolves and passes an explicit workspace.
    assert isinstance(call_kwargs["workspace_id"], uuid.UUID)
    assert call_kwargs["name"] == "PR Review Pipeline"
    assert call_kwargs["description"] == "My custom PR pipeline"
    assert call_kwargs["run_context_defaults"]["library_source_id"] == str(primitive_id)
    assert call_kwargs["run_context_defaults"]["library_template_name"] == "PR Review Pipeline"


def test_create_pipeline_from_template_default_name(client: TestClient) -> None:
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, name="Release Checklist")
    pipeline = _make_pipeline()
    pipeline.name = "Release Checklist"

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 201
    assert resp.json()["name"] == "Release Checklist"


def test_create_pipeline_from_primitive_not_found(client: TestClient) -> None:
    with (
        patch("farna.api.routes.library.get_primitive", return_value=None),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{uuid.uuid4()}/create-pipeline",
            json={},
        )

    assert resp.status_code == 404


def test_create_pipeline_from_invalid_type(client: TestClient) -> None:
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="schema")

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "pipeline_template" in resp.json()["detail"]
    assert "schema" in resp.json()["detail"]


def test_create_pipeline_from_workflow_with_graph_nodes_returns_201(client: TestClient) -> None:
    """FAR-2870: a workflow primitive carrying the template graph shape installs.

    A workflow is graph-shaped but its type is not ``pipeline_template``; the
    create-pipeline path accepts it when the shared builder can consume the
    graph, so the Library's Create Pipeline action works for it.
    """
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="workflow")
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline) as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={"name": "Simplest Workflow"},
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["template_source_id"] == str(primitive_id)
    assert body["name"] == "Simplest Workflow"
    assert body["agent_count"] == 2
    assert body["edge_count"] == 2
    # The graph is converted through the shared builder: string ids become
    # UUIDs and the node label resolves from the referenced template agent.
    assert len(pipeline.graph_nodes_json) == 3
    assert any(node["label"] == "Issue Reader" for node in pipeline.graph_nodes_json)
    assert create_mock.await_args is not None
    assert create_mock.await_args.kwargs["run_context_defaults"]["library_source_id"] == str(primitive_id)


def test_create_pipeline_from_seeded_simplest_workflow_returns_201(client: TestClient) -> None:
    """FAR-2870 regression: the advertised "Simplest Workflow" works end to end.

    The seeded built-in stores its graph in the declarative workflow shape
    (``nodes`` + ``edges`` + ``entry``), not the ``pipeline_template`` shape.
    It used to be rejected with 400, leaving a new self-hoster with no
    connector-free starter; it must now create a pipeline whose graph carries
    the single agent node.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    assert primitive.primitive_type == "workflow"
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        # No agent in this org resolves the slug AND no agent primitive can be
        # materialised (the slug names nothing / the name is ambiguous), so the
        # node stays unbound and the editor's picker is the binding step
        # (FAR-2872 fallback path, FAR-2891 materialisation declined).
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library._materialise_template_agent", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive.id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "Simplest Workflow"
    assert body["template_source_id"] == str(primitive.id)
    # The single agent node is honest about its agent slot: one agent, and the
    # pipeline carries something to run.
    assert body["agent_count"] == 1
    assert body["ready_to_run"] is True
    assert len(pipeline.graph_nodes_json) == 1
    node = pipeline.graph_nodes_json[0]
    assert node["node_type"] == "agent"
    assert node["label"] == "spec-implementer"
    # Unresolved: no agent is invented, and the workflow's sibling-agent slug
    # reference survives installation, not just its display label.
    assert "agent_id" not in node
    assert node["template_agent"] == {"slug": "spec-implementer"}


def test_create_pipeline_from_seeded_simplest_workflow_binds_resolved_agent(client: TestClient) -> None:
    """FAR-2872: an unambiguous slug match binds ``agent_id`` at create time.

    When the org already holds exactly one agent for the seeded
    ``spec-implementer`` primitive, the created node is bound to it so the
    pipeline is saveable and runnable straight from the editor.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"
    resolved_agent_id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch(
            "farna.api.routes.library._resolve_agent_id_for_slug",
            new=AsyncMock(return_value=resolved_agent_id),
        ),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive.id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 201, resp.text
    node = pipeline.graph_nodes_json[0]
    assert node["agent_id"] == str(resolved_agent_id)


def test_create_pipeline_from_workflow_refuses_a_script_node_bound_to_agent_commands(
    client: TestClient,
) -> None:
    """FAR-3193: library install is a graph writer and must run the sandbox
    command overlay before persisting.

    A workflow can name an Agent by slug (``agent`` on the node) and bind it to
    a ``mode="script"`` sandbox node. The slug-sync binds an existing Agent that
    may carry ``agent_commands``; at run-snapshot time ``_apply_agent_fields``
    overlays those commands onto the script node, so the node ends up with BOTH
    commands and the shared mode check rejects it ('mutually exclusive'). The
    install must refuse that graph with the same message, after the slug bind
    so it evaluates the Agent state the run will see — not persist it and let
    the first run fail.
    """
    from types import SimpleNamespace

    from farna.api.routes.library import _build_pipeline_from_template
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config
    from farna.db.crud.pipeline_snapshot import _apply_agent_fields

    primitive = _make_primitive(primitive_type="workflow", name="Script Workflow")
    primitive.content_json = {
        "nodes": [
            {
                "id": "script-node",
                "node_type": "sandbox_agent",
                "mode": "script",
                "script_command": "bash run.sh",
                "agent": "spec-implementer",
                "label": "Script",
                "position": {"x": 0, "y": 0},
            }
        ],
        "edges": [],
        "agents": [],
    }
    pipeline = _make_pipeline()
    pipeline.name = "Script Workflow"
    agent_row = SimpleNamespace(
        id=uuid.uuid4(),
        name="Script Agent",
        agent_commands=["opencode run -- conflicting"],
        token_budget=None,
        prompt_template=None,
        model_backend_id=None,
        parameter_schema_id=None,
        schema_profile=None,
    )
    agent_result = MagicMock()
    agent_result.scalars.return_value.all.return_value = [agent_row]
    client.mock_session.execute = AsyncMock(return_value=agent_result)  # type: ignore[attr-defined]

    # RUN path: bind the Agent to the persisted node, overlay its commands, and
    # the shared mode check rejects the resulting mode conflict.
    _name, _desc, nodes, _edges, _agent_count, _edge_count = _build_pipeline_from_template(primitive, None, None)
    node = nodes[0]
    node["agent_id"] = str(agent_row.id)
    _apply_agent_fields(node, agent_row)
    with pytest.raises(ValueError, match="mutually exclusive"):
        _validate_sandbox_mode_config(node)

    # WRITE path: the install must reach the SAME verdict before persisting.
    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch(
            "farna.api.routes.library._resolve_agent_id_for_slug",
            new=AsyncMock(return_value=agent_row.id),
        ),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive.id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 422
    assert "mutually exclusive" in resp.json()["detail"]
    # FAR-3203: the node the author supplied carries only ``script_command``;
    # the conflicting ``agent_commands`` came from the bound Agent, so the
    # refusal must name that Agent — the only row they can fix.
    assert "supplied by Agent 'Script Agent'" in resp.json()["detail"]


def _one_backend_page(*, org_id: uuid.UUID, backend_id: uuid.UUID) -> PageResult:
    backend = MagicMock()
    backend.id = backend_id
    backend.name = "one-backend"
    backend.organisation_id = org_id
    backend.status = "active"
    backend.tier = "native"
    backend.credentials_ciphertext = b"ciphertext"
    backend.visibility = "org"
    backend.owner_team_id = None
    return PageResult(items=[backend], total=1, page=1, page_size=2)


def _eligible_backend_mock(*, org_id: uuid.UUID = _ORG_ID, backend_id: uuid.UUID | None = None) -> MagicMock:
    backend = MagicMock()
    backend.id = backend_id or uuid.uuid4()
    backend.name = "eligible-backend"
    backend.organisation_id = org_id
    backend.status = "active"
    backend.tier = "native"
    backend.credentials_ciphertext = b"ciphertext"
    backend.visibility = "org"
    backend.owner_team_id = None
    return backend


def test_create_pipeline_from_simplest_workflow_materialises_the_agent_in_a_fresh_org(client: TestClient) -> None:
    """FAR-2891: a fresh org with one model backend gets the agent created.

    The Simplest Workflow names ``spec-implementer`` by slug. A fresh org has
    no such agent, so the create path materialises it from the library agent
    primitive with the org's single model backend, binds it to the node, and
    the pipeline is saveable/runnable.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    assert agent_primitive.primitive_type == "agent"
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"
    backend_id = uuid.uuid4()
    created_agent = MagicMock()
    created_agent.id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        # No same-name agent exists in the fresh org.
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)) as slug_mock,
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch(
            "farna.api.routes.library.list_model_backends",
            new=AsyncMock(return_value=_one_backend_page(org_id=_ORG_ID, backend_id=backend_id)),
        ) as backends_mock,
        # A built-in primitive has no library_primitives row in the org.
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created_agent)) as create_agent_mock,
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()) as audit_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(f"/api/v1/libraries/{workflow.id}/create-pipeline", json={})

    assert resp.status_code == 201, resp.text
    node = pipeline.graph_nodes_json[0]
    assert node["agent_id"] == str(created_agent.id)
    assert node["template_agent"] == {"slug": "spec-implementer"}

    kwargs = create_agent_mock.await_args.kwargs
    assert kwargs["org_id"] == _ORG_ID
    assert kwargs["account_id"] == _USER_ID
    assert kwargs["name"] == "Spec Implementer"
    assert "SPECIFICATION" in kwargs["prompt_template"]
    assert kwargs["model_backend_id"] == backend_id
    # A built-in has no DB row, so no library FK is written (it would fail).
    assert kwargs["library_id"] is None
    # The org-scoped default: inherit the primitive's environment capability
    # list rather than inventing one.
    assert not kwargs["required_environment_capabilities"]
    assert not kwargs["retry_policy"]
    assert kwargs["token_budget"] is None
    # Every lookup is clamped to THIS organisation.
    assert slug_mock.await_args.kwargs["explicit_org_filter"] == _ORG_ID
    assert backends_mock.await_args.kwargs["org_id"] == _ORG_ID
    # Exactly one backend is used, never guessed between several.
    assert backends_mock.await_args.kwargs["page_size"] == 100
    # The side-effect creation is audited with its library provenance.
    assert audit_mock.await_args.kwargs["resource_id"] == created_agent.id
    assert audit_mock.await_args.kwargs["payload_json"] == {"source": "library_workflow", "library_slug": "spec-implementer"}


def test_create_pipeline_from_simplest_workflow_requires_a_model_backend(client: TestClient) -> None:
    """FAR-2891: zero model backends is a structured 422 naming the setup page.

    The companion agent cannot be created without a backend, so the create is
    refused BEFORE anything is written — no orphan agent, no pipeline.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    empty_backends = PageResult(items=[], total=0, page=1, page_size=2)

    with (
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.create_pipeline") as create_pipeline_mock,
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=empty_backends)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(f"/api/v1/libraries/{workflow.id}/create-pipeline", json={})

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"] == "model_backend_required"
    # Plain language naming the page that fixes it.
    assert "/admin/model-backends" in body["detail"]
    assert "model backend" in body["detail"]
    create_agent_mock.assert_not_awaited()
    create_pipeline_mock.assert_not_awaited()


def test_create_pipeline_from_simplest_workflow_asks_which_backend_when_several_exist(client: TestClient) -> None:
    """FAR-2891: several model backends is a 422 asking the operator to choose.

    The agent primitive declares no backend and there is no org "default", so
    the create refuses to guess.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    several = PageResult(
        items=[_eligible_backend_mock(), _eligible_backend_mock()],
        total=2,
        page=1,
        page_size=2,
    )

    with (
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.create_pipeline") as create_pipeline_mock,
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=several)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(f"/api/v1/libraries/{workflow.id}/create-pipeline", json={})

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"] == "model_backend_choice_required"
    # The choose path is actionable: name the count, the page that lists the
    # backends, and what the operator can do to make the choice.
    assert "2 model backends" in body["detail"]
    assert "/admin/model-backends" in body["detail"]
    assert "choose" in body["detail"].lower()
    create_agent_mock.assert_not_awaited()
    create_pipeline_mock.assert_not_awaited()


def test_create_pipeline_with_selected_backend_skips_the_multi_backend_choice_refusal(client: TestClient) -> None:
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"
    selected_id = uuid.uuid4()
    selected = MagicMock()
    selected.id = selected_id
    selected.organisation_id = _ORG_ID
    selected.status = "active"
    selected.tier = "native"
    selected.credentials_ciphertext = b"ciphertext"
    selected.visibility = "org"
    selected.owner_team_id = None
    several = PageResult(
        items=[_eligible_backend_mock(backend_id=selected_id), _eligible_backend_mock()],
        total=2,
        page=1,
        page_size=2,
    )
    created_agent = MagicMock()
    created_agent.id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=selected)) as get_backend_mock,
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=several)) as list_backends_mock,
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created_agent)) as create_agent_mock,
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{workflow.id}/create-pipeline",
            json={"model_backend_id": str(selected_id)},
        )

    assert resp.status_code == 201, resp.text
    get_backend_mock.assert_awaited()
    list_backends_mock.assert_not_awaited()
    assert create_agent_mock.await_args.kwargs["model_backend_id"] == selected_id


def test_create_pipeline_rejects_a_missing_selected_backend_as_not_found(client: TestClient) -> None:
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=None)) as get_backend_mock,
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.create_pipeline") as create_pipeline_mock,
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{workflow.id}/create-pipeline",
            json={"model_backend_id": str(uuid.uuid4())},
        )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "model_backend_not_found"
    get_backend_mock.assert_awaited()
    create_pipeline_mock.assert_not_called()
    create_agent_mock.assert_not_awaited()


def test_create_pipeline_rejects_a_team_private_backend_for_an_org_pipeline(client: TestClient) -> None:
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    selected_id = uuid.uuid4()
    selected = MagicMock()
    selected.id = selected_id
    selected.name = "team-private-backend"
    selected.organisation_id = _ORG_ID
    selected.status = "active"
    selected.tier = "native"
    selected.credentials_ciphertext = b"ciphertext"
    selected.visibility = "team"
    selected.owner_team_id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=selected)),
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.create_pipeline") as create_pipeline_mock,
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{workflow.id}/create-pipeline",
            json={"model_backend_id": str(selected_id)},
        )

    assert resp.status_code == 409, resp.text
    assert "model_backend_team_mismatch" in resp.json()["detail"]
    create_pipeline_mock.assert_not_called()
    create_agent_mock.assert_not_awaited()


def test_create_pipeline_rejects_a_team_scoped_foreign_backend(client: TestClient) -> None:
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    selected_id = uuid.uuid4()
    selected = MagicMock()
    selected.id = selected_id
    selected.organisation_id = _ORG_ID
    selected.status = "active"
    selected.tier = "native"
    selected.credentials_ciphertext = b"ciphertext"
    selected.visibility = "team"
    selected.owner_team_id = uuid.uuid4()
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        team_id=uuid.uuid4(),
    )

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=selected)) as get_backend_mock,
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.create_pipeline") as create_pipeline_mock,
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{workflow.id}/create-pipeline",
            json={"model_backend_id": str(selected_id)},
        )

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "model_backend_not_found"
    get_backend_mock.assert_awaited()
    create_pipeline_mock.assert_not_called()
    create_agent_mock.assert_not_awaited()


def test_create_pipeline_from_workflow_never_duplicates_an_ambiguous_agent_name(client: TestClient) -> None:
    """FAR-2891: an ambiguous same-name agent is never duplicated.

    Two agents already share the primitive's name. The resolution is ambiguous,
    so no agent is created and the node is left for the editor's picker.
    """
    from farna.core.library_service import _BUILTIN_BY_ID

    workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    agent_primitive = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    pipeline = _make_pipeline()
    pipeline.name = "Simplest Workflow"

    with (
        patch("farna.api.routes.library.get_primitive", return_value=workflow),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=agent_primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[MagicMock(), MagicMock()])),
        patch("farna.api.routes.library.list_model_backends") as backends_mock,
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(f"/api/v1/libraries/{workflow.id}/create-pipeline", json={})

    assert resp.status_code == 201, resp.text
    assert "agent_id" not in pipeline.graph_nodes_json[0]
    create_agent_mock.assert_not_awaited()
    # No backend is needed when nothing is materialised.
    backends_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_materialise_template_agent_copies_the_primitive_content() -> None:
    """FAR-2891: every carried field comes from the primitive, verbatim where safe."""
    from farna.api.routes.library import _materialise_template_agent

    session = AsyncMock()
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    input_schema_id = uuid.uuid4()
    output_schema_id = uuid.uuid4()
    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Spec Implementer"
    primitive.description = "Implements the spec."
    primitive.content_json = {
        "prompt_template": "Implement {{ input }}",
        "input_schema_id": str(input_schema_id),
        "output_schema_id": str(output_schema_id),
        "connector_type_refs": [
            {"connector_type": "github", "capabilities": ["read"]},
            "slack",
        ],
        "required_environment_capabilities": ["egress:github", 3],
        "retry_policy": {"max_retries": 2},
        "token_budget": 5000,
    }
    backend = MagicMock()
    backend.id = backend_id
    backend.organisation_id = org_id
    persisted = MagicMock()
    created = MagicMock()
    created.id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch(
            "farna.api.routes.library.list_model_backends",
            new=AsyncMock(return_value=_one_backend_page(org_id=org_id, backend_id=backend_id)),
        ),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=persisted)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created)) as create_agent_mock,
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()) as audit_mock,
    ):
        agent_id = await _materialise_template_agent(
            session,
            org_id=org_id,
            account_id=account_id,
            slug="spec-implementer",
        )

    assert agent_id == created.id
    kwargs = create_agent_mock.await_args.kwargs
    assert kwargs["org_id"] == org_id
    assert kwargs["account_id"] == account_id
    assert kwargs["name"] == "Spec Implementer"
    assert kwargs["prompt_template"] == "Implement {{ input }}"
    assert kwargs["description"] == "Implements the spec."
    assert kwargs["input_schema_id"] == input_schema_id
    assert kwargs["output_schema_id"] == output_schema_id
    # A bare-string connector ref is canonicalised at write time.
    assert kwargs["connector_type_refs"] == [
        {"connector_type": "github", "capabilities": ["read"]},
        {"connector_type": "slack", "capabilities": []},
    ]
    assert kwargs["required_environment_capabilities"] == ["egress:github"]
    assert kwargs["retry_policy"] == {"max_retries": 2}
    assert kwargs["token_budget"] == 5000
    assert kwargs["checks"] is None
    assert kwargs["model_backend_id"] == backend_id
    # The primitive is persisted in this org, so provenance is recorded.
    assert kwargs["library_id"] == primitive.id
    audit_kwargs = audit_mock.await_args.kwargs
    assert audit_kwargs["event_type"] == "agent_created"
    assert audit_kwargs["org_id"] == org_id
    assert audit_kwargs["resource_id"] == created.id
    assert audit_kwargs["payload_json"] == {"source": "library_workflow", "library_slug": "spec-implementer"}


@pytest.mark.asyncio
async def test_materialise_template_agent_rejects_a_primitive_without_a_prompt() -> None:
    """FAR-2891: an unusable primitive is a structured 422, never a half-built agent."""
    from farna.api.routes.library import _materialise_template_agent

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Broken Agent"
    primitive.content_json = {"prompt_template": "   "}

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
        pytest.raises(HTTPException) as excinfo,
    ):
        await _materialise_template_agent(
            AsyncMock(),
            org_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            slug="broken-agent",
        )

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    detail = excinfo.value.detail
    assert detail["error"] == "template_agent_invalid"
    assert "Broken Agent" in detail["detail"]
    create_agent_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_materialise_template_agent_pins_schema_slug_divergence() -> None:
    """A sibling schema slug is not invented without installing its schema row."""
    from farna.api.routes.library import _materialise_template_agent

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Requirements Writer"
    primitive.description = "Writes requirements."
    primitive.content_json = {
        "prompt_template": "Write requirements",
        "input_schema": "prd-input",
        "output_schema": "requirements-output",
        "checks": [{"name": "quality"}],
    }
    created = MagicMock(id=uuid.uuid4())
    org_id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch(
            "farna.api.routes.library.list_model_backends",
            new=AsyncMock(return_value=_one_backend_page(org_id=org_id, backend_id=uuid.uuid4())),
        ),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created)) as create_agent_mock,
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()),
    ):
        await _materialise_template_agent(AsyncMock(), org_id=org_id, account_id=uuid.uuid4(), slug="requirements-writer")

    kwargs = create_agent_mock.await_args.kwargs
    assert kwargs["input_schema_id"] is None
    assert kwargs["output_schema_id"] is None
    assert kwargs["checks"] == [{"name": "quality"}]


@pytest.mark.asyncio
async def test_resolve_agent_id_for_slug_requires_exactly_one_match() -> None:
    """FAR-2872: resolution binds only a single unambiguous same-name agent."""
    from farna.api.routes.library import _resolve_agent_id_for_slug

    session = AsyncMock()
    org_id = uuid.uuid4()
    primitive = MagicMock()
    primitive.name = "Spec Implementer"
    agent = MagicMock()
    agent.id = uuid.uuid4()

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)) as slug_mock,
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[agent])) as list_mock,
    ):
        resolved = await _resolve_agent_id_for_slug(session, org_id, "spec-implementer")

    assert resolved == agent.id
    # The slug lookup is hard-clamped to the caller's org, not merely RLS-scoped:
    # a BYPASSRLS session would otherwise let another org's same-slug primitive
    # resolve (defence in depth, matching install.py / upgrade.py).
    slug_mock.assert_awaited_once()
    assert slug_mock.await_args is not None
    assert slug_mock.await_args.kwargs["explicit_org_filter"] == org_id
    list_mock.assert_awaited_once()
    assert list_mock.await_args is not None
    assert list_mock.await_args.kwargs["name"] == "Spec Implementer"

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
    ):
        assert await _resolve_agent_id_for_slug(session, org_id, "spec-implementer") is None

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[agent, MagicMock()])),
    ):
        assert await _resolve_agent_id_for_slug(session, org_id, "spec-implementer") is None

    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=None)),
    ):
        assert await _resolve_agent_id_for_slug(session, org_id, "spec-implementer") is None


@pytest.mark.asyncio
async def test_create_pipeline_from_simplest_workflow_binds_a_real_agent() -> None:
    """FAR-2872: the slug resolves against a REAL seeded agent row and binds it.

    Unlike the mocked resolution tests above, this drives the REAL endpoint
    function against a REAL async SQLite session and does NOT patch
    ``_resolve_agent_id_for_slug``, ``get_primitive_by_slug`` or
    ``list_agents_by_name``. Only the workflow lookup and the pipeline CRUD are
    stubbed. The agent primitive resolves through the built-in registry
    (``spec-implementer`` -> "Spec Implementer") and the seeded ``Agent`` row
    supplies the unambiguous match, proving the whole resolution path wires
    ``agent_id`` onto the created node.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from farna.api.routes.library import (
        CreatePipelineFromTemplateRequest,
        create_pipeline_from_template_endpoint,
    )
    from farna.core.library_service import _BUILTIN_BY_ID
    from farna.db.models.agent import Agent
    from farna.db.models.base import Base
    from farna.db.models.library_primitive import LibraryPrimitive
    from farna.db.models.pipeline import Pipeline
    from farna.db.models.pipeline_edge import PipelineEdge
    from farna.db.models.workspace import Workspace

    builtin_workflow = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000071")]
    builtin_agent = _BUILTIN_BY_ID[uuid.UUID("00000000-0000-0000-0000-000000000065")]
    assert builtin_agent.primitive_type == "agent"
    assert builtin_agent.slug == "spec-implementer"

    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Pipeline.__table__,
                        PipelineEdge.__table__,
                        Agent.__table__,
                        LibraryPrimitive.__table__,
                        Workspace.__table__,
                    ],
                )
            )
        # autobegin=False matches the app DI default: the route's
        # ``async with session.begin():`` owns transaction start.
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

        seeded_agent_id = uuid.uuid4()
        async with maker() as seed_session, seed_session.begin():
            seed_session.add(
                Agent(
                    id=seeded_agent_id,
                    organisation_id=_ORG_ID,
                    name=builtin_agent.name,
                    prompt_template="Implement the specification.",
                    account_id=_USER_ID,
                )
            )

        created: list[Pipeline] = []

        async def _real_insert_pipeline(
            session: Any,
            *,
            org_id: uuid.UUID,
            name: str,
            account_id: uuid.UUID,
            **options: Any,
        ) -> Pipeline:
            pipeline = Pipeline(
                organisation_id=org_id,
                name=name,
                account_id=account_id,
                description=options.get("description"),
                visibility="org",
                run_context_defaults=options.get("run_context_defaults") or {},
                workspace_id=uuid.uuid4(),
            )
            session.add(pipeline)
            await session.flush()
            created.append(pipeline)
            return pipeline

        principal = TenantPrincipal(
            username="testuser",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role="admin",
        )

        async with maker() as session:
            with (
                patch("farna.api.routes.library.get_primitive", return_value=builtin_workflow),
                patch("farna.api.routes.library.create_pipeline", side_effect=_real_insert_pipeline),
            ):
                response = await create_pipeline_from_template_endpoint(
                    builtin_workflow.id,
                    CreatePipelineFromTemplateRequest(name="Simplest Workflow"),
                    session=session,
                    principal=principal,
                )
    finally:
        await engine.dispose()

    assert response.name == "Simplest Workflow"
    assert len(created) == 1
    node = created[0].graph_nodes_json[0]
    assert node["node_type"] == "agent"
    assert node["label"] == "spec-implementer"
    # The real resolution bound the seeded row.
    assert node["agent_id"] == str(seeded_agent_id)
    assert node["template_agent"] == {"slug": "spec-implementer"}


def test_create_pipeline_from_workflow_with_non_list_edges_rejects(client: TestClient) -> None:
    """A present-but-non-list ``edges`` is a 400, not silently dropped."""
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="workflow")
    primitive.content_json = {
        "nodes": [{"id": "spec-implementer", "agent": "spec-implementer"}],
        "edges": "not-a-list",
        "entry": "spec-implementer",
    }

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline") as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "edges" in resp.json()["detail"]
    create_mock.assert_not_called()


def test_create_pipeline_from_template_with_non_list_graph_nodes_rejects(client: TestClient) -> None:
    """A malformed ``graph_nodes`` on a pipeline_template is a 400, not an empty install."""
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="pipeline_template")
    primitive.content_json = {
        "agents": [],
        "graph_nodes": {"not": "a list"},
        "edges": [],
    }

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline") as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "graph_nodes" in resp.json()["detail"]
    create_mock.assert_not_called()


def test_create_pipeline_from_template_with_non_list_edges_rejects(client: TestClient) -> None:
    """A malformed ``edges`` on a pipeline_template is a 400, not a silent drop."""
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="pipeline_template")
    primitive.content_json = {
        "agents": [],
        "graph_nodes": [{"id": "only-node", "node_type": "manual", "label": "Only", "output_schema_json": {"type": "object"}}],
        "edges": 42,
    }

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline") as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "edges" in resp.json()["detail"]
    create_mock.assert_not_called()


def test_create_pipeline_from_workflow_without_graph_rejects(client: TestClient) -> None:
    """A workflow with no usable graph still rejects with 400, never a 500."""
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="workflow")
    primitive.content_json = {"entry": "spec-implementer", "edges": []}

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline") as create_mock,
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "usable graph" in resp.json()["detail"]
    create_mock.assert_not_called()


def test_create_pipeline_from_workflow_with_dangling_edge_rejects(client: TestClient) -> None:
    """A workflow edge pointing outside the declared nodes is a 400, not a 500."""
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id, primitive_type="workflow")
    primitive.content_json = {
        "nodes": [{"id": "spec-implementer", "agent": "spec-implementer"}],
        "edges": [{"source": "spec-implementer", "target": "missing-node"}],
        "entry": "spec-implementer",
    }

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 400
    assert "edge" in resp.json()["detail"]


def test_create_pipeline_from_template_strips_declared_policy_gate(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """FAR-1666: a library template declaring a policy_gate block installs with the block stripped.

    The create-pipeline path persists ``graph_nodes_json`` directly and the node
    conversion does not carry a declared gate through (checks and gates are not
    cloned), so the block is stripped through the shared helper and a warning is
    recorded rather than persisting an INERT declaration.
    """
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id)
    primitive.content_json["graph_nodes"][0]["policy_gate"] = {
        "check_id": str(uuid.uuid4()),
        "action": "block",
    }
    pipeline = _make_pipeline()

    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch("farna.api.routes.library.create_pipeline", return_value=pipeline),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
        caplog.at_level(logging.WARNING, logger="farna.api.routes.library"),
    ):
        resp = client.post(
            f"/api/v1/libraries/{primitive_id}/create-pipeline",
            json={},
        )

    assert resp.status_code == 201
    assert all("policy_gate" not in node for node in pipeline.graph_nodes_json)
    assert "policy_gate declaration(s) stripped when installing pipeline template" in caplog.text


def test_create_pipeline_denied_agent_create_creates_no_agent(client: TestClient) -> None:
    """FAR-2891 review: ``pipeline.create`` alone must not create an agent.

    A scoped key holding ``pipeline.create`` but not ``agent.create`` must be
    refused before anything is materialised, so the agent authorization
    boundary cannot be bypassed through the create-pipeline path.
    """
    from farna.api.main import app as _app
    from farna.auth.dependencies import get_current_tenant_user

    scoped_principal = TenantPrincipal(
        username="scoped-key",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        key_grants=frozenset({"pipeline.create"}),
    )
    _app.dependency_overrides[get_current_tenant_user] = lambda: scoped_principal
    try:
        with (
            patch("farna.api.dependencies.resolve_authz_enforce", new=AsyncMock(return_value=True)),
            patch("farna.api.routes.library.get_primitive", new=AsyncMock()) as get_primitive_mock,
            patch("farna.api.routes.library.create_pipeline", new=AsyncMock()) as create_pipeline_mock,
            patch("farna.api.routes.library.create_agent", new=AsyncMock()) as create_agent_mock,
            patch("farna.api.routes.library.set_rls_org"),
            patch("farna.api.routes.library.set_rls_user_context"),
        ):
            resp = client.post(f"/api/v1/libraries/{uuid.uuid4()}/create-pipeline", json={})
    finally:
        _app.dependency_overrides.pop(get_current_tenant_user, None)

    assert resp.status_code == 403, resp.text
    assert "agent.create" in resp.text
    create_agent_mock.assert_not_awaited()
    create_pipeline_mock.assert_not_awaited()
    get_primitive_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_honours_a_declared_backend() -> None:
    """An org-local primitive's declared backend is used without a 422 guess."""
    from farna.api.routes.library import _select_template_agent_model_backend

    org_id = uuid.uuid4()
    declared = MagicMock()
    declared.id = uuid.uuid4()
    declared.name = "declared-backend"
    declared.organisation_id = org_id
    declared.status = "active"
    declared.tier = "native"
    declared.credentials_ciphertext = b"ciphertext"
    declared.visibility = "org"
    declared.owner_team_id = None

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=declared)),
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock()) as list_mock,
    ):
        chosen = await _select_template_agent_model_backend(AsyncMock(), org_id=org_id, primitive_name="Spec Implementer", declared_model_backend_id=declared.id)

    assert chosen == declared.id
    list_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_ignores_ineligible_backends_when_counting() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    eligible = _eligible_backend_mock()
    inactive = _eligible_backend_mock()
    inactive.status = "disabled"
    page = PageResult(items=[inactive, eligible], total=2, page=1, page_size=100)
    with patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=page)):
        chosen = await _select_template_agent_model_backend(AsyncMock(), org_id=_ORG_ID, primitive_name="Spec Implementer")

    assert chosen == eligible.id


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_follows_pages_until_two_suitable_exist() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    first = _eligible_backend_mock()
    second = _eligible_backend_mock()
    page1 = PageResult(items=[first], total=2, page=1, page_size=1, has_more=True)
    page2 = PageResult(items=[second], total=2, page=2, page_size=1, has_more=False)
    with patch("farna.api.routes.library.list_model_backends", new=AsyncMock(side_effect=[page1, page2])), pytest.raises(HTTPException) as excinfo:
        await _select_template_agent_model_backend(AsyncMock(), org_id=_ORG_ID, primitive_name="Spec Implementer")

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["error"] == "model_backend_choice_required"


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_falls_back_when_declared_backend_is_missing() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    empty = PageResult(items=[], total=0, page=1, page_size=2)
    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=empty)),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _select_template_agent_model_backend(AsyncMock(), org_id=_ORG_ID, primitive_name="Spec Implementer", declared_model_backend_id=_ORG_ID)

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["error"] == "model_backend_required"


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_refuses_an_inactive_single_backend() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    backend_id = uuid.uuid4()
    inactive = MagicMock()
    inactive.id = backend_id
    inactive.name = "inactive-backend"
    inactive.organisation_id = _ORG_ID
    inactive.status = "disabled"
    inactive.tier = "native"
    inactive.credentials_ciphertext = b"ciphertext"
    inactive.visibility = "org"
    inactive.owner_team_id = None
    page = PageResult(items=[inactive], total=1, page=1, page_size=2)
    with (
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=page)),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _select_template_agent_model_backend(AsyncMock(), org_id=_ORG_ID, primitive_name="Spec Implementer")

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["error"] == "model_backend_inactive"


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_refuses_a_team_private_single_backend() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    team_backend = MagicMock()
    team_backend.id = uuid.uuid4()
    team_backend.name = "team-backend"
    team_backend.organisation_id = _ORG_ID
    team_backend.status = "active"
    team_backend.tier = "native"
    team_backend.credentials_ciphertext = b"ciphertext"
    team_backend.visibility = "team"
    team_backend.owner_team_id = uuid.uuid4()
    page = PageResult(items=[team_backend], total=1, page=1, page_size=2)
    with (
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=page)),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _select_template_agent_model_backend(AsyncMock(), org_id=_ORG_ID, primitive_name="Spec Implementer", enforce_pipeline_team=True)

    assert excinfo.value.status_code == 409
    assert "model_backend_team_mismatch" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_rejects_an_unusable_preferred_backend() -> None:
    from farna.api.routes.library import _select_template_agent_model_backend

    preferred = MagicMock()
    preferred.id = uuid.uuid4()
    preferred.organisation_id = _ORG_ID
    preferred.status = "inactive"
    preferred.tier = "native"
    preferred.credentials_ciphertext = b"ciphertext"

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=preferred)),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _select_template_agent_model_backend(
            AsyncMock(),
            org_id=_ORG_ID,
            primitive_name="Spec Implementer",
            preferred_model_backend_id=preferred.id,
        )

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["error"] == "model_backend_inactive"


@pytest.mark.asyncio
async def test_select_template_agent_model_backend_ignores_unusable_declared_backend() -> None:
    """A declared backend from another org / in_dev tier falls back to the count."""
    from farna.api.routes.library import _select_template_agent_model_backend

    declared = MagicMock()
    declared.organisation_id = uuid.uuid4()
    declared.tier = "native"
    org_id = uuid.uuid4()
    several = PageResult(items=[_eligible_backend_mock(org_id=org_id), _eligible_backend_mock(org_id=org_id)], total=2, page=1, page_size=2)

    with (
        patch("farna.api.routes.library.get_model_backend", new=AsyncMock(return_value=declared)),
        patch("farna.api.routes.library.list_model_backends", new=AsyncMock(return_value=several)),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _select_template_agent_model_backend(AsyncMock(), org_id=org_id, primitive_name="Spec Implementer", declared_model_backend_id=declared.id)

    assert excinfo.value.status_code == 422
    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["error"] == "model_backend_choice_required"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (uuid.uuid4(), "same"),
        ("00000000-0000-0000-0000-0000000000aa", "parsed"),
        ("not-a-uuid", None),
        (None, None),
        (123, None),
    ],
)
def test_template_agent_declared_backend_parses_only_a_uuid(value: Any, expected: Any) -> None:
    """Only a UUID (or UUID string) declared backend is returned."""
    from farna.api.routes.library import _template_agent_declared_backend

    result = _template_agent_declared_backend(value)
    if expected == "same":
        assert result == value
    elif expected == "parsed":
        assert result == uuid.UUID(value)
    else:
        assert result is None


@pytest.mark.asyncio
async def test_materialise_template_agent_requires_secret_use_for_secret_refs() -> None:
    from farna.api.routes.library import _materialise_template_agent
    from farna.auth.permissions import PermissionDenied

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Secret Template Agent"
    primitive.description = ""
    primitive.content_json = {
        "prompt_template": "Prompt",
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "draft",
        "secret_refs": [{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY"}],
    }
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library._select_template_agent_model_backend", new=AsyncMock(return_value=uuid.uuid4())),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))) as create_agent_mock,
        patch("farna.api.routes.library.ensure_imported_agent_slug", new=AsyncMock(return_value="secret-template-agent")),
        patch(
            "farna.api.routes.library.materialize_agent_version",
            new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), version_no=1, source="library", status="draft")),
        ),
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()),
    ):
        with pytest.raises(PermissionDenied, match=r"secret\.use"):
            await _materialise_template_agent(AsyncMock(), org_id=org_id, account_id=account_id, slug="secret-agent")
        create_agent_mock.assert_not_awaited()
        created = await _materialise_template_agent(
            AsyncMock(),
            org_id=org_id,
            account_id=account_id,
            slug="secret-agent",
            secret_use_allowed=True,
        )
    assert created is not None
    create_agent_mock.assert_awaited_once()


def test_create_pipeline_from_template_permission_denied_is_403(client: TestClient) -> None:
    from farna.auth.permissions import PermissionDenied

    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id)
    with (
        patch("farna.api.routes.library.get_primitive", return_value=primitive),
        patch(
            "farna.api.routes.library._bind_template_agent_slugs",
            new=AsyncMock(side_effect=PermissionDenied(permission="secret.use", required_role="operator", actual_role=None, reason="not_granted")),
        ),
        patch("farna.api.routes.library.set_rls_org"),
        patch("farna.api.routes.library.set_rls_user_context"),
    ):
        resp = client.post(f"/api/v1/libraries/{primitive_id}/create-pipeline", json={})
    assert resp.status_code == 403
    assert "secret.use" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_materialise_template_agent_preserves_versioned_fields_and_children() -> None:
    from farna.api.routes.library import _materialise_template_agent

    session = AsyncMock()
    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Harness Template Agent"
    primitive.description = "A versioned harness agent."
    primitive.content_json = {
        "prompt_template": "Review {{ input }}",
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "draft",
        "harness": "opencodev1",
        "model_class": "builder",
        "agent_commands": ["opencode run --model {{ model }}"],
        "schema_profile": "verbatim",
        "required_environment_capabilities": ["harness:opencodev1"],
        "snippets": [{"slug": "template-role", "kind": "role", "version": 1, "body": "Role.\n"}],
        "snippet_refs": [{"slug": "template-role", "version": 1, "mode": "include", "target_key": "template-role", "ordinal": 0}],
        "files": [{"path": "skill/template/SKILL.md", "mode": "include", "content": "Skill.\n"}],
        "mcp_servers": [],
        "secret_refs": [],
    }
    created = SimpleNamespace(
        id=uuid.uuid4(),
        name=primitive.name,
        prompt_template="Review {{ input }}",
        agent_commands=["opencode run --model {{ model }}"],
        kind="harness",
        current_version_id=None,
        slug=None,
        required_environment_capabilities=["harness:opencodev1"],
        schema_profile="verbatim",
        parameter_schema_id=None,
        input_schema_id=None,
        input_schema_version="latest",
        output_schema_id=None,
        output_schema_version="latest",
        model_backend_id=uuid.uuid4(),
        token_budget=None,
    )
    backend = MagicMock(id=created.model_backend_id, organisation_id=uuid.uuid4(), tier="standard")
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library._select_template_agent_model_backend", new=AsyncMock(return_value=backend.id)),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created)) as create_agent_mock,
        patch(
            "farna.api.routes.library.materialize_agent_version",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=uuid.uuid4(),
                    version_no=1,
                    source="library",
                    status="draft",
                )
            ),
        ) as materialize_mock,
        patch("farna.api.routes.library.ensure_imported_agent_slug", new=AsyncMock(return_value="harness-template-agent")),
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()) as audit_mock,
    ):
        agent_id = await _materialise_template_agent(
            session,
            org_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            slug="harness-template-agent",
            secret_use_allowed=True,
        )
    assert agent_id == created.id
    create_kwargs = create_agent_mock.await_args.kwargs
    assert create_kwargs["kind"] == "harness"
    assert create_kwargs["agent_commands"] == ["opencode run --model {{ model }}"]
    assert create_kwargs["schema_profile"] == "verbatim"
    materialize_kwargs = materialize_mock.await_args.kwargs
    assert materialize_kwargs["ad"]["agent_version"] == 1
    assert materialize_kwargs["ad"]["snippet_refs"][0]["slug"] == "template-role"
    assert materialize_kwargs["ad"]["files"][0]["path"] == "skill/template/SKILL.md"
    assert materialize_kwargs["secret_use_allowed"] is True
    audit_payload = audit_mock.await_args.kwargs["payload_json"]
    assert audit_payload["agent_version_id"] == str(materialize_mock.return_value.id)
    assert audit_payload["agent_version"] == 1
    assert audit_payload["agent_version_source"] == "library"
    assert audit_payload["agent_version_status"] == "draft"


@pytest.mark.asyncio
async def test_materialise_template_agent_rejects_unsupported_kind() -> None:
    from farna.api.routes.library import _materialise_template_agent

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Bad Kind Agent"
    primitive.content_json = {"kind": "bogus", "prompt_template": "Prompt"}
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _materialise_template_agent(AsyncMock(), org_id=uuid.uuid4(), account_id=uuid.uuid4(), slug="bad-kind")
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["error"] == "template_agent_invalid"


@pytest.mark.asyncio
async def test_materialise_template_agent_maps_version_validation_error_to_422() -> None:
    from farna.api.routes.library import _materialise_template_agent

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Invalid Version Agent"
    primitive.content_json = {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_status": "draft",
        "prompt_template": "Prompt",
    }
    created = SimpleNamespace(
        id=uuid.uuid4(),
        name=primitive.name,
        prompt_template="Prompt",
        current_version_id=None,
        input_schema_id=None,
        input_schema_version="latest",
        output_schema_id=None,
        output_schema_version="latest",
        parameter_schema_id=None,
        agent_commands=None,
        required_environment_capabilities=[],
        schema_profile=None,
        token_budget=None,
        model_backend_id=uuid.uuid4(),
    )
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library._select_template_agent_model_backend", new=AsyncMock(return_value=created.model_backend_id)),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created)),
        patch("farna.api.routes.library.ensure_imported_agent_slug", new=AsyncMock()),
        patch("farna.api.routes.library.materialize_agent_version", new=AsyncMock(side_effect=ValueError("bad composition"))),
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _materialise_template_agent(
            AsyncMock(),
            org_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            slug="invalid-version",
            secret_use_allowed=True,
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["error"] == "template_agent_invalid"
    assert "bad composition" in excinfo.value.detail["detail"]


@pytest.mark.asyncio
async def test_materialise_template_agent_maps_invalid_version_schema_and_commands_to_422() -> None:
    from farna.api.routes.library import _materialise_template_agent

    cases = [
        ({"prompt_template": "Prompt", "agent_version": "one"}, "invalid agent_version"),
        ({"prompt_template": "Prompt", "schema_profile": "bogus"}, "invalid schema_profile"),
        (
            {"prompt_template": "Prompt", "agent_commands": ["git+https://github.com/org/repo#path/file.md"]},
            "content",
        ),
    ]
    for content, expected_detail in cases:
        primitive = MagicMock()
        primitive.id = uuid.uuid4()
        primitive.name = "Invalid Template Agent"
        primitive.content_json = content
        with (
            patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
            patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
            pytest.raises(HTTPException) as excinfo,
        ):
            await _materialise_template_agent(
                AsyncMock(),
                org_id=uuid.uuid4(),
                account_id=uuid.uuid4(),
                slug="invalid-template-agent",
            )
        assert excinfo.value.status_code == 422
        assert excinfo.value.detail["error"] == "template_agent_invalid"
        assert expected_detail in excinfo.value.detail["detail"]


@pytest.mark.asyncio
async def test_materialise_template_agent_rejects_versioned_content_without_agent_version() -> None:
    from farna.api.routes.library import _materialise_template_agent

    primitive = MagicMock()
    primitive.id = uuid.uuid4()
    primitive.name = "Missing Version Agent"
    primitive.content_json = {
        "kind": "harness",
        "prompt_template": "Prompt",
        "snippets": [{"slug": "role-x", "kind": "role", "version": 1, "body": "Role.\n"}],
    }
    created = SimpleNamespace(
        id=uuid.uuid4(),
        name=primitive.name,
        prompt_template="Prompt",
        current_version_id=None,
        input_schema_id=None,
        input_schema_version="latest",
        output_schema_id=None,
        output_schema_version="latest",
        parameter_schema_id=None,
        agent_commands=None,
        required_environment_capabilities=[],
        schema_profile=None,
        token_budget=None,
        model_backend_id=uuid.uuid4(),
        kind="harness",
        slug=None,
    )
    with (
        patch("farna.api.routes.library.get_primitive_by_slug", new=AsyncMock(return_value=primitive)),
        patch("farna.api.routes.library.list_agents_by_name", new=AsyncMock(return_value=[])),
        patch("farna.api.routes.library._select_template_agent_model_backend", new=AsyncMock(return_value=created.model_backend_id)),
        patch("farna.api.routes.library.get_library_primitive", new=AsyncMock(return_value=None)),
        patch("farna.api.routes.library.create_agent", new=AsyncMock(return_value=created)),
        patch("farna.api.routes.library.ensure_imported_agent_slug", new=AsyncMock(return_value="missing-version-agent")),
        patch("farna.api.routes.library.materialize_agent_version", new=AsyncMock(side_effect=ValueError("without a positive agent_version"))),
        patch("farna.api.routes.library.append_audit_event", new=AsyncMock()),
        pytest.raises(HTTPException) as excinfo,
    ):
        await _materialise_template_agent(
            AsyncMock(),
            org_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            slug="missing-version-agent",
            secret_use_allowed=True,
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["error"] == "template_agent_invalid"
