"""Unit tests for /api/v1/libraries endpoints."""

import logging
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import (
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
    yield TestClient(app)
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
        # No agent in this org resolves the slug, so the node stays unbound and
        # the editor's picker is the binding step (FAR-2872 fallback path).
        patch("farna.api.routes.library._resolve_agent_id_for_slug", new=AsyncMock(return_value=None)),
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
    conversion does not carry a declared gate through (evals and gates are not
    cloned), so the block is stripped through the shared helper and a warning is
    recorded rather than persisting an INERT declaration.
    """
    primitive_id = uuid.uuid4()
    primitive = _make_primitive(pid=primitive_id)
    primitive.content_json["graph_nodes"][0]["policy_gate"] = {
        "eval_id": str(uuid.uuid4()),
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
