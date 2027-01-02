"""Unit tests for farna.cli.apply.pipeline_apply (FAR-681 slice 2).

HTTP mocked via respx. Round-trip payloads are validated against the REAL
API pydantic models (contract round-trip), not hand-built response fixtures.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import httpx
import pytest
import respx

from farna.api.routes.pipelines import PipelineCreate, PipelineGraphEdge, PipelineUpdate
from farna.cli.apply.executor import (
    PAGE_SIZE,
    ApplyExecutor,
)
from farna.cli.apply.loader import ApplyLoadError, parse_apply_documents
from tests.unit.cli.test_apply_executor import _backend_item, _mock_current, _schema_item

CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: worker
            label: Do work
            position: {x: 0, y: 0}
        edges: []
"""

GRAPHLESS_CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
"""

STDOUT_RETENTION_DECLARED = {"mode": "tail", "max_bytes": 1000}

STDOUT_RETENTION_CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      stdout_retention_config: {mode: tail, max_bytes: 1000}
"""

_GRAPH_SECRET_CONFIG_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: worker
            label: Do work
            position: {x: 0, y: 0}
            env_vars:
              FARNA_CONTROL_USERS: admin:pw123
              LOG_LEVEL: debug
            context_files:
              runbook.md: token ghp_00112233445566778899aabbccddeeff00112233
            parameter_overrides:
              nested:
                api_key: s3cr3t
        edges: []
"""

# What mask_pipeline_graph_node leaves on the API read of the same stored
# graph: env tier = whole-value sentinel, value tier = in-place redaction,
# deep tier = whole mask under the sensitive leaf key.
_MASKED_SECRET_GRAPH = {
    "nodes": [
        {
            "id": "00000000-0000-0000-0000-0000000000a1",
            "node_type": "agent",
            "agent_id": "00000000-0000-0000-0000-0000000000ff",
            "label": "Do work",
            "position": {"x": 0, "y": 0},
            "env_vars": {"FARNA_CONTROL_USERS": "••••••", "LOG_LEVEL": "debug"},
            "context_files": {"runbook.md": "token ••••••"},
            "parameter_overrides": {"nested": {"api_key": "••••••"}},
        }
    ],
    "edges": [],
    "validation_issues": [],
}

_AGENT_ID = "00000000-0000-0000-0000-0000000000ff"
_WORKSPACE_ID = "00000000-0000-0000-0000-0000000000a0"
_WORKSPACE_NAME = "Default"
_AGENT_LIST_PARAMS = {"page": "1", "page_size": str(PAGE_SIZE)}
_LIST_PARAMS = {"page": "1", "page_size": str(PAGE_SIZE)}
_BACKENDS_LIST_PARAMS = {**_LIST_PARAMS, "include_in_dev": "true"}


def _mock_workspaces(*, workspaces: list[dict] | None = None) -> respx.Route:
    """Mock GET /api/v1/workspaces for explicit pipeline workspace resolution."""
    items = workspaces if workspaces is not None else [{"id": _WORKSPACE_ID, "name": _WORKSPACE_NAME}]
    return respx.get("https://api.test/api/v1/workspaces", params=_LIST_PARAMS).respond(json={"items": items, "total": len(items), "page": 1, "page_size": 100})


def _pipeline_item(name: str, pipeline_id: str, *, description: str | None = "Sample pipeline") -> dict:
    return {
        "id": pipeline_id,
        "organisation_id": str(uuid.uuid4()),
        "workspace_id": _WORKSPACE_ID,
        "name": name,
        "description": description,
        "visibility": "org",
        "max_concurrent_runs": 3,
        "queue_priority": 5,
        "lock_wait_timeout_seconds": 300,
        "node_timeout_seconds": 300,
        "run_context_defaults": {},
        "default_autonomy_level": "manual_approval",
        "max_duration_seconds": 3600,
        "stale_run_timeout_minutes": 30,
        "rate_limit_config": None,
        "retry_policy": {},
        "lost_run_policy": "fail",
        "lost_run_requeue_limit": 1,
        "snapshot_count": 0,
        "node_count": 1,
        "archived_at": None,
        "owner_team_id": None,
        "folder_id": None,
    }


def _mock_graphless_pipeline_apply_routes(
    pipelines: list[dict],
    *,
    create: bool = False,
    update: bool = False,
) -> dict[str, respx.Route]:
    respx.get("https://api.test/api/v1/schemas", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
    respx.get("https://api.test/api/v1/model-backends", params=_BACKENDS_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
    _mock_workspaces()
    routes: dict[str, respx.Route] = {"pipelines_get": respx.get("https://api.test/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": pipelines, "total": len(pipelines), "page": 1, "page_size": 100})}
    if create:
        routes["pipelines_post"] = respx.post("https://api.test/api/v1/pipelines").mock(return_value=httpx.Response(201, json=_pipeline_item("sample", str(uuid.uuid4()))))
    if update:
        routes["pipeline_patch"] = respx.patch(re.compile(r"https://api\.test/api/v1/pipelines/[^/]+$")).mock(return_value=httpx.Response(200, json=_pipeline_item("sample", str(uuid.uuid4()))))
    return routes


def _graph_payload(agent_id: str, node_id: str) -> dict:
    return {
        "nodes": [
            {
                "id": node_id,
                "node_type": "agent",
                "agent_id": agent_id,
                "label": "Do work",
                "position": {"x": 0, "y": 0},
            }
        ],
        "edges": [],
        "validation_issues": [],
    }


def _mock_current_with_pipelines(
    pipelines: list[dict],
    *,
    agent_id: str = _AGENT_ID,
    graphs: dict[str, dict] | None = None,
) -> dict[str, respx.Route]:
    """List/create mocks for pipeline tests; returns the mutation routes."""
    _mock_current([], [])
    _mock_workspaces()
    routes: dict[str, respx.Route] = {}
    routes["pipelines_get"] = respx.get("https://api.test/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": pipelines, "total": len(pipelines), "page": 1, "page_size": 100})
    routes["agents_get"] = respx.get("https://api.test/api/v1/agents", params=_AGENT_LIST_PARAMS).respond(json={"items": [{"id": agent_id, "name": "worker"}], "total": 1, "page": 1, "page_size": 100})
    respx.get("https://api.test/api/v1/triggers", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
    for name, graph in (graphs or {}).items():
        row = next(item for item in pipelines if item["name"] == name)
        respx.get(f"https://api.test/api/v1/pipelines/{row['id']}/graph").respond(json=dict(graph))
    routes["pipelines_post"] = respx.post("https://api.test/api/v1/pipelines").mock(return_value=httpx.Response(201, json=_pipeline_item("sample", str(uuid.uuid4()))))
    routes["pipeline_patch"] = respx.patch(re.compile(r"https://api\.test/api/v1/pipelines/[^/]+$")).mock(return_value=httpx.Response(200, json=_pipeline_item("sample", str(uuid.uuid4()))))
    return routes


class TestPlanDecisions:
    @respx.mock
    def test_missing_agent_ref_blocks_entity(self) -> None:
        _mock_current_with_pipelines([])
        respx.get("https://api.test/api/v1/agents", params=_AGENT_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "agent 'worker' not found" in blocked[0]["reason"]
        assert "never auto-creates" in blocked[0]["reason"]
        assert not report["created"]
        assert not report["failed"]

    @respx.mock
    def test_created_when_absent(self) -> None:
        _mock_current_with_pipelines([])
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        created = [e["name"] for e in report["created"] if e["kind"] == "pipeline"]
        assert created == ["sample"]
        assert not report["blocked"]

    @respx.mock
    def test_unchanged_rerun(self) -> None:
        row = _pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa")
        _mock_current_with_pipelines(
            [row],
            graphs={"sample": _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")},
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert not report["created"]
        assert not report["updated"]
        assert not report["blocked"]

    @respx.mock
    def test_changed_top_level_is_updated(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["max_concurrent_runs"] = 5
        _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")},
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]

    @respx.mock
    def test_graph_drift_is_updated(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        graph = _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")
        graph["nodes"][0]["label"] = "Renamed elsewhere"
        _mock_current_with_pipelines([existing], graphs={"sample": graph})
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]

    @respx.mock
    def test_graphless_config_never_fetches_graphs(self) -> None:
        """A graph-less config does not manage the graph: no graph fetch, no drift."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["max_concurrent_runs"] = 3
        _mock_current_with_pipelines([existing])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        graph_gets = [c for c in respx.calls if "/graph" in str(c.request.url)]
        assert not graph_gets

    @respx.mock
    def test_agent_free_config_never_fetches_agents(self) -> None:
        """FAR-681 QA (lazy /agents fetch): a declared pipeline WITHOUT an
        agent-ref node never calls GET /agents (an API-key principal avoids
        the list call entirely)."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines([existing])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            executor.run(config, dry_run=True)
        agent_gets = [c for c in respx.calls if c.request.url.path.endswith("/agents")]
        assert not agent_gets

    @respx.mock
    def test_agent_ref_config_fetches_agents(self) -> None:
        """A declared pipeline WITH an agent-ref node fetches GET /agents."""
        _mock_current_with_pipelines([])
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        assert not report["failed"]
        agent_gets = [c for c in respx.calls if c.request.url.path.endswith("/agents")]
        assert agent_gets

    @respx.mock
    def test_unreadable_current_graph_blocks_only_that_pipeline(self) -> None:
        """FAR-681 QA (containment): a stored graph the models reject (legacy
        data, version skew) demotes THAT pipeline to blocked â€” the rest of the
        config still plans and applies."""
        broken = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        plain = dict(_pipeline_item("plain", "00000000-0000-0000-0000-0000000000ab", description="Plain"))
        routes = _mock_current_with_pipelines([broken, plain])
        routes["graph_get_broken"] = respx.get("https://api.test/api/v1/pipelines/00000000-0000-0000-0000-0000000000aa/graph").respond(status_code=500, json={"detail": "corrupt graph"})
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: plain
      workspace: Default
      description: Plain
      max_concurrent_runs: 3
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: worker
            position: {x: 0, y: 0}
        edges: []
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = {e["name"]: e["reason"] for e in report["blocked"]}
        assert "sample" in blocked
        assert "current graph unreadable" in blocked["sample"]
        assert "corrupt graph" in blocked["sample"]
        # The graph-free sibling pipeline still plans.
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["plain"]
        assert not report["failed"]

    @respx.mock
    def test_duplicate_pipeline_names_block_the_entity(self) -> None:
        """FAR-681 QA (ambiguity): two fetched rows sharing a name make
        name-based upsert ambiguous â€” the entity is blocked with match count
        instead of silently last-wins."""
        first = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        second = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000ab"))
        _mock_current_with_pipelines([first, second])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert blocked[0]["reason"] == "pipeline 'sample': ambiguous name, 2 matches"
        assert not report["created"]
        assert not report["updated"]
        assert not report["unchanged"]

    @respx.mock
    def test_duplicate_agent_names_block_the_pipeline(self) -> None:
        """Two fetched agents sharing the referenced name block the pipeline
        that references it (the executor cannot pick an id)."""
        first = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines([first])
        respx.get("https://api.test/api/v1/pipelines/00000000-0000-0000-0000-0000000000aa/graph").respond(json=_graph_payload("00000000-0000-0000-0000-0000000000f1", "00000000-0000-0000-0000-0000000000a1"))
        respx.get("https://api.test/api/v1/agents", params=_AGENT_LIST_PARAMS).respond(
            json={
                "items": [
                    {"id": "00000000-0000-0000-0000-0000000000f1", "name": "worker"},
                    {"id": "00000000-0000-0000-0000-0000000000f2", "name": "worker"},
                ],
                "total": 2,
                "page": 1,
                "page_size": 100,
            }
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert blocked[0]["reason"] == "agent 'worker': ambiguous name, 2 matches"
        assert not report["created"]

    @respx.mock
    def test_invalid_sandbox_node_blocked_client_side(self) -> None:
        """Missing sandbox template_id is caught by the cheap client-side
        normalisation through the real API node model (never a silent save)."""
        _mock_current_with_pipelines([])
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: buggy
      workspace: Default
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000b1
            node_type: sandbox_agent
            mode: llm
            position: {x: 1, y: 1}
        edges: []
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = list(report["blocked"])
        assert len(blocked) == 1
        assert blocked[0]["name"] == "buggy"
        assert "invalid pipeline graph" in blocked[0]["reason"]
        assert not report["created"]
        assert not report["failed"]


class TestGraphSecretParity:
    """FAR-1232: a declared graph carrying secret-shaped entries must hash
    equal to the API's masked read of the same graph — otherwise every plan
    run reports updated and re-sends the graph (snapshot churn per run)."""

    @respx.mock
    def test_masked_server_graph_plans_unchanged(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _MASKED_SECRET_GRAPH},
        )
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert not report["updated"]

    @respx.mock
    def test_masked_server_graph_origin_never_reapplies(self) -> None:
        """Acceptance: no graph PATCH fires for a masked current read when the
        declaration matches stored state (the pre-fix behaviour churned the
        snapshot on every run)."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _MASKED_SECRET_GRAPH},
        )
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"] == ["sample"]
        assert routes["pipeline_patch"].call_count == 0

    @respx.mock
    def test_true_secret_rotation_re_differs(self) -> None:
        """A REAL change (the raw declaration differs from the stored graph
        read beyond masking) still drifts — the parity must not hide genuine
        edits."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        drifted = dict(_MASKED_SECRET_GRAPH)
        drifted_node = dict(drifted["nodes"][0])
        drifted_node["label"] = "Renamed elsewhere"
        drifted["nodes"] = [drifted_node]
        _mock_current_with_pipelines([existing], graphs={"sample": drifted})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]


_N1 = "00000000-0000-0000-0000-0000000000a1"
_N2 = "00000000-0000-0000-0000-0000000000a2"
_E1 = "00000000-0000-0000-0000-0000000000e1"
_E2 = "00000000-0000-0000-0000-0000000000e2"

# FAR-2927: an edge may carry EITHER a transition retry OR a compensation
# target (never both), so the config exercises each new field on its own edge.
_GRAPH_EDGE_FAILURE_CONFIG_TEXT = f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: {_N1}
            node_type: agent
            agent: worker
            label: Do work
            position: {{x: 0, y: 0}}
          - id: {_N2}
            node_type: agent
            agent: worker
            label: Do more work
            position: {{x: 100, y: 0}}
        edges:
          - id: {_E1}
            source_node_id: {_N1}
            target_node_id: {_N2}
            edge_type: normal
            retry: {{max_attempts: 2, backoff: 1.0, "on": [error]}}
          - id: {_E2}
            source_node_id: {_N2}
            target_node_id: {_N1}
            edge_type: normal
            on_failure_target: {_N1}
            max_iterations: 3
            default_target: {_N1}
"""

# An explicit ``retry: null`` is the default value but must still route through
# the field validator, so the config pairs it with a plain edge.
_GRAPH_EDGE_RETRY_NULL_CONFIG_TEXT = f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: {_N1}
            node_type: agent
            agent: worker
            label: Do work
            position: {{x: 0, y: 0}}
          - id: {_N2}
            node_type: agent
            agent: worker
            label: Do more work
            position: {{x: 100, y: 0}}
        edges:
          - id: {_E1}
            source_node_id: {_N1}
            target_node_id: {_N2}
            edge_type: normal
            retry: null
"""

# Both failure fields on ONE edge is the combination the model must refuse.
_GRAPH_EDGE_BOTH_FAILURE_FIELDS_CONFIG_TEXT = f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: {_N1}
            node_type: agent
            agent: worker
            label: Do work
            position: {{x: 0, y: 0}}
          - id: {_N2}
            node_type: agent
            agent: worker
            label: Do more work
            position: {{x: 100, y: 0}}
        edges:
          - id: {_E1}
            source_node_id: {_N1}
            target_node_id: {_N2}
            edge_type: normal
            retry: {{max_attempts: 2, backoff: 1.0, "on": [error]}}
            on_failure_target: {_N2}
"""

# An INERT retry (no actionable attempts/events) is not a conflict, so it is
# accepted alongside a compensation target - the engine executes it.
_GRAPH_EDGE_INERT_RETRY_WITH_TARGET_CONFIG_TEXT = f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: {_N1}
            node_type: agent
            agent: worker
            label: Do work
            position: {{x: 0, y: 0}}
          - id: {_N2}
            node_type: agent
            agent: worker
            label: Do more work
            position: {{x: 100, y: 0}}
        edges:
          - id: {_E1}
            source_node_id: {_N1}
            target_node_id: {_N2}
            edge_type: normal
            retry: {{max_attempts: 1}}
            on_failure_target: {_N2}
"""


def _graph_payload_with_edge_failure(*, retry_max_attempts: int = 2) -> dict:
    return {
        "nodes": [
            {"id": _N1, "node_type": "agent", "agent_id": _AGENT_ID, "label": "Do work", "position": {"x": 0, "y": 0}},
            {"id": _N2, "node_type": "agent", "agent_id": _AGENT_ID, "label": "Do more work", "position": {"x": 100, "y": 0}},
        ],
        "edges": [
            {
                "id": _E1,
                "source_node_id": _N1,
                "target_node_id": _N2,
                "edge_type": "normal",
                "retry": {"max_attempts": retry_max_attempts, "backoff": 1.0, "on": ["error"]},
                "on_failure_target": None,
                "source_port": "out",
                "target_port": "in",
            },
            {
                "id": _E2,
                "source_node_id": _N2,
                "target_node_id": _N1,
                "edge_type": "normal",
                "retry": None,
                "on_failure_target": _N1,
                "max_iterations": 3,
                "default_target": _N1,
                "source_port": "out",
                "target_port": "in",
            },
        ],
        "validation_issues": [],
    }


def _mock_pipeline_apply_routes(
    pipelines: list[dict],
    *,
    agent_id: str = _AGENT_ID,
    graphs: dict[str, dict] | None = None,
    writes: bool = False,
    stub_agents: bool = True,
    stub_create: bool = True,
    workspaces: list[dict] | None = None,
    agents: bool = True,
    patch: bool = True,
) -> dict[str, respx.Route]:
    """Register ONLY the routes a pipeline-only apply actually calls.

    ``_mock_current_with_pipelines`` also stubs the schema/backend write and
    version routes; a pipeline-only config never touches them, so they are dead
    stubs. The strict transport policy (FAR-2702) records every never-called
    route as ``unused_route``, and the baseline that grandfathers those stubs in
    the pre-existing tests is shrink-only - a NEW test cannot add them. Stubbing
    the exact call set keeps a new test free of findings. ``writes`` adds the
    create/patch routes only for a non-dry-run apply.
    """
    respx.get("https://api.test/api/v1/schemas", params=_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
    respx.get("https://api.test/api/v1/model-backends", params=_BACKENDS_LIST_PARAMS).respond(json={"items": [], "total": 0, "page": 1, "page_size": 100})
    _mock_workspaces(workspaces=workspaces)
    routes: dict[str, respx.Route] = {}
    routes["pipelines_get"] = respx.get("https://api.test/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": pipelines, "total": len(pipelines), "page": 1, "page_size": 100})
    if agents and stub_agents:
        routes["agents_get"] = respx.get("https://api.test/api/v1/agents", params=_AGENT_LIST_PARAMS).respond(json={"items": [{"id": agent_id, "name": "worker"}], "total": 1, "page": 1, "page_size": 100})
    for name, graph in (graphs or {}).items():
        row = next(item for item in pipelines if item["name"] == name)
        respx.get(f"https://api.test/api/v1/pipelines/{row['id']}/graph").respond(json=dict(graph))
    if writes:
        if stub_create:
            routes["pipelines_post"] = respx.post("https://api.test/api/v1/pipelines").mock(return_value=httpx.Response(201, json=_pipeline_item("sample", str(uuid.uuid4()))))
        if patch:
            routes["pipeline_patch"] = respx.patch(re.compile(r"https://api\.test/api/v1/pipelines/[^/]+$")).mock(return_value=httpx.Response(200, json=_pipeline_item("sample", str(uuid.uuid4()))))
    return routes


class TestGraphEdgeFailurePolicy:
    """FAR-2927: ``retry`` / ``on_failure_target`` are part of the managed graph.

    Before the fields existed on ``ApplyGraphEdge`` the config was rejected at
    load (``extra="forbid"``); once declared they must reach the write payload
    AND participate in the drift hash, or an apply that never changed them
    would drop them from the full-graph replace.
    """

    @respx.mock
    def test_edge_failure_fields_round_trip_and_do_not_drift(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_pipeline_apply_routes(
            [existing],
            graphs={"sample": _graph_payload_with_edge_failure()},
        )
        config = parse_apply_documents(_GRAPH_EDGE_FAILURE_CONFIG_TEXT)

        # The declared config must round-trip the two new fields through the
        # REAL API edge model (no schema duplication, no silent drop).
        declared_edges = config.entities.pipelines[0].graph.edges
        assert any(edge.retry == {"max_attempts": 2, "backoff": 1.0, "on": ["error"]} for edge in declared_edges)
        assert any(edge.on_failure_target == _N1 for edge in declared_edges)
        assert any(edge.max_iterations == 3 for edge in declared_edges)
        assert any(edge.default_target == _N1 for edge in declared_edges)

        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)

        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert not report["updated"]
        # No PATCH route is registered for a dry run, so a stray write would
        # surface as an unmatched request (the strict sentinel raises) rather
        # than a silently-passing call against a dead stub.

    @respx.mock
    def test_a_retry_delta_still_drifts(self) -> None:
        """Prove the field is actually hashed: a live retry difference drifts."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_pipeline_apply_routes(
            [existing],
            graphs={"sample": _graph_payload_with_edge_failure(retry_max_attempts=5)},
        )
        config = parse_apply_documents(_GRAPH_EDGE_FAILURE_CONFIG_TEXT)

        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)

        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_apply_writes_the_edge_failure_fields(self) -> None:
        """A create applies a graph that carries both new fields.

        The CLI apply executor sends no ``Idempotency-Key`` (a pre-existing
        property of the whole apply suite, grandfather-claused throughout the
        FAR-2702 baseline); the strict transport policy's write-header rule is
        therefore opted out here rather than widening that shrink-only baseline
        for a new test.
        """
        routes = _mock_pipeline_apply_routes([], writes=True)
        config = parse_apply_documents(_GRAPH_EDGE_FAILURE_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)

        assert not report["failed"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        edges = update.graph_json.edges
        assert any(edge.retry is not None for edge in edges)
        assert any(edge.on_failure_target == _N1 for edge in edges)
        assert any(edge.max_iterations == 3 for edge in edges)
        assert any(edge.default_target == _N1 for edge in edges)

    @pytest.mark.parametrize("invalid_max_iterations", [-1, True, "3"])
    def test_apply_graph_edge_rejects_invalid_max_iterations(self, invalid_max_iterations: object) -> None:
        from pydantic import ValidationError

        from farna.cli.apply.models import ApplyGraphEdge

        with pytest.raises(ValidationError, match="max_iterations must be a non-negative integer"):
            ApplyGraphEdge.model_validate(
                {
                    "id": _E1,
                    "source_node_id": _N1,
                    "target_node_id": _N2,
                    "edge_type": "loop",
                    "max_iterations": invalid_max_iterations,
                    "default_target": _N1,
                }
            )

    def test_apply_graph_edge_accepts_loop_fields(self) -> None:
        from farna.cli.apply.models import ApplyGraphEdge

        edge = ApplyGraphEdge.model_validate(
            {
                "id": _E1,
                "source_node_id": _N1,
                "target_node_id": _N2,
                "edge_type": "loop",
                "max_iterations": 0,
                "default_target": _N1,
            }
        )

        assert edge.max_iterations == 0
        assert edge.default_target == _N1

    def test_apply_graph_edge_accepts_explicit_null_max_iterations(self) -> None:
        from farna.cli.apply.models import ApplyGraphEdge

        edge = ApplyGraphEdge.model_validate(
            {
                "id": _E1,
                "source_node_id": _N1,
                "target_node_id": _N2,
                "edge_type": "loop",
                "max_iterations": None,
                "default_target": _N1,
            }
        )

        assert edge.max_iterations is None
        assert edge.default_target == _N1

    def test_explicit_null_retry_validates_and_round_trips(self) -> None:
        """``retry: null`` is validated (no-op) and survives the API contract."""
        config = parse_apply_documents(_GRAPH_EDGE_RETRY_NULL_CONFIG_TEXT)
        declared = config.entities.pipelines[0].graph.edges
        assert len(declared) == 1
        edge = declared[0]
        assert edge.retry is None
        payload = edge.api_edge_payload()
        assert payload["retry"] is None
        # The payload is accepted by the REAL API edge model (contract round-trip),
        # proving the empty retry is neither dropped nor coerced.
        api_edge = PipelineGraphEdge.model_validate(payload)
        assert api_edge.retry is None
        assert api_edge.on_failure_target is None

    def test_retry_and_compensation_target_together_are_rejected(self) -> None:
        """An edge may not declare BOTH failure behaviours; load refuses it."""
        with pytest.raises(ApplyLoadError, match="mutually exclusive"):
            parse_apply_documents(_GRAPH_EDGE_BOTH_FAILURE_FIELDS_CONFIG_TEXT)

    def test_inert_retry_with_compensation_target_is_accepted(self) -> None:
        """An inert ``retry`` is not an actionable conflict, so load accepts it.

        Only a retry with ``max_attempts > 1`` AND a non-empty ``on`` conflicts
        with ``on_failure_target`` (the engine's own predicate); the config model
        must not over-reject on bare presence.
        """
        config = parse_apply_documents(_GRAPH_EDGE_INERT_RETRY_WITH_TARGET_CONFIG_TEXT)
        edges = config.entities.pipelines[0].graph.edges
        assert len(edges) == 1
        edge = edges[0]
        assert edge.retry == {"max_attempts": 1}
        assert edge.on_failure_target == _N2


class TestGraphRefreshSecrets:
    """FAR-1232: secret-only rotation is invisible to the drift hash (the
    server masks stored secrets on read). Default stays 'unchanged';
    --refresh-secrets re-sends the declared graph for pipelines whose
    resolved graph declares secret-shaped entries."""

    @respx.mock
    def test_refresh_secrets_re_sends_secret_graph_json(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _MASKED_SECRET_GRAPH},
        )
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False, refresh_secrets=True)
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        agent_nodes = [n for n in update.graph_json.nodes if n.node_type == "agent"]
        # The TRUE declared values (not the masked sentinel) write through.
        assert agent_nodes[0].env_vars["FARNA_CONTROL_USERS"] == "admin:pw123"
        assert agent_nodes[0].env_vars["LOG_LEVEL"] == "debug"

    @respx.mock
    def test_refresh_secrets_leaves_secret_free_graphs_unchanged(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")},
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False, refresh_secrets=True)
        assert not report["failed"]
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert routes["pipeline_patch"].call_count == 0

    @respx.mock
    def test_drift_refresh_secrets_reports_updated_without_node_noise(self) -> None:
        """--diff --refresh-secrets: the secret-declaring pipeline reports
        updated (a write would re-send it) but drift_detail carries no phantom
        node 'modified' entry — the graph is unchanged beyond masking."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines([existing], graphs={"sample": _MASKED_SECRET_GRAPH})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False, drift=True, refresh_secrets=True)
        assert report["mode"] == "drift"
        assert [e["name"] for e in report["updated"] if e["kind"] == "pipeline"] == ["sample"]
        assert "sample" not in report["drift_detail"]

    @respx.mock
    def test_drift_refresh_secrets_secret_free_pipeline_unchanged(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")},
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False, drift=True, refresh_secrets=True)
        assert [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"] == ["sample"]
        assert not report["updated"]
        assert not report["drift_detail"]

    @respx.mock
    def test_refresh_secrets_never_writes_masked_placeholder(self) -> None:
        """FAR-1232 invariant: with --refresh-secrets the PATCH carries the
        TRUE declared values in EVERY secret carrier (env_vars,
        context_files, parameter_overrides) — the API-masked read's
        placeholder is never re-sent as a literal (it would clobber the
        stored real secret with the mask)."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines([existing], graphs={"sample": _MASKED_SECRET_GRAPH})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False, refresh_secrets=True)
        assert not report["failed"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        node = update.graph_json.nodes[0]
        assert node.env_vars is not None
        assert node.env_vars["FARNA_CONTROL_USERS"] == "admin:pw123"
        assert node.context_files is not None
        assert node.context_files["runbook.md"] == "token ghp_00112233445566778899aabbccddeeff00112233"
        assert node.parameter_overrides is not None
        nested = node.parameter_overrides["nested"]
        assert nested["api_key"] == "s3cr3t"
        # No masked sentinel survives anywhere in the written graph.
        assert "••••••" not in json.dumps(patch_payload)


class TestExecution:
    @respx.mock
    def test_create_posts_and_applies_graph(self) -> None:
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        created = [e["name"] for e in report["created"] if e["kind"] == "pipeline"]
        assert created == ["sample"]
        assert routes["pipelines_post"].call_count == 1
        # POST body validates against the REAL PipelineCreate.
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        PipelineCreate.model_validate(create_payload)
        # The graph is applied via PATCH /{id} graph_json; validates through
        # the REAL PipelineUpdate (nested PipelineGraphUpdate shape).
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        agent_nodes = [n for n in update.graph_json.nodes if n.node_type == "agent"]
        assert agent_nodes[0].agent_id is not None

    @respx.mock
    def test_create_without_graph_skips_patch(self) -> None:
        """A graph-less pipeline create sends only the POST (no graph write)."""
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        assert routes["pipeline_patch"].call_count == 0

    @respx.mock
    def test_graph_patch_failure_blocks_dependent_trigger(self) -> None:
        """FAR-681 QA: when the graph PATCH fails for a JUST-CREATED pipeline,
        the name is dropped from the pipeline-ids map so the dependent trigger
        fails with 'pipeline apply failed upstream' instead of applying
        against a graph-less half-created pipeline."""
        routes = _mock_current_with_pipelines([])
        routes["pipeline_patch"].mock(return_value=httpx.Response(500, json={"detail": "graph boom"}))
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      graph:
        nodes:
          - id: 00000000-0000-0000-0000-0000000000a1
            node_type: agent
            agent: worker
            position: {x: 0, y: 0}
        edges: []
  triggers:
    - pipeline: sample
      name: nightly
      trigger_type: cron
      cron_expression: "0 3 * * *"
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        failed_names = [e["name"] for e in report["failed"]]
        assert failed_names == ["sample", "sample/nightly"]
        trigger_failures = [e for e in report["failed"] if e["kind"] == "trigger"]
        assert "apply failed upstream" in trigger_failures[0]["error"]
        # The trigger was never created against the broken pipeline.
        trigger_posts = [c for c in respx.calls if "/triggers" in str(c.request.url) and c.request.method == "POST"]
        assert not trigger_posts

    @respx.mock
    def test_updated_pipeline_patch_failure_keeps_id_for_dependent_trigger(self) -> None:
        """S3776 gate (main parity): an UPDATED pipeline whose PATCH later fails
        KEEPS its id in the pipeline-ids map, so a dependent trigger still
        resolves it and applies. The map is pre-seeded from the fetched current
        pipelines and the failure recorder pops ONLY a just-created pipeline's
        id, so an updated pipeline's id survives a failed PATCH on the apply
        path. Only a JUST-CREATED pipeline's failed apply drops the id (see
        test_graph_patch_failure_blocks_dependent_trigger)."""
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id, description="Stale description")
        routes = _mock_current_with_pipelines([existing])
        routes["pipeline_patch"].mock(return_value=httpx.Response(500, json={"detail": "patch boom"}))
        trigger_post = respx.post(re.compile(r"https://api\.test/api/v1/pipelines/[0-9a-f-]+/triggers")).mock(
            return_value=httpx.Response(
                201,
                json={
                    "id": str(uuid.uuid4()),
                    "pipeline_id": existing_id,
                    "name": "nightly",
                    "trigger_type": "cron",
                    "active": True,
                    "max_concurrent_runs": 1,
                    "daily_spend_limit": None,
                    "config_json": {},
                    "cron_expression": "0 3 * * *",
                    "cron_timezone": None,
                    "next_fire_at": None,
                    "in_flight": 0,
                    "streak_status": {"state": "ok"},
                },
            )
        )
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
  triggers:
    - pipeline: sample
      name: nightly
      trigger_type: cron
      cron_expression: "0 3 * * *"
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        # The pipeline failed, and ONLY the pipeline failed.
        assert [(e["kind"], e["name"]) for e in report["failed"]] == [("pipeline", "sample")]
        # The dependent trigger still resolved the updated-but-failed
        # pipeline's id and applied against it (main behaviour).
        assert trigger_post.call_count == 1
        assert trigger_post.calls.last.request.url.path == f"/api/v1/pipelines/{existing_id}/triggers"
        assert [e["name"] for e in report["created"] if e["kind"] == "trigger"] == ["sample/nightly"]

    @respx.mock
    def test_update_patches_top_fields_and_unchanged_graph_is_omitted(self) -> None:
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id)
        existing["max_concurrent_runs"] = 5
        routes = _mock_current_with_pipelines(
            [existing],
            graphs={"sample": _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")},
        )
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        updated_names = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated_names == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.max_concurrent_runs == 3
        # The graph is unchanged -> no graph_json in the PATCH (no snapshot churn).
        assert "graph_json" not in patch_payload

    @respx.mock
    def test_update_sends_declared_max_autonomy_level(self) -> None:
        """FAR-1163: a DECLARED ceiling is PATCHed (declare = manage); it must
        reach the API so an apply can raise a UI-set ceiling."""
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id)
        existing["max_concurrent_runs"] = 3
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      max_autonomy_level: fully_autonomous
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated_names = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated_names == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.max_autonomy_level == "fully_autonomous"

    @respx.mock
    def test_update_declared_null_ceiling_is_patched_as_null(self) -> None:
        """FAR-1221: an explicit ``max_autonomy_level: null`` clears a live
        ceiling — the PATCH must carry the key with an explicit null (the REST
        PATCH keys on presence, so omitting it would leave the ceiling set)."""
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id)
        existing["max_autonomy_level"] = "fully_autonomous"
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      max_autonomy_level: null
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated_names = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated_names == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert "max_autonomy_level" in patch_payload
        assert patch_payload["max_autonomy_level"] is None
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.max_autonomy_level is None

    @respx.mock
    def test_update_omitted_ceiling_is_not_patched(self) -> None:
        """FAR-1221: an OMITTED ceiling never appears in the PATCH — a UI-set
        ceiling survives an apply run whose config does not declare one."""
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id)
        existing["max_autonomy_level"] = "fully_autonomous"
        # Unrelated drift forces a PATCH so the payload can be inspected.
        existing["max_concurrent_runs"] = 9
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated_names = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated_names == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert "max_autonomy_level" not in patch_payload

    @respx.mock
    def test_update_with_graph_drift_sends_graph_json(self) -> None:
        existing_id = "00000000-0000-0000-0000-0000000000aa"
        existing = _pipeline_item("sample", existing_id)
        drifted = _graph_payload(_AGENT_ID, "00000000-0000-0000-0000-0000000000a1")
        drifted["nodes"][0]["label"] = "Renamed elsewhere"
        routes = _mock_current_with_pipelines([existing], graphs={"sample": drifted})
        config = parse_apply_documents(CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        agent_nodes = [n for n in update.graph_json.nodes if n.node_type == "agent"]
        assert agent_nodes[0].agent_id is not None


class TestStdoutRetentionConfigPayloads:
    """FAR-1187: stdout_retention_config is drift-compared but was never sent."""

    @respx.mock
    def test_create_payload_includes_stdout_retention_config(self) -> None:
        """The POST body carries the declared stdout_retention_config (contract
        round-trip through the REAL PipelineCreate)."""
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(STDOUT_RETENTION_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert create_payload["stdout_retention_config"] == STDOUT_RETENTION_DECLARED
        PipelineCreate.model_validate(create_payload)

    @respx.mock
    def test_patch_payload_includes_stdout_retention_config(self) -> None:
        """The update PATCH body carries the declared value (contract
        round-trip through the REAL PipelineUpdate)."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        # Live row has no stored override -> the declared value is drift.
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(STDOUT_RETENTION_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert patch_payload["stdout_retention_config"] == STDOUT_RETENTION_DECLARED
        PipelineUpdate.model_validate(patch_payload)

    @respx.mock
    def test_double_apply_with_stdout_retention_converges(self) -> None:
        """FAR-1187 acceptance (prove-the-fix): the declared config plans as
        'updated' against a live row that lacks it; after the real payload
        builder sends the value, re-planning the same entity against the
        stored value reports 'unchanged'. Round-trip through the real
        managed_view + plan_entity + the real apply payload builder."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate(
            {
                "workspace": "Default",
                "name": "sample",
                "description": "Sample pipeline",
                "max_concurrent_runs": 3,
                "stdout_retention_config": STDOUT_RETENTION_DECLARED,
            }
        )
        # Live row: same managed top-level fields, no stored retention config.
        current_row = _pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa")
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        # Run the real apply and capture what the payload builder actually sent.
        routes = _mock_current_with_pipelines([dict(current_row)])
        config = parse_apply_documents(STDOUT_RETENTION_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(sent)
        assert update.stdout_retention_config == STDOUT_RETENTION_DECLARED

        # Server stores what was sent (PATCH exclude_unset merge semantics);
        # without the fix the sent payload lacks the key, the stored value
        # stays absent, and this second plan would still report 'updated'.
        stored = dict(current_row)
        stored.update(sent)
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"


HITL_REVIEW_WINDOW_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      hitl_review_window_seconds: 3600
"""


class TestHitlReviewWindowPayloads:
    """FAR-1257: hitl_review_window_seconds must be parsed, planned, and SENT.

    The REST PipelineCreate/PipelineUpdate models declare the field (companion
    PR #1072, merged before this branch), so the convergence tests round-trip
    the sent payload through the REAL request model and rebuild the stored row
    from its ``model_dump(exclude_unset=True)`` output. That proves the server
    model carries the value rather than silently dropping it — the drift-free
    re-plan below fails if the REST field is ever removed again.
    """

    @respx.mock
    def test_create_payload_includes_hitl_review_window(self) -> None:
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(HITL_REVIEW_WINDOW_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert create_payload["hitl_review_window_seconds"] == 3600
        created = PipelineCreate.model_validate(create_payload)
        assert created.hitl_review_window_seconds == 3600

    @respx.mock
    def test_patch_payload_includes_hitl_review_window(self) -> None:
        """A live row without the override drifts, and the PATCH carries it."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(HITL_REVIEW_WINDOW_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert patch_payload["hitl_review_window_seconds"] == 3600
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.hitl_review_window_seconds == 3600

    @respx.mock
    def test_double_apply_with_hitl_review_window_converges(self) -> None:
        """Prove-the-fix: plan 'updated' against a row lacking the override;
        after the payload builder sends the value, re-planning against the
        stored value reports 'unchanged' (no perpetual drift).

        The stored row is rebuilt from the REAL PipelineUpdate model's
        ``model_dump(exclude_unset=True)`` output, not the raw request body, so
        the assertion fails if the REST model ever silently drops the field."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate(
            {
                "workspace": "Default",
                "name": "sample",
                "description": "Sample pipeline",
                "max_concurrent_runs": 3,
                "hitl_review_window_seconds": 3600,
            }
        )
        current_row = _pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa")
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_current_with_pipelines([dict(current_row)])
        config = parse_apply_documents(HITL_REVIEW_WINDOW_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["hitl_review_window_seconds"] == 3600
        update = PipelineUpdate.model_validate(sent)
        assert update.hitl_review_window_seconds == 3600

        # Server stores what the REAL request model parses (PATCH exclude_unset
        # merge semantics). If the REST field were missing the validated dump
        # would omit the key, the stored value would stay absent, and this
        # second plan would still report 'updated'.
        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"

    @respx.mock
    def test_omitted_field_patches_null_and_still_converges(self) -> None:
        """Unconditional semantics: an OMITTED key means null, and a live row
        carrying a UI-set override therefore plans as drift and is cleared."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "description": "Sample pipeline", "max_concurrent_runs": 3})
        current_row = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        current_row["hitl_review_window_seconds"] = 7200
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_current_with_pipelines([current_row])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["hitl_review_window_seconds"] is None
        update = PipelineUpdate.model_validate(sent)
        assert "hitl_review_window_seconds" in update.model_dump(exclude_unset=True)

        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"


QUEUE_TIMEOUT_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      queue_timeout_seconds: 3600
"""


QUEUE_PRIORITY_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      queue_priority: 2
"""


class TestQueuePriorityPayloads:
    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_create_payload_includes_queue_priority(self) -> None:
        routes = _mock_graphless_pipeline_apply_routes([], create=True)
        config = parse_apply_documents(QUEUE_PRIORITY_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert create_payload["queue_priority"] == 2
        created = PipelineCreate.model_validate(create_payload)
        assert created.queue_priority == 2

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_patch_payload_includes_queue_priority(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_graphless_pipeline_apply_routes([existing], update=True)
        config = parse_apply_documents(QUEUE_PRIORITY_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert [e["name"] for e in report["updated"] if e["kind"] == "pipeline"] == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert patch_payload["queue_priority"] == 2
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.queue_priority == 2


class TestQueueTimeoutPayloads:
    """FAR-1883: queue_timeout_seconds must be parsed, planned, and SENT.

    The REST PipelineCreate/PipelineUpdate models declare the field, so the
    convergence tests round-trip the sent payload through the REAL request
    model and rebuild the stored row from its ``model_dump(exclude_unset=True)``
    output. That proves the server model carries the value rather than silently
    dropping it — the drift-free re-plan below fails if the REST field is ever
    removed again. Without the CLI threading, ``farna-control apply`` could not set a
    bounded capacity-queue timeout at all.
    """

    @respx.mock
    def test_create_payload_includes_queue_timeout(self) -> None:
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(QUEUE_TIMEOUT_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert create_payload["queue_timeout_seconds"] == 3600
        created = PipelineCreate.model_validate(create_payload)
        assert created.queue_timeout_seconds == 3600

    @respx.mock
    def test_patch_payload_includes_queue_timeout(self) -> None:
        """A live row without the override drifts, and the PATCH carries it."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(QUEUE_TIMEOUT_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert patch_payload["queue_timeout_seconds"] == 3600
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.queue_timeout_seconds == 3600

    @respx.mock
    def test_double_apply_with_queue_timeout_converges(self) -> None:
        """Prove-the-fix: plan 'updated' against a row lacking the override;
        after the payload builder sends the value, re-planning against the
        stored value reports 'unchanged' (no perpetual drift).

        The stored row is rebuilt from the REAL PipelineUpdate model's
        ``model_dump(exclude_unset=True)`` output, not the raw request body, so
        the assertion fails if the REST model ever silently drops the field."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate(
            {
                "workspace": "Default",
                "name": "sample",
                "description": "Sample pipeline",
                "max_concurrent_runs": 3,
                "queue_timeout_seconds": 3600,
            }
        )
        current_row = _pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa")
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_current_with_pipelines([dict(current_row)])
        config = parse_apply_documents(QUEUE_TIMEOUT_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["queue_timeout_seconds"] == 3600
        update = PipelineUpdate.model_validate(sent)
        assert update.queue_timeout_seconds == 3600

        # Server stores what the REAL request model parses (PATCH exclude_unset
        # merge semantics). If the REST field were missing the validated dump
        # would omit the key, the stored value would stay absent, and this
        # second plan would still report 'updated'.
        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"

    @respx.mock
    def test_omitted_queue_timeout_patches_null_and_still_converges(self) -> None:
        """Unconditional semantics: an OMITTED key means null (never expire),
        and a live row carrying a UI-set timeout therefore plans as drift and is
        cleared."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "description": "Sample pipeline", "max_concurrent_runs": 3})
        current_row = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        current_row["queue_timeout_seconds"] = 7200
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_current_with_pipelines([current_row])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["queue_timeout_seconds"] is None
        update = PipelineUpdate.model_validate(sent)
        assert "queue_timeout_seconds" in update.model_dump(exclude_unset=True)

        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"


class TestLostRunPolicyPayloads:
    """FAR-1626: lost_run_policy / lost_run_requeue_limit are parsed, planned
    and sent on create and update, and round-trip through the real models."""

    def test_managed_view_defaults_to_fail_and_one(self) -> None:
        from farna.cli.apply.models import PipelineEntity

        entity = PipelineEntity.model_validate({"workspace": "Default", "name": "sample"})
        assert entity.managed_view()["lost_run_policy"] == "fail"
        assert entity.managed_view()["lost_run_requeue_limit"] == 1

    def test_invalid_policy_and_limit_are_rejected(self) -> None:
        from pydantic import ValidationError

        from farna.cli.apply.models import PipelineEntity

        with pytest.raises(ValidationError):
            PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "lost_run_policy": "retry"})
        with pytest.raises(ValidationError):
            PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "lost_run_requeue_limit": 6})

    def test_boolean_limit_is_rejected_at_config_load(self) -> None:
        """YAML/JSON ``true`` must not coerce to the integer 1."""
        from pydantic import ValidationError

        from farna.cli.apply.loader import ApplyLoadError
        from farna.cli.apply.models import PipelineEntity

        with pytest.raises(ValidationError):
            PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "lost_run_requeue_limit": True})
        with pytest.raises(ApplyLoadError, match="lost_run_requeue_limit"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      lost_run_requeue_limit: true
"""
            )

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_requeue_policy_is_sent_and_converges(self) -> None:
        from farna.cli.apply.plan import plan_entity

        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      lost_run_policy: requeue
      lost_run_requeue_limit: 3
"""
        )
        entity = config.entities.pipelines[0]
        assert entity.managed_view()["lost_run_policy"] == "requeue"
        assert entity.managed_view()["lost_run_requeue_limit"] == 3

        current_row = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_pipeline_apply_routes([current_row], writes=True, stub_agents=False, stub_create=False)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["lost_run_policy"] == "requeue"
        assert sent["lost_run_requeue_limit"] == 3
        update = PipelineUpdate.model_validate(sent)
        assert update.lost_run_policy == "requeue"
        assert update.lost_run_requeue_limit == 3

        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_omitted_policy_sends_defaults_and_converges(self) -> None:
        from farna.cli.apply.plan import plan_entity

        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        entity = config.entities.pipelines[0]
        current_row = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        current_row["lost_run_policy"] = "requeue"
        current_row["lost_run_requeue_limit"] = 4
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_pipeline_apply_routes([current_row], writes=True, stub_agents=False, stub_create=False)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert sent["lost_run_policy"] == "fail"
        assert sent["lost_run_requeue_limit"] == 1
        update = PipelineUpdate.model_validate(sent)
        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"


RUNTIME_LIMITS_TEXT = """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
      max_concurrent_runs: 3
      node_timeout_seconds: 600
      max_duration_seconds: 7200
"""


class TestRuntimeLimitPayloads:
    """FAR-1294: node_timeout_seconds / max_duration_seconds must be parsed,
    planned, and SENT on both the create and the update payload.

    Both columns are NOT NULL (server defaults 300 / 3600) and the REST
    PipelineUpdate rejects an explicit null for either, so the fields are
    managed ONLY when the config declares them: an omitted key must leave a
    UI/API-tuned value untouched instead of 422-ing mid-apply. The tests
    round-trip the sent payloads through the REAL request models and rebuild
    the stored row from ``model_dump(exclude_unset=True)``, so a future
    removal of either REST field fails here instead of silently dropping the
    value.
    """

    @respx.mock
    def test_create_payload_includes_runtime_limits(self) -> None:
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(RUNTIME_LIMITS_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert create_payload["node_timeout_seconds"] == 600
        assert create_payload["max_duration_seconds"] == 7200
        created = PipelineCreate.model_validate(create_payload)
        assert created.node_timeout_seconds == 600
        assert created.max_duration_seconds == 7200

    @respx.mock
    def test_patch_payload_includes_runtime_limits(self) -> None:
        """A live row carrying other limits drifts, and the PATCH carries both
        declared values."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["node_timeout_seconds"] = 1800
        existing["max_duration_seconds"] = 21600
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(RUNTIME_LIMITS_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert patch_payload["node_timeout_seconds"] == 600
        assert patch_payload["max_duration_seconds"] == 7200
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.node_timeout_seconds == 600
        assert update.max_duration_seconds == 7200

    @respx.mock
    def test_double_apply_with_runtime_limits_converges(self) -> None:
        """Prove-the-fix: plan 'updated' against a row with different limits;
        after the payload builder sends them, re-planning against the stored
        values reports 'unchanged' (no perpetual drift)."""
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.plan import plan_entity

        entity = PipelineEntity.model_validate(
            {
                "workspace": "Default",
                "name": "sample",
                "description": "Sample pipeline",
                "max_concurrent_runs": 3,
                "node_timeout_seconds": 600,
                "max_duration_seconds": 7200,
            }
        )
        current_row = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        current_row["node_timeout_seconds"] = 1800
        current_row["max_duration_seconds"] = 21600
        first = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), current_row)
        assert first.status == "updated"

        routes = _mock_current_with_pipelines([dict(current_row)])
        config = parse_apply_documents(RUNTIME_LIMITS_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        sent = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(sent)
        assert update.model_dump(exclude_unset=True)["node_timeout_seconds"] == 600
        assert update.model_dump(exclude_unset=True)["max_duration_seconds"] == 7200

        stored = dict(current_row)
        stored.update(update.model_dump(exclude_unset=True))
        second = plan_entity("pipeline", "sample", entity.managed_view(workspace_id=_WORKSPACE_ID), stored)
        assert second.status == "unchanged"

    @respx.mock
    def test_omitted_limits_leave_live_values_untouched(self) -> None:
        """Opt-in semantics: a config that declares neither limit writes
        neither key (an explicit null would be rejected by PipelineUpdate), so
        a UI-tuned node timeout / duration cap survives the apply untouched."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["node_timeout_seconds"] = 1800
        existing["max_duration_seconds"] = 21600
        routes = _mock_current_with_pipelines([existing])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert routes["pipeline_patch"].call_count == 0

    @respx.mock
    def test_declared_limits_absent_from_create_payload_when_omitted(self) -> None:
        """A created pipeline takes the server defaults (300 / 3600) — the
        create payload carries neither key, so no null can reach the columns the
        platform refuses to null."""
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        create_payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert "node_timeout_seconds" not in create_payload
        assert "max_duration_seconds" not in create_payload
        created = PipelineCreate.model_validate(create_payload)
        assert created.node_timeout_seconds == 300
        assert created.max_duration_seconds == 3600

    @pytest.mark.parametrize("field", ["node_timeout_seconds", "max_duration_seconds"])
    def test_rest_update_model_rejects_null_runtime_limit(self, field: str) -> None:
        """The invariant the opt-in design rests on, pinned on the REST side:
        PipelineUpdate refuses an explicit null for both, so a config that
        declared one could never be applied. If this ever stops raising, the
        entity's null rejection should be revisited (it would be a
        config-load failure for a value the platform accepts)."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            PipelineUpdate.model_validate({field: None})

    def test_cli_bounds_match_the_rest_create_model(self) -> None:
        """Bounds are mirrored by hand from the API, so pin the floor on both
        sides: 0 is rejected by the CLI entity and by PipelineCreate, 1 is
        accepted by both. A bound added on one side only would show up as a
        mid-apply 422 otherwise."""
        from pydantic import ValidationError

        from farna.cli.apply.models import PipelineEntity

        for field in ("node_timeout_seconds", "max_duration_seconds"):
            with pytest.raises(ValidationError):
                PipelineEntity.model_validate({"workspace": "Default", "name": "sample", field: 0})
            with pytest.raises(ValidationError):
                PipelineCreate.model_validate({"name": "sample", field: 0})
        assert PipelineEntity.model_validate({"workspace": "Default", "name": "sample", "node_timeout_seconds": 1}).node_timeout_seconds == 1
        assert PipelineCreate.model_validate({"name": "sample", "max_duration_seconds": 1}).max_duration_seconds == 1

    def test_yaml_boolean_limit_fails_to_load(self) -> None:
        """The real config path: YAML 1.1 parses ``on`` as True, which must
        fail the load instead of becoming a one-second kill switch."""
        from farna.cli.apply.loader import ApplyLoadError

        with pytest.raises(ApplyLoadError, match="not a boolean"):
            parse_apply_documents(
                """
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: Default
      max_duration_seconds: on
"""
            )


class TestGraphSecretEnvVarConvergence:
    """FAR-1181 review (MAJOR) / FAR-1232: read-path masking must not make
    declarative apply drift forever on graph env_vars.

    The server masks stored credentials on read, so hashing the declared
    credential against the masked stored value would report ``updated`` on
    every run and re-PATCH the graph each time. Both sides are redacted
    symmetrically before hashing; the write payload keeps the declared values.
    """

    @respx.mock
    def test_masked_graph_secret_env_var_reports_unchanged(self) -> None:
        """A masked stored credential plans unchanged against a matching
        declaration (restored after the FAR-1232 signature change)."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines([existing], graphs={"sample": _MASKED_SECRET_GRAPH})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        assert not report["blocked"]
        assert not report["failed"]
        assert [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"] == ["sample"]
        assert not report["updated"]

    @respx.mock
    def test_masked_graph_secret_env_var_does_not_re_patch_graph(self) -> None:
        """Top-level drift still PATCHes, but the unchanged graph is omitted —
        a masked credential must not churn a snapshot on every run."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["max_concurrent_runs"] = 5
        routes = _mock_current_with_pipelines([existing], graphs={"sample": _MASKED_SECRET_GRAPH})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert [e["name"] for e in report["updated"] if e["kind"] == "pipeline"] == ["sample"]
        assert routes["pipeline_patch"].call_count == 1
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        assert "graph_json" not in patch_payload

    @respx.mock
    def test_non_secret_graph_env_drift_still_patches_graph(self) -> None:
        """Redacting secret-shaped entries must not hide a REAL change: a
        non-secret env value difference still writes the graph."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        drifted = dict(_MASKED_SECRET_GRAPH)
        drifted_node = dict(drifted["nodes"][0])
        drifted_node["env_vars"] = {"FARNA_CONTROL_USERS": "••••••", "LOG_LEVEL": "info"}
        drifted["nodes"] = [drifted_node]
        routes = _mock_current_with_pipelines([existing], graphs={"sample": drifted})
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        updated = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated == ["sample"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None

    @respx.mock
    def test_created_graph_secret_env_var_writes_declared_value(self) -> None:
        """The write path is NOT redacted: a newly-created pipeline's graph
        PATCH carries the real declared credential (only the hash redacts)."""
        routes = _mock_current_with_pipelines([])
        config = parse_apply_documents(_GRAPH_SECRET_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        patch_payload = json.loads(routes["pipeline_patch"].calls.last.request.content)
        update = PipelineUpdate.model_validate(patch_payload)
        assert update.graph_json is not None
        env_vars = update.graph_json.nodes[0].env_vars
        assert env_vars is not None
        assert env_vars["FARNA_CONTROL_USERS"] == "admin:pw123"


class TestFailureIsolation:
    """Failure-injection: one pipeline failing must not abort the others."""

    def _two_pipeline_config_text(self) -> str:
        return "api_version: farna.dev/v1\nentities:\n  pipelines:\n    - name: first\n      workspace: Default\n      description: First\n    - name: second\n      workspace: Default\n      description: Second\n"

    @respx.mock
    def test_post_400_isolates_entity(self) -> None:
        report = self._run_isolated_http_case(400, "injected failure")
        failed = report["failed"]
        assert len(failed) == 1
        assert failed[0]["name"] == "first"
        assert [e["name"] for e in report["created"] if e["kind"] == "pipeline"] == ["second"]

    @respx.mock
    def test_post_500_isolates_entity(self) -> None:
        report = self._run_isolated_http_case(500, "boom")
        failed = report["failed"]
        assert len(failed) == 1
        assert failed[0]["name"] == "first"
        assert [e["name"] for e in report["created"] if e["kind"] == "pipeline"] == ["second"]

    @respx.mock
    def test_post_409_isolates_entity_with_hint(self) -> None:
        routes = _mock_current_with_pipelines([])
        routes["pipelines_post"].mock(
            side_effect=[
                httpx.Response(409, json={"detail": "duplicate name"}),
                httpx.Response(201, json=_pipeline_item("second", str(uuid.uuid4()))),
            ]
        )
        config = parse_apply_documents(self._two_pipeline_config_text())
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        failed = report["failed"]
        assert len(failed) == 1
        assert failed[0]["name"] == "first"
        assert "rerun to apply as update" in failed[0]["error"]
        assert [e["name"] for e in report["created"] if e["kind"] == "pipeline"] == ["second"]

    @respx.mock
    def test_connect_error_isolates_entity(self) -> None:
        routes = _mock_current_with_pipelines([])
        routes["pipelines_post"].mock(
            side_effect=[
                httpx.ConnectError("connection refused"),
                httpx.Response(201, json=_pipeline_item("second", str(uuid.uuid4()))),
            ]
        )
        config = parse_apply_documents(self._two_pipeline_config_text())
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        failed_names = [e["name"] for e in report["failed"]]
        assert failed_names == ["first"]
        created_names = [e["name"] for e in report["created"] if e["kind"] == "pipeline"]
        assert created_names == ["second"]

    @respx.mock
    def test_patch_failure_isolates_entity(self) -> None:
        first_id = "00000000-0000-0000-0000-0000000000aa"
        second_id = "00000000-0000-0000-0000-0000000000bb"
        first = dict(_pipeline_item("first", first_id))
        first["description"] = "First"
        second = dict(_pipeline_item("second", second_id))
        second["description"] = "Second"
        routes = _mock_current_with_pipelines([first, second])

        def _patch_by_id(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith(first_id):
                return httpx.Response(500, json={"detail": "patch boom"})
            return httpx.Response(200, json=second)

        routes["pipeline_patch"].mock(side_effect=_patch_by_id)
        config = parse_apply_documents("api_version: farna.dev/v1\nentities:\n  pipelines:\n    - name: first\n      workspace: Default\n      description: Updated first\n    - name: second\n      workspace: Default\n      description: Updated second\n")
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        failed_names = [e["name"] for e in report["failed"]]
        assert failed_names == ["first"]
        updated_names = [e["name"] for e in report["updated"] if e["kind"] == "pipeline"]
        assert updated_names == ["second"]

    def _run_isolated_http_case(self, status_code: int, detail: str) -> dict:
        routes = _mock_current_with_pipelines([])
        routes["pipelines_post"].mock(
            side_effect=[
                httpx.Response(status_code, json={"detail": detail}),
                httpx.Response(201, json=_pipeline_item("second", str(uuid.uuid4()))),
            ]
        )
        config = parse_apply_documents(self._two_pipeline_config_text())
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            return executor.run(config, dry_run=False)

    @respx.mock
    def test_one_failure_applies_sibling_and_exits_nonzero(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end through the CLI command: one pipeline's POST fails, the
        sibling still applies, and the process exit code is non-zero (the
        report's failed list gates the exit code via has_blockers)."""
        import click
        from click.testing import CliRunner

        from farna.cli.apply import register_apply

        monkeypatch.setenv("FARNA_CONTROL_URL", "https://api.test")
        monkeypatch.setenv("FARNA_CONTROL_API_KEY", "key")
        routes = _mock_current_with_pipelines([])
        routes["pipelines_post"].mock(
            side_effect=[
                httpx.Response(500, json={"detail": "injected failure"}),
                httpx.Response(201, json=_pipeline_item("second", str(uuid.uuid4()))),
            ]
        )
        config_path = tmp_path / "config.yaml"
        config_path.write_text(self._two_pipeline_config_text(), encoding="utf-8")
        group = click.Group("test")
        register_apply(group)
        runner = CliRunner()
        result = runner.invoke(group, ["apply", "-f", str(config_path), "--output", "json"])
        assert result.exit_code == 1, result.output
        parsed = json.loads(result.output)
        failed_names = [e["name"] for e in parsed["failed"]]
        assert failed_names == ["first"]
        created_names = [e["name"] for e in parsed["created"] if e["kind"] == "pipeline"]
        assert created_names == ["second"]


class TestGraphlessUpdateDoesNotDriftOnGraph:
    @respx.mock
    def test_graphless_config_is_unchanged_even_with_ui_graph(self) -> None:
        """The declared graph-less config never manages the graph: a stored
        (UI-authored) graph causes no update churn."""
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        _mock_current_with_pipelines([existing])
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        unchanged = [e["name"] for e in report["unchanged"] if e["kind"] == "pipeline"]
        assert unchanged == ["sample"]
        assert not report["updated"]


class TestMixedKindsPhaseOrder:
    @respx.mock
    def test_backend_pipeline_and_schema_report_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The report keeps phase order: schemas -> model_backends -> pipelines."""
        monkeypatch.setenv("SK", "resolved-secret")
        _mock_current_with_pipelines([])
        respx.post("https://api.test/api/v1/model-backends").mock(return_value=httpx.Response(201, json=_backend_item("openai", "openai")))
        respx.post(re.compile(r"https://api\.test/api/v1/model-backends/[0-9a-f-]+/health-check")).mock(return_value=httpx.Response(200, json={"status": "ok", "detail": None, "checked_at": "2026-01-01T00:00:00Z"}))
        respx.post("https://api.test/api/v1/schemas").mock(return_value=httpx.Response(201, json=_schema_item("alpha", None)))
        config = parse_apply_documents(
            """
api_version: farna.dev/v1
entities:
  schemas:
    - name: alpha
      description: Alpha schema
  model_backends:
    - name: openai
      display_name: OpenAI
      provider: openai
      model_id: gpt-x
      api_key: ${env:SK}
  pipelines:
    - name: sample
      workspace: Default
      description: Sample pipeline
"""
        )
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        created_kinds = [e["kind"] for e in report["created"] if e["name"] in ("alpha", "openai", "sample")]
        assert created_kinds == ["schema", "model_backend", "pipeline"]
        assert not report["failed"]


_RELEASE_WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"


def _workspace_config(workspace: str) -> str:
    return f"""
api_version: farna.dev/v1
entities:
  pipelines:
    - name: sample
      workspace: {workspace}
      description: Sample pipeline
      max_concurrent_runs: 3
"""


class TestPipelineWorkspaceDeclaration:
    """FAR-3746 / ADR 077 §10: pipeline apply requires an explicit workspace."""

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_create_payload_sends_resolved_workspace_id_from_name(self) -> None:
        routes = _mock_pipeline_apply_routes([], writes=True, agents=False, patch=False)
        config = parse_apply_documents(_workspace_config("Default"))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        assert routes["pipelines_post"].call_count == 1
        payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert payload["workspace_id"] == _WORKSPACE_ID
        PipelineCreate.model_validate(payload)

    @respx.mock
    @pytest.mark.transport_exempt_write_headers
    def test_create_resolves_a_non_default_workspace_name(self) -> None:
        routes = _mock_pipeline_apply_routes(
            [],
            writes=True,
            workspaces=[{"id": _RELEASE_WORKSPACE_ID, "name": "Release"}],
            agents=False,
            patch=False,
        )
        config = parse_apply_documents(_workspace_config("Release"))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        assert not report["failed"]
        payload = json.loads(routes["pipelines_post"].calls.last.request.content)
        assert payload["workspace_id"] == _RELEASE_WORKSPACE_ID

    @respx.mock
    def test_unresolved_workspace_blocks_before_create(self) -> None:
        _mock_pipeline_apply_routes([], agents=False)
        config = parse_apply_documents(_workspace_config("Missing"))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "does not resolve to a workspace" in blocked[0]["reason"]
        assert not report["created"]

    @respx.mock
    def test_declared_workspace_mismatch_blocks_existing_pipeline(self) -> None:
        existing = dict(_pipeline_item("sample", "00000000-0000-0000-0000-0000000000aa"))
        existing["workspace_id"] = _RELEASE_WORKSPACE_ID
        _mock_pipeline_apply_routes([existing], agents=False)
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "cannot move a pipeline between workspaces" in blocked[0]["reason"]
        assert not report["updated"]

    def test_resolve_workspace_id_accepts_case_insensitive_name_and_uuid(self) -> None:
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        current_entities = {
            "workspace_ids_by_name": {"default": _WORKSPACE_ID},
            "workspace_ids_by_id": {_WORKSPACE_ID: _WORKSPACE_ID},
        }
        by_name = PipelineEntity.model_validate({"name": "sample", "workspace": "DEFAULT"})
        by_uuid = PipelineEntity.model_validate({"name": "sample", "workspace": _WORKSPACE_ID.upper()})
        assert resolve_workspace_id(by_name, current_entities) == _WORKSPACE_ID
        assert resolve_workspace_id(by_uuid, current_entities) == _WORKSPACE_ID

    def test_resolve_workspace_id_surfaces_fetch_error(self) -> None:
        from farna.cli.apply.models import ApplyEntityResolutionError, PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        entity = PipelineEntity.model_validate({"name": "sample", "workspace": "Default"})
        with pytest.raises(ApplyEntityResolutionError, match="cannot resolve workspace"):
            resolve_workspace_id(entity, {"workspaces_error": "GET /workspaces failed with HTTP 500"})

    def test_resolve_workspace_id_resolves_plain_name(self) -> None:
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        entity = PipelineEntity.model_validate({"name": "sample", "workspace": "Default"})
        current_entities = {
            "workspace_ids_by_name": {"default": _WORKSPACE_ID},
            "workspace_ids_by_id": {_WORKSPACE_ID: _WORKSPACE_ID},
        }
        assert resolve_workspace_id(entity, current_entities) == _WORKSPACE_ID

    def test_resolve_workspace_id_resolves_uuid(self) -> None:
        from farna.cli.apply.models import PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        entity = PipelineEntity.model_validate({"name": "sample", "workspace": _WORKSPACE_ID})
        current_entities = {
            "workspace_ids_by_name": {"default": _WORKSPACE_ID},
            "workspace_ids_by_id": {_WORKSPACE_ID: _WORKSPACE_ID},
        }
        assert resolve_workspace_id(entity, current_entities) == _WORKSPACE_ID

    def test_resolve_workspace_id_rejects_duplicate_name(self) -> None:
        from farna.cli.apply.models import ApplyEntityResolutionError, PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        entity = PipelineEntity.model_validate({"name": "sample", "workspace": "Default"})
        current_entities = {
            "workspace_ids_by_name": {},
            "workspace_ids_by_id": {_WORKSPACE_ID: _WORKSPACE_ID},
            "ambiguous_workspace_names": {"default": 2},
        }
        with pytest.raises(ApplyEntityResolutionError, match="ambiguous name, 2 matches"):
            resolve_workspace_id(entity, current_entities)

    def test_resolve_workspace_id_rejects_duplicate_id(self) -> None:
        from farna.cli.apply.models import ApplyEntityResolutionError, PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        entity = PipelineEntity.model_validate({"name": "sample", "workspace": _WORKSPACE_ID})
        current_entities = {
            "workspace_ids_by_name": {},
            "workspace_ids_by_id": {},
            "ambiguous_workspace_ids": {_WORKSPACE_ID: 2},
        }
        with pytest.raises(ApplyEntityResolutionError, match="ambiguous id, 2 matches"):
            resolve_workspace_id(entity, current_entities)

    def test_resolve_workspace_id_rejects_name_uuid_cross_ambiguity(self) -> None:
        from farna.cli.apply.models import ApplyEntityResolutionError, PipelineEntity
        from farna.cli.apply.pipeline_apply import resolve_workspace_id

        workspace_a_id = _RELEASE_WORKSPACE_ID
        shared_value = "33333333-3333-3333-3333-333333333333"
        current_entities = {
            "workspace_ids_by_name": {shared_value: workspace_a_id},
            "workspace_ids_by_id": {shared_value: shared_value},
        }
        entity = PipelineEntity.model_validate({"name": "sample", "workspace": shared_value})
        with pytest.raises(ApplyEntityResolutionError, match="is ambiguous") as exc_info:
            resolve_workspace_id(entity, current_entities)
        message = str(exc_info.value)
        assert "by name" in message
        assert "by id" in message

    @respx.mock
    def test_duplicate_workspace_names_are_reported_and_block_pipeline(self) -> None:
        other_id = "22222222-2222-2222-2222-222222222222"
        _mock_pipeline_apply_routes(
            [],
            workspaces=[{"id": _WORKSPACE_ID, "name": "Default"}, {"id": other_id, "name": "default"}],
            agents=False,
        )
        config = parse_apply_documents(_workspace_config("Default"))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            current = executor.fetch_current(config)
            report = executor.run(config, dry_run=False)
        assert current["ambiguous_workspace_names"] == {"default": 2}
        assert "default" not in current["workspace_ids_by_name"]
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "ambiguous name, 2 matches" in blocked[0]["reason"]
        assert not report["created"]

    @respx.mock
    def test_duplicate_workspace_ids_are_reported_and_block_pipeline(self) -> None:
        _mock_pipeline_apply_routes(
            [],
            workspaces=[{"id": _WORKSPACE_ID, "name": "Default"}, {"id": _WORKSPACE_ID, "name": "Copy"}],
            agents=False,
        )
        config = parse_apply_documents(_workspace_config(_WORKSPACE_ID))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            current = executor.fetch_current(config)
            report = executor.run(config, dry_run=False)
        assert current["ambiguous_workspace_ids"] == {_WORKSPACE_ID: 2}
        assert _WORKSPACE_ID not in current["workspace_ids_by_id"]
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "ambiguous id, 2 matches" in blocked[0]["reason"]
        assert not report["created"]

    @respx.mock
    def test_workspace_name_matching_another_workspace_uuid_blocks_pipeline(self) -> None:
        _mock_pipeline_apply_routes(
            [],
            workspaces=[{"id": _WORKSPACE_ID, "name": _RELEASE_WORKSPACE_ID}, {"id": _RELEASE_WORKSPACE_ID, "name": "Release"}],
            agents=False,
        )
        config = parse_apply_documents(_workspace_config(_RELEASE_WORKSPACE_ID))
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=False)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "is ambiguous" in blocked[0]["reason"]
        assert "by name" in blocked[0]["reason"]
        assert "by id" in blocked[0]["reason"]
        assert not report["created"]

    @respx.mock
    def test_workspace_fetch_failure_blocks_pipeline_plan(self) -> None:
        respx.get("https://api.test/api/v1/schemas", params=_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/model-backends", params=_BACKENDS_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/workspaces", params=_LIST_PARAMS).respond(status_code=500, json={"detail": "workspace lookup down"})
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            report = executor.run(config, dry_run=True)
        blocked = [e for e in report["blocked"] if e["name"] == "sample"]
        assert len(blocked) == 1
        assert "cannot resolve workspace" in blocked[0]["reason"]
        assert "500" in blocked[0]["reason"]

    @respx.mock
    def test_workspace_lookup_skips_rows_without_id_or_name(self) -> None:
        respx.get("https://api.test/api/v1/schemas", params=_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/model-backends", params=_BACKENDS_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/pipelines", params=_LIST_PARAMS).respond(json={"items": [], "total": 0})
        respx.get("https://api.test/api/v1/workspaces", params=_LIST_PARAMS).respond(json={"items": [{"name": "NoId"}, {"id": _RELEASE_WORKSPACE_ID}], "total": 2})
        config = parse_apply_documents(GRAPHLESS_CONFIG_TEXT)
        with httpx.Client() as client:
            executor = ApplyExecutor("https://api.test", "key", client=client)
            current = executor.fetch_current(config)
        assert current["workspace_ids_by_id"] == {_RELEASE_WORKSPACE_ID: _RELEASE_WORKSPACE_ID}
        assert not current["workspace_ids_by_name"]
        assert current["workspaces_error"] is None
