"""FAR-3564 follow-up: graph writes must not strip node ``input_schema_json``."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_settings
from farna.api.main import app
from farna.api.routes.pipelines import (
    PipelineGraphUpdate,
    _graph_response,
    _prepare_graph_write,
)
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.onboarding_jobs.deliver_ticket import DELIVER_INPUT_SCHEMA
from farna.core.pipeline_engine.executor_parts.run_execute import _resolve_onboarding_placeholder_node
from farna.settings import Settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _onboarding_graph_payload() -> tuple[uuid.UUID, dict[str, Any]]:
    node_id = uuid.uuid4()
    payload: dict[str, Any] = {
        "nodes": [
            {
                "id": str(node_id),
                "node_type": "manual",
                "label": "Deliver a Ticket",
                "position": {"x": 0, "y": 0},
                "input_schema_json": DELIVER_INPUT_SCHEMA,
                "output_schema_json": {"type": "object"},
            }
        ],
        "edges": [],
    }
    return node_id, payload


def test_prepare_graph_write_preserves_input_schema_json_for_the_onboarding_executor() -> None:
    node_id, payload = _onboarding_graph_payload()
    graph = PipelineGraphUpdate.model_validate(payload)

    node_data, edge_data, _validator_graph, _bindings = _prepare_graph_write(graph)

    assert node_data[0]["input_schema_json"] == DELIVER_INPUT_SCHEMA
    assert _resolve_onboarding_placeholder_node({"nodes": node_data, "edges": edge_data}) == str(node_id)


def test_graph_response_round_trips_input_schema_json() -> None:
    _node_id, payload = _onboarding_graph_payload()
    graph = PipelineGraphUpdate.model_validate(payload)
    node_data, edge_data, _validator_graph, _bindings = _prepare_graph_write(graph)

    response = _graph_response(node_data, edge_data)

    dumped = response.model_dump(mode="json")
    assert dumped["nodes"][0]["input_schema_json"] == DELIVER_INPUT_SCHEMA


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


@pytest.fixture
def client() -> TestClient:
    mock_session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=begin_cm)

    async def override_session() -> AsyncMock:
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
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    try:
        yield TestClient(app)  # type: ignore[misc]
    finally:
        app.dependency_overrides.clear()


def test_put_graph_endpoint_persists_input_schema_json(client: TestClient) -> None:
    _node_id, payload = _onboarding_graph_payload()
    validation = MagicMock()
    validation.issues = []

    with (
        patch("farna.api.routes.pipelines.replace_pipeline_graph", return_value=(payload["nodes"], [])) as replace,
        patch("farna.api.routes.pipelines._sync_agent_row_commands", new=AsyncMock(return_value=0)),
        patch("farna.api.routes.pipelines.GraphValidator.validate_definition", return_value=validation),
        patch("farna.api.routes.pipelines._resolve_graph_references", return_value=([], [])),
        patch("farna.api.routes.pipelines._enforce_connector_team_bindings", new=AsyncMock()),
        patch("farna.api.routes.pipelines.get_pipeline", return_value=MagicMock(owner_team_id=None)),
        patch("farna.api.routes.pipelines.set_rls_org"),
        patch("farna.api.routes.pipelines.set_rls_user_context"),
    ):
        resp = client.put(f"/api/v1/pipelines/{_PIPELINE_ID}/graph", json=payload)

    assert resp.status_code == 200, resp.text
    written = replace.await_args.kwargs["nodes"][0]
    assert written["input_schema_json"] == DELIVER_INPUT_SCHEMA
