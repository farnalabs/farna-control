"""Validate the GitHub PR verdict recipe document (FAR-2862).

``docs/github-pr-verdict-recipe.md`` ships a declarative ``farna-control apply``
config. This module extracts that config and loads it through the real
``ApplyConfig`` model, so the document cannot drift into a shape the product
would reject, and it evaluates the recipe's branch conditions with the same
JMESPath evaluator the pipeline engine uses.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from farna.cli.apply.models import (
    ApplyConfig,
    ApplyGraphConnectorBinding,
    ApplyGraphNode,
    PipelineEntity,
    TriggerEntity,
)
from farna.connectors.github import REQUIRED_CHECK_CONTEXT
from farna.core.pipeline_engine.jmespath_eval import evaluate_jmespath_condition

_REPO_ROOT = Path(__file__).resolve().parents[4]
_DOC_PATH = _REPO_ROOT / "docs" / "github-pr-verdict-recipe.md"
_YAML_FENCE = re.compile(r"```yaml\n(.*?)```", re.DOTALL)

_PUBLISH_LABELS = ("Publish success", "Publish failure")


def _doc_text() -> str:
    return _DOC_PATH.read_text(encoding="utf-8")


def _config() -> ApplyConfig:
    blocks = _YAML_FENCE.findall(_doc_text())
    assert len(blocks) == 1, f"expected exactly one yaml block in the recipe, found {len(blocks)}"
    return ApplyConfig.model_validate(yaml.safe_load(blocks[0]))


def _pipeline() -> PipelineEntity:
    pipelines = _config().entities.pipelines
    assert len(pipelines) == 1, f"expected one pipeline, found {len(pipelines)}"
    return pipelines[0]


def _nodes_by_label(pipeline: PipelineEntity) -> dict[str, ApplyGraphNode]:
    graph = pipeline.graph
    assert graph is not None, "recipe pipeline must declare a graph"
    return {node.label or "": node for node in graph.nodes}


def _trigger() -> TriggerEntity:
    triggers = _config().entities.triggers
    assert len(triggers) == 1, f"expected one trigger, found {len(triggers)}"
    return triggers[0]


class TestRecipeConfigLoads:
    def test_doc_has_one_apply_config(self) -> None:
        assert _config().api_version == "farna.dev/v1"

    def test_trigger_targets_the_declared_pipeline(self) -> None:
        assert _trigger().pipeline == _pipeline().name

    def test_doc_uses_no_em_dash(self) -> None:
        assert "\u2014" not in _doc_text()


class TestPullRequestTrigger:
    def test_trigger_is_a_pull_request_webhook(self) -> None:
        trigger = _trigger()
        assert trigger.trigger_type == "webhook"
        assert "pull_request" in trigger.config_json["accepted_events"]

    def test_trigger_fires_on_open_and_synchronise(self) -> None:
        actions = set(_trigger().config_json["event_filters"]["action"])
        assert {"opened", "synchronize"} <= actions

    def test_payload_maps_head_sha_and_base_branch(self) -> None:
        mapping = _trigger().config_json["payload_mapping"]
        assert mapping["sha"] == "pull_request.head.sha"
        assert mapping["branch"] == "pull_request.base.ref"
        assert mapping["repo"] == "repository.full_name"


class TestPublishNodes:
    def _publish_bindings(self) -> list[ApplyGraphConnectorBinding]:
        nodes = _nodes_by_label(_pipeline())
        bindings: list[ApplyGraphConnectorBinding] = []
        for label in _PUBLISH_LABELS:
            binding = nodes[label].connector_binding
            assert binding is not None, f"{label} must bind a connector"
            bindings.append(binding)
        return bindings

    def test_publish_nodes_write_commit_status(self) -> None:
        for binding in self._publish_bindings():
            assert binding.operation == "write"
            assert binding.resource == "commit_status"

    def test_publish_nodes_use_the_required_context(self) -> None:
        for binding in self._publish_bindings():
            assert binding.data["context"] == REQUIRED_CHECK_CONTEXT

    def test_publish_nodes_cover_both_verdict_states(self) -> None:
        states = sorted(binding.data["state"] for binding in self._publish_bindings())
        assert states == ["failure", "success"]

    def test_publish_data_declares_the_payload_override_slots(self) -> None:
        # The engine merges run input into data only for keys already in data,
        # so an undeclared repo/sha/branch would arrive in filters and the
        # commit_status write would fail for a missing value.
        for binding in self._publish_bindings():
            assert binding.data["repo"] == ""
            assert binding.data["sha"] == ""
            assert binding.data["branch"] == ""


class TestEnforcementRead:
    def test_enforcement_node_queries_branch_protection(self) -> None:
        node = _nodes_by_label(_pipeline())["Read required-check enforcement"]
        binding = node.connector_binding
        assert binding is not None
        assert binding.operation == "query"
        assert binding.resource == "branch_protection"
        assert binding.filters["context"] == REQUIRED_CHECK_CONTEXT


class TestVerdictBranch:
    def _gate_edges(self) -> dict[str, Any]:
        pipeline = _pipeline()
        graph = pipeline.graph
        assert graph is not None
        nodes = _nodes_by_label(pipeline)
        gate = nodes["Verdict gate"]
        outgoing = [edge for edge in graph.edges if edge.source_node_id == gate.id]
        assert outgoing, "the verdict gate must have outgoing edges"
        targets = {str(edge.target_node_id): edge for edge in outgoing}
        return {
            "success": targets[str(nodes["Publish success"].id)],
            "failure": targets[str(nodes["Publish failure"].id)],
            "outgoing": outgoing,
        }

    def test_both_publish_nodes_are_conditional_targets(self) -> None:
        edges = self._gate_edges()
        assert edges["success"].edge_type == "conditional"
        assert edges["failure"].edge_type == "conditional"

    def test_no_normal_edge_bypasses_the_verdict(self) -> None:
        edges = self._gate_edges()
        normal = [edge for edge in edges["outgoing"] if edge.edge_type == "normal"]
        assert not normal, "a normal edge from the gate would bypass the verdict branch"

    def test_pass_verdict_routes_to_success(self) -> None:
        edges = self._gate_edges()
        state = {"output": {"verdict": "pass"}}
        assert evaluate_jmespath_condition(state, edges["success"].condition_expression)
        assert not evaluate_jmespath_condition(state, edges["failure"].condition_expression)

    def test_fail_verdict_routes_to_failure(self) -> None:
        edges = self._gate_edges()
        state = {"output": {"verdict": "fail"}}
        assert not evaluate_jmespath_condition(state, edges["success"].condition_expression)
        assert evaluate_jmespath_condition(state, edges["failure"].condition_expression)

    def test_missing_verdict_routes_to_failure(self) -> None:
        edges = self._gate_edges()
        state: dict[str, Any] = {"output": None}
        assert not evaluate_jmespath_condition(state, edges["success"].condition_expression)
        assert evaluate_jmespath_condition(state, edges["failure"].condition_expression)


class TestDocumentedPrerequisites:
    def test_doc_names_the_check_context(self) -> None:
        assert REQUIRED_CHECK_CONTEXT in _doc_text()

    def test_doc_documents_the_admin_bypass_caveat(self) -> None:
        assert "enforce_admins" in _doc_text()

    def test_doc_documents_both_token_permissions(self) -> None:
        text = _doc_text()
        assert "Commit statuses" in text
        assert "Administration" in text
