"""Unit tests for /api/v1/templates and /api/v1/pipelines/from-template endpoints."""

import logging
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.pipelines import PipelineGraphNode
from farna.auth.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.team_visibility import ConnectorTeamMismatch
from farna.db.models.pipeline_edge import PipelineEdge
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


def _make_template_primitive(**overrides: object) -> MagicMock:
    p = MagicMock()
    defaults = {
        "id": uuid.uuid4(),
        "name": "Test Template",
        "description": "A test pipeline template",
        "category": "code-review",
        "tags": ["pipeline_template", "test"],
        "primitive_type": "pipeline_template",
        "content_json": {
            "agents": [
                {
                    "name": "Agent One",
                    "description": "First agent",
                    "prompt_template": "Do something",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                }
            ],
            "graph_nodes": [
                {
                    "id": "node-1",
                    "node_type": "agent",
                    "agent_index": 0,
                    "label": "Agent One",
                    "position": {"x": 100, "y": 100},
                }
            ],
            "edges": [],
            "connector_type_refs": [],
            "schema_refs": [],
            "category": "code-review",
        },
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    defaults.update(overrides)
    for k, v in defaults.items():
        setattr(p, k, v)
    return p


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
    # FAR-2682: the template LIST is a pipeline read resolved via the
    # any-credential dependency; both credential stacks share this principal.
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
    test_client.mock_session = mock_session  # type: ignore[attr-defined]
    yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def _set_tenant_principal(role: str, *, via_api_key: bool = False) -> None:
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="tenantuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
        via_api_key=via_api_key,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/templates
# ---------------------------------------------------------------------------


def test_list_templates_returns_200(client: TestClient) -> None:
    template_prim = _make_template_primitive()
    page_result = MagicMock()
    page_result.items = [template_prim]
    page_result.total = 1
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates")

    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["name"] == "Test Template"
    assert item["agent_count"] == 1
    mock_list.assert_awaited_once()


def test_list_templates_with_category_filter(client: TestClient) -> None:
    template_prim = _make_template_primitive(category="release")
    page_result = MagicMock()
    page_result.items = [template_prim]
    page_result.total = 1
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates?category=release")

    assert resp.status_code == 200
    data = resp.json()
    assert data["items"][0]["category"] == "release"
    mock_list.assert_awaited_once()


def test_list_templates_search(client: TestClient) -> None:
    template_prim = _make_template_primitive(name="PR Review")
    page_result = MagicMock()
    page_result.items = [template_prim]
    page_result.total = 1
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates?search=PR")

    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 1
    mock_list.assert_awaited_once()


def test_list_templates_empty(client: TestClient) -> None:
    page_result = MagicMock()
    page_result.items = []
    page_result.total = 0
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates")

    assert resp.status_code == 200
    assert resp.json()["total"] == 0


def test_list_templates_requires_auth(unauth_client: TestClient) -> None:
    resp = unauth_client.get("/api/v1/templates")
    assert resp.status_code in {403, 401}


def test_list_templates_scopes_to_caller_org_for_a_jwt(client: TestClient) -> None:
    """FAR-2684: a browser JWT's org is threaded into the CRUD query."""
    _set_tenant_principal("viewer", via_api_key=False)
    page_result = MagicMock()
    page_result.items = []
    page_result.total = 0
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates")

    assert resp.status_code == 200
    mock_list.assert_awaited_once()
    assert mock_list.await_args is not None
    assert mock_list.await_args.kwargs["org_id"] == _ORG_ID


def test_list_templates_scopes_to_caller_org_for_an_org_api_key(client: TestClient) -> None:
    """FAR-2684: an org API-key principal's org is threaded into the CRUD query."""
    _set_tenant_principal("operator", via_api_key=True)
    page_result = MagicMock()
    page_result.items = []
    page_result.total = 0
    page_result.page = 1
    page_result.page_size = 20

    with patch("farna.api.routes.templates.list_templates", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = page_result
        resp = client.get("/api/v1/templates")

    assert resp.status_code == 200
    mock_list.assert_awaited_once()
    assert mock_list.await_args is not None
    assert mock_list.await_args.kwargs["org_id"] == _ORG_ID


# ---------------------------------------------------------------------------
# POST /api/v1/pipelines/from-template/{id}
# ---------------------------------------------------------------------------


def test_create_from_template_returns_201(client: TestClient) -> None:
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(
        id=template_id,
        name="PR Review Pipeline",
        description="Review PRs automatically",
        content_json={
            "agents": [
                {
                    "name": "Issue Reader",
                    "description": "Reads a GitHub issue",
                    "prompt_template": "Read: {{ input }}",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                }
            ],
            "graph_nodes": [
                {
                    "id": "node-1",
                    "node_type": "agent",
                    "agent_index": 0,
                    "label": "Issue Reader",
                    "position": {"x": 100, "y": 100},
                }
            ],
            "edges": [],
            "connector_type_refs": [],
            "schema_refs": [],
            "category": "code-review",
        },
    )

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "PR Review Pipeline (from template)"
    mock_pipeline.rate_limit_config = None
    mock_pipeline.max_duration_seconds = None
    mock_pipeline.archived_at = None
    mock_pipeline.snapshot_count = 0

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get,
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
    ):
        mock_get.return_value = template_prim
        mock_create.return_value = mock_pipeline

        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 201
    data = resp.json()
    assert data["pipeline_id"] == str(mock_pipeline.id)
    assert data["pipeline_name"] == mock_pipeline.name
    assert data["agent_count"] == 1
    assert data["edge_count"] == 0
    mock_get.assert_awaited_once()
    # FAR-2928: the lookup is clamped to the caller's organisation so a
    # template is never materialised from another org by RLS alone.
    assert mock_get.await_args is not None
    assert mock_get.await_args.kwargs["org_id"] == _ORG_ID
    mock_create.assert_awaited_once()
    # FAR-3746 / ADR 077 §10: the route resolves and passes an explicit workspace.
    assert isinstance(mock_create.await_args.kwargs["workspace_id"], uuid.UUID)


def test_create_from_template_not_found(client: TestClient) -> None:
    template_id = uuid.uuid4()

    with patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = None
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 404


def test_create_from_template_with_hitl_review(client: TestClient) -> None:
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(
        id=template_id,
        content_json={
            "agents": [
                {
                    "name": "Agent A",
                    "description": "First",
                    "prompt_template": "Do A",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                },
                {
                    "name": "Agent B",
                    "description": "Second",
                    "prompt_template": "Do B",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                },
            ],
            "graph_nodes": [
                {"id": "n1", "node_type": "agent", "agent_index": 0, "label": "A", "position": {"x": 0, "y": 0}},
                {
                    "id": "n2",
                    "node_type": "manual",
                    "label": "Gate",
                    "position": {"x": 200, "y": 0},
                    "output_schema_json": {"type": "object", "description": "Gate decision."},
                },
                {"id": "n3", "node_type": "agent", "agent_index": 1, "label": "B", "position": {"x": 400, "y": 0}},
            ],
            "edges": [
                {"source_node_id": "n1", "target_node_id": "n2", "edge_type": "normal"},
                {
                    "source_node_id": "n2",
                    "target_node_id": "n3",
                    "edge_type": "normal",
                    "hitl_review_config": {
                        "label": "Approve",
                        "description": "Review before proceeding",
                        "claim_expiry_minutes": 60,
                        "human_only": False,
                    },
                },
            ],
            "connector_type_refs": [],
            "schema_refs": [],
            "category": "code-review",
        },
    )

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"
    mock_pipeline.rate_limit_config = None
    mock_pipeline.max_duration_seconds = None
    mock_pipeline.archived_at = None
    mock_pipeline.snapshot_count = 0

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get,
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
    ):
        mock_get.return_value = template_prim
        mock_create.return_value = mock_pipeline

        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 201
    data = resp.json()
    assert data["agent_count"] == 2
    assert data["edge_count"] == 2


def test_create_from_template_with_schemaless_manual_node_returns_422(client: TestClient) -> None:
    """FAR-889: a manual node with no output schema is rejected at write time.

    Exercises the full round trip (write-path guard -> HTTP 422) through the
    from-template endpoint, which previously only had coverage for the
    schema-carrying happy path.
    """
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(
        id=template_id,
        content_json={
            "agents": [
                {
                    "name": "Agent A",
                    "description": "First",
                    "prompt_template": "Do A",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                }
            ],
            "graph_nodes": [
                {"id": "n1", "node_type": "agent", "agent_index": 0, "label": "A", "position": {"x": 0, "y": 0}},
                {"id": "n2", "node_type": "manual", "label": "Gate", "position": {"x": 200, "y": 0}},
            ],
            "edges": [{"source_node_id": "n1", "target_node_id": "n2", "edge_type": "normal"}],
            "connector_type_refs": [],
            "schema_refs": [],
            "category": "code-review",
        },
    )

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get,
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
    ):
        mock_get.return_value = template_prim
        mock_create.return_value = mock_pipeline

        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 422
    assert "requires an output schema" in resp.json()["detail"]


def test_create_from_template_with_declared_policy_gate_strips_and_warns(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """FAR-1666: a template declaring a policy_gate block installs with the block stripped.

    The from-template path persists ``graph_nodes_json`` directly and cannot
    translate a declared gate into a PolicyGate row (checks and gates are not
    cloned), so the block is stripped through the shared helper and a warning is
    recorded rather than persisting an INERT declaration.
    """
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(
        id=template_id,
        content_json={
            "agents": [
                {
                    "name": "Agent A",
                    "description": "First",
                    "prompt_template": "Do A",
                    "connector_type_refs": [],
                    "required_environment_capabilities": [],
                }
            ],
            "graph_nodes": [
                {
                    "id": "n1",
                    "node_type": "agent",
                    "agent_index": 0,
                    "label": "A",
                    "position": {"x": 0, "y": 0},
                    "policy_gate": {"check_id": str(uuid.uuid4()), "action": "block"},
                }
            ],
            "edges": [],
            "connector_type_refs": [],
            "schema_refs": [],
            "category": "code-review",
        },
    )

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get,
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
        caplog.at_level(logging.WARNING, logger="farna.api.routes.templates"),
    ):
        mock_get.return_value = template_prim
        mock_create.return_value = mock_pipeline

        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 201
    assert all("policy_gate" not in node for node in mock_pipeline.graph_nodes_json)
    assert "policy_gate declaration(s) stripped when creating a pipeline from template" in caplog.text


def test_create_from_template_unexpected_error_returns_500(client: TestClient) -> None:
    """The catch-all arm maps an unexpected writer failure to the shared 500.

    The specific arms above map IntegrityError / ProgrammingError /
    ManualNodeOutputSchemaError and re-raise HTTPException; this pins the
    generic ``except Exception`` arm so an unexpected failure inside the
    writer surfaces as ``MSG_INTERNAL_SERVER_ERROR`` instead of leaking.
    """
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(id=template_id)

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock) as mock_get,
        patch(
            "farna.api.routes.templates.create_pipeline",
            new_callable=AsyncMock,
            side_effect=RuntimeError("unexpected writer failure"),
        ),
    ):
        mock_get.return_value = template_prim
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Internal server error"


def test_create_from_template_refuses_a_sandbox_command_the_run_would_reject(
    client: TestClient,
) -> None:
    """FAR-3193: the from-template writer is a graph writer and must run the
    sandbox command overlay before persisting.

    A template may declare a ``mode="script"`` sandbox node that ALSO carries
    ``agent_commands``. The shared mode check rejects that node ('mutually
    exclusive'), so the persisted pipeline's first run is refused. The writer
    creates no Agent rows (``_allocate_template_agent_ids`` allocates fresh ids
    with no rows), so the overlay's loader is a no-op here and the check runs
    against the node's own commands — exactly the fields the run snapshot will
    evaluate. The template write must reach the same verdict instead of
    returning 201.
    """
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config

    template_id = uuid.uuid4()
    content = {
        "agents": [],
        "graph_nodes": [
            {
                "id": "sandbox",
                "node_type": "sandbox_agent",
                "label": "Code",
                "position": {"x": 0, "y": 0},
                "template_id": "opencode",
                "mode": "script",
                "script_command": "bash run.sh",
                "agent_commands": ["opencode run -- conflicting"],
            }
        ],
        "edges": [],
        "connector_type_refs": [],
        "schema_refs": [],
    }
    template_prim = _make_template_primitive(id=template_id, content_json=content)
    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"
    mock_pipeline.owner_team_id = None

    # The run path on this node refuses (the same shared mode check).
    with pytest.raises(ValueError, match="mutually exclusive"):
        _validate_sandbox_mode_config(content["graph_nodes"][0])

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock, return_value=template_prim),
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock, return_value=mock_pipeline),
    ):
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 422
    assert "mutually exclusive" in resp.json()["detail"]


def test_create_from_template_below_operator_denied(client: TestClient) -> None:
    _set_tenant_principal("viewer")
    resp = client.post(f"/api/v1/pipelines/from-template/{uuid.uuid4()}")
    assert resp.status_code == 403
    assert "Permission 'pipeline.create'" in resp.json()["detail"]


def test_from_template_endpoint_carries_pipeline_create_tag() -> None:
    import inspect

    from farna.api.routes.templates import create_pipeline_from_template_endpoint

    params = inspect.signature(create_pipeline_from_template_endpoint).parameters
    dep = params["principal"].default
    assert getattr(dep, "permission", None) == "pipeline.create"
    assert getattr(dep, "permission_kind", None) == "tenant"


# ---------------------------------------------------------------------------
# CRUD template helper tests
# ---------------------------------------------------------------------------


def test_template_response_from_primitive() -> None:
    from farna.api.routes.templates import TemplateResponse

    prim = _make_template_primitive()
    response = TemplateResponse.from_primitive(prim)

    assert response.name == "Test Template"
    assert response.category == "code-review"
    assert response.agent_count == 1
    assert "nodes" in response.preview_data
    assert "edges" in response.preview_data


def test_agent_count_from_content() -> None:
    from farna.db.crud.template import _agent_count_from_content

    content = {"agents": [{"name": "A"}, {"name": "B"}]}
    assert _agent_count_from_content(content) == 2

    assert _agent_count_from_content({}) == 0


def test_preview_data_from_content() -> None:
    from farna.db.crud.template import _preview_data_from_content

    content = {
        "graph_nodes": [
            {"id": "n1", "label": "Node 1", "node_type": "agent"},
            {"id": "n2", "label": "Node 2", "node_type": "manual"},
        ],
        "edges": [
            {"source_node_id": "n1", "target_node_id": "n2", "edge_type": "normal"},
        ],
    }
    preview = _preview_data_from_content(content)
    assert len(preview["nodes"]) == 2
    assert len(preview["edges"]) == 1
    assert preview["nodes"][0]["label"] == "Node 1"


# ---------------------------------------------------------------------------
# FAR-2887: from-template materialisation must carry the live graph contract
# ---------------------------------------------------------------------------


def _live_field_template_content(*, triggers: list[dict[str, object]] | None = None) -> dict[str, object]:
    content: dict[str, object] = {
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
            {
                "source_node_id": "connector",
                "target_node_id": "router",
                "edge_type": "conditional",
                "condition_expression": "status == 'ok'",
                # FAR-2927: failure policy must survive template materialisation.
                "retry": {"max_attempts": 2, "backoff": 1.0, "on": ["error"]},
                # FAR-3651: loop metadata survives and default_target remaps.
                "max_iterations": 4,
                "default_target": "router",
            },
            {
                "source_node_id": "hitl",
                "target_node_id": "sandbox",
                "edge_type": "normal",
                "hitl_review_config": {"label": "Approve", "human_only": True},
                # Names the template's "router" node; must be remapped.
                "on_failure_target": "router",
            },
        ],
        "connector_type_refs": [],
        "schema_refs": [],
        "category": "code-review",
    }
    if triggers is not None:
        content["triggers"] = triggers
    return content


def _connector_resolver(instance_id: uuid.UUID | None) -> AsyncMock:
    """Stub for the shared connector-type resolver (``install`` module seam)."""
    return AsyncMock(return_value={"instance_id": str(instance_id) if instance_id else None, "instance_name": "GitHub", "warning": None})


def test_create_from_template_preserves_live_graph_fields(client: TestClient) -> None:
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(id=template_id, content_json=_live_field_template_content())
    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"
    mock_pipeline.owner_team_id = None
    instance_id = uuid.uuid4()

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock, return_value=template_prim),
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock, return_value=mock_pipeline),
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(instance_id)),
        patch("farna.api.routes._connector_team_gate.find_connector_team_mismatches", new_callable=AsyncMock, return_value=[]),
    ):
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 201, resp.text
    nodes = mock_pipeline.graph_nodes_json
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
    assert conditional.retry == {"max_attempts": 2, "backoff": 1.0, "on": ["error"]}
    assert conditional.max_iterations == 4
    assert conditional.default_target == by_type["router"]["id"]
    gated = next(edge for edge in edges if edge.hitl_review_config)
    assert gated.hitl_review_config == {"label": "Approve", "human_only": True}
    # FAR-2927: the compensation target is a node reference and is remapped onto
    # the freshly materialised Router node id.
    assert gated.on_failure_target == by_type["router"]["id"]


def test_create_from_template_refuses_an_unresolvable_connector(client: TestClient) -> None:
    """No ACTIVE instance of the bound connector type is a loud 422, not a graph."""
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(id=template_id, content_json=_live_field_template_content())

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock, return_value=template_prim),
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(None)),
    ):
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 422
    assert "github" in resp.json()["detail"]
    mock_create.assert_not_awaited()


def test_create_from_template_refuses_a_team_private_connector(client: TestClient) -> None:
    """A binding to another team's private connector is the named 409 (FAR-1515)."""
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(id=template_id, content_json=_live_field_template_content())
    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "Test (from template)"
    mock_pipeline.owner_team_id = None
    mismatch = ConnectorTeamMismatch(
        connector_id=uuid.uuid4(),
        connector_name="Team B GitHub",
        connector_owner_team_id=uuid.uuid4(),
        pipeline_owner_team_id=None,
        node_id="connector",
    )

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock, return_value=template_prim),
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock, return_value=mock_pipeline),
        patch("farna.core.library_service.install.resolve_connector_type", new=_connector_resolver(uuid.uuid4())),
        patch("farna.api.routes._connector_team_gate.find_connector_team_mismatches", new_callable=AsyncMock, return_value=[mismatch]),
    ):
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 409
    assert "connector_team_mismatch" in resp.json()["detail"]


def test_create_from_template_declaring_triggers_is_refused(client: TestClient) -> None:
    template_id = uuid.uuid4()
    template_prim = _make_template_primitive(
        id=template_id,
        content_json=_live_field_template_content(triggers=[{"trigger_type": "cron", "cron_expression": "0 * * * *"}]),
    )

    with (
        patch("farna.api.routes.templates.get_template", new_callable=AsyncMock, return_value=template_prim),
        patch("farna.api.routes.templates.create_pipeline", new_callable=AsyncMock) as mock_create,
    ):
        resp = client.post(f"/api/v1/pipelines/from-template/{template_id}")

    assert resp.status_code == 422
    assert "triggers" in resp.json()["detail"]
    mock_create.assert_not_awaited()
