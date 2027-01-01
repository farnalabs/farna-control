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
from typing import Any, ClassVar

import pytest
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

    def test_pipeline_declares_default_workspace(self) -> None:
        assert _pipeline().workspace == "Default"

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
            assert not binding.data["repo"]
            assert not binding.data["sha"]
            assert not binding.data["branch"]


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

    def test_missing_verdict_is_terminal_before_routing(self) -> None:
        from farna.core.pipeline_engine.node_runner import (
            OutputSchemaValidationError,
            _validate_against_schema,
        )

        gate = _nodes_by_label(_pipeline())["Verdict gate"]
        schema = gate.output_schema_json
        assert schema is not None
        assert schema.get("required") == ["verdict"]
        # The real gate path validates against this schema before any edge is
        # evaluated. A required-field violation raises even in lenient mode, so
        # a missing verdict terminalises the node and neither publish node runs.
        with pytest.raises(OutputSchemaValidationError):
            _validate_against_schema({"reason": "no verdict"}, schema, mode="lenient")

    def test_empty_verdict_is_warn_only_and_routes_to_failure(self) -> None:
        from farna.core.pipeline_engine.node_runner import _validate_against_schema

        edges = self._gate_edges()
        gate = _nodes_by_label(_pipeline())["Verdict gate"]
        schema = gate.output_schema_json
        assert schema is not None
        # A present-but-invalid value is a non-required (enum) violation, which
        # is warning-only under lenient mode, so it reaches the failure edge.
        _validate_against_schema({"verdict": ""}, schema, mode="lenient")
        state: dict[str, Any] = {"output": {"verdict": ""}}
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


class TestRealApplyPath:
    """The doc's config must survive the SAME normalisation a real apply runs.

    ``ApplyConfig`` alone is lenient: the real apply path re-validates every node
    through the API ``PipelineGraphNode`` model (``_normalized_node``) and the
    shared sandbox managed-inputs validator, both of which can reject a shape the
    declarative model accepts. A config that only passes ``ApplyConfig`` would
    install nothing, so pin both seams here.
    """

    def test_every_node_normalises_through_the_real_apply_model(self) -> None:
        from farna.cli.apply.pipeline_apply import _normalized_node

        for node in _nodes_by_label(_pipeline()).values():
            normalised = _normalized_node(node.api_node_payload())
            assert normalised["node_type"] == node.node_type

    def test_sandbox_gate_passes_managed_inputs_validation(self) -> None:
        from farna.cli.apply.pipeline_apply import _normalized_node
        from farna.core.pipeline_engine.sandbox_mode import (
            _validate_sandbox_managed_inputs_config,
        )

        gate = _nodes_by_label(_pipeline())["Verdict gate"]
        normalised = _normalized_node(gate.api_node_payload())
        # The recipe clones a repository whose URL arrives in the trigger
        # payload, so it deliberately declares no managed workspace inputs and
        # the validator short-circuits on the absent key. Pin that intent: a
        # future edit that adds managed inputs (which rule (a) would reject
        # alongside the literal git clone in agent_commands) fails here.
        assert normalised["node_type"] == "sandbox_agent"
        assert not normalised["workspace_inputs"]
        # Raises ValueError if the recipe drifts into a managed-input shape the
        # real apply rejects; it returns None when the shape is accepted.
        # Assert the pass explicitly rather than relying on the absence of an
        # exception.
        assert _validate_sandbox_managed_inputs_config(normalised) is None

        # Prove the seam has teeth: a managed-inputs shape the real apply rejects
        # (a dest that escapes /home/user/) must raise, so the pass above is a
        # real validation and not a no-op import. The gate's own agent_commands
        # carry a literal ``git clone`` (tolerated only while it declares no
        # managed inputs), so the control drops it to reach the dest check.
        drifted = {
            **normalised,
            "agent_commands": ["echo verdict"],
            "workspace_inputs": [{"url": "https://github.com/o/r.git", "ref": {"kind": "branch"}, "dest": "/tmp/escape"}],
        }
        with pytest.raises(ValueError, match="outside /home/user/"):
            _validate_sandbox_managed_inputs_config(drifted)


class TestConnectorPayloadMerge:
    """The empty repo/sha/branch slots in ``data`` are load-bearing.

    The engine's ``_connector_inputs`` routes a run-input key into ``data`` only
    when the binding already declares that key, otherwise into ``filters``. The
    publish nodes rely on the empty placeholders so the trigger payload lands in
    ``data`` where ``commit_status`` reads it. Assert against the real merge.
    """

    _RUN_INPUT: ClassVar[dict[str, Any]] = {
        "repo": "octo/repo",
        "sha": "0123456789abcdef",
        "branch": "main",
        "pr_number": 7,
    }

    def test_publish_payload_lands_in_data_not_filters(self) -> None:
        from farna.core.pipeline_engine.node_runner import _connector_inputs

        for label in _PUBLISH_LABELS:
            binding = _nodes_by_label(_pipeline())[label].connector_binding
            assert binding is not None
            _resource, filters, data = _connector_inputs(
                binding.model_dump(mode="json"),
                {"run_context": {"input": self._RUN_INPUT}},
            )
            assert data["repo"] == self._RUN_INPUT["repo"]
            assert data["sha"] == self._RUN_INPUT["sha"]
            assert data["branch"] == self._RUN_INPUT["branch"]
            assert "pr_number" not in data
            assert filters["pr_number"] == self._RUN_INPUT["pr_number"]
