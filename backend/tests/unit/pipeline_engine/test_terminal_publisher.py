"""Unit tests for the terminal verdict publisher helpers (FAR-2888).

``terminal_publisher`` holds the PURE rules the hard-stop publish depends on:
which node a pipeline's ``run_context_defaults.terminal_verdict`` names, and
what the connector write looks like. The save-time validator and the run-time
publisher both call these, so the cases below pin the contract they share.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from farna.core.pipeline_engine.terminal_publisher import (
    DESCRIPTION_MAX_LENGTH,
    TERMINAL_VERDICT_KEY,
    TerminalVerdictConfigError,
    build_terminal_write_payload,
    describe_blocking_gate,
    resolve_terminal_verdict_target,
)

_INSTANCE_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_NODE_ID = "publish-verdict"


def _binding(**overrides: Any) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "instance_id": str(_INSTANCE_ID),
        "operation": "write",
        "resource": "commit_status",
        "data": {
            "repo": "",
            "sha": "",
            "state": "success",
            "context": "farna-control/verdict",
        },
    }
    binding.update(overrides)
    return binding


def _graph(*, node_type: str = "connector", binding: dict[str, Any] | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {"id": _NODE_ID, "node_type": node_type}
    if binding is not None:
        node["connector_binding"] = binding
    return {"nodes": [node]}


def _defaults(node_id: Any = _NODE_ID) -> dict[str, Any]:
    return {TERMINAL_VERDICT_KEY: {"node_id": node_id}}


class TestResolveTerminalVerdictTarget:
    def test_absent_config_returns_none(self) -> None:
        assert resolve_terminal_verdict_target(_graph(binding=_binding()), {}) is None

    def test_none_defaults_returns_none(self) -> None:
        assert resolve_terminal_verdict_target(_graph(binding=_binding()), None) is None

    def test_valid_config_returns_the_target(self) -> None:
        target = resolve_terminal_verdict_target(_graph(binding=_binding()), _defaults())

        assert target is not None
        assert target.node_id == _NODE_ID
        assert target.instance_id == _INSTANCE_ID
        assert target.resource == "commit_status"
        assert target.data["context"] == "farna-control/verdict"

    def test_non_object_config_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="must be an object"):
            resolve_terminal_verdict_target(_graph(binding=_binding()), {TERMINAL_VERDICT_KEY: ["publish-verdict"]})

    def test_missing_node_id_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="must be an object with a string node_id"):
            resolve_terminal_verdict_target(_graph(binding=_binding()), {TERMINAL_VERDICT_KEY: {}})

    def test_non_string_node_id_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="must be an object with a string node_id"):
            resolve_terminal_verdict_target(_graph(binding=_binding()), _defaults(node_id=7))

    def test_unknown_node_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="is not a node in the pipeline graph"):
            resolve_terminal_verdict_target(_graph(binding=_binding()), _defaults(node_id="missing"))

    def test_non_connector_node_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="only a connector node can publish"):
            resolve_terminal_verdict_target(_graph(node_type="agent", binding=_binding()), _defaults())

    def test_missing_binding_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="has no connector_binding"):
            resolve_terminal_verdict_target(_graph(), _defaults())

    def test_query_binding_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="only 'write' can publish"):
            resolve_terminal_verdict_target(_graph(binding=_binding(operation="query")), _defaults())

    def test_missing_instance_id_is_rejected(self) -> None:
        binding = _binding()
        del binding["instance_id"]

        with pytest.raises(TerminalVerdictConfigError, match="has no valid instance_id"):
            resolve_terminal_verdict_target(_graph(binding=binding), _defaults())

    @pytest.mark.parametrize("resource", [None, "", "pr"], ids=["missing", "empty", "not_commit_status"])
    def test_write_resource_that_is_not_commit_status_is_rejected(self, resource: Any) -> None:
        """The verdict is only ever forced into a commit-status write. A missing
        or unrelated write resource (for example ``pr``) is refused so a verdict
        is never injected into a write that does not understand ``state``."""
        binding = _binding()
        if resource is None:
            del binding["resource"]
        else:
            binding["resource"] = resource

        with pytest.raises(TerminalVerdictConfigError, match="only supported verdict resource is 'commit_status'"):
            resolve_terminal_verdict_target(_graph(binding=binding), _defaults())

    def test_unparseable_instance_id_is_rejected(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="has no valid instance_id"):
            resolve_terminal_verdict_target(_graph(binding=_binding(instance_id="not-a-uuid")), _defaults())

    def test_graph_without_nodes_is_treated_as_empty(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="is not a node in the pipeline graph"):
            resolve_terminal_verdict_target({"nodes": "nope"}, _defaults())

    def test_non_dict_graph_is_treated_as_empty(self) -> None:
        with pytest.raises(TerminalVerdictConfigError, match="is not a node in the pipeline graph"):
            resolve_terminal_verdict_target(None, _defaults())


class TestBuildTerminalWritePayload:
    def _target(self) -> Any:
        target = resolve_terminal_verdict_target(
            _graph(binding=_binding()),
            _defaults(),
        )
        assert target is not None
        return target

    def test_forces_failure_and_names_the_gate(self) -> None:
        payload = build_terminal_write_payload(
            self._target(),
            run_input={"repo": "acme/thing", "sha": "abc123"},
            error_detail="check 'no-secrets' blocked the run",
        )

        assert payload.resource == "commit_status"
        assert payload.data["state"] == "failure"
        assert payload.data["repo"] == "acme/thing"
        assert payload.data["sha"] == "abc123"
        assert payload.data["context"] == "farna-control/verdict"
        assert "no-secrets" in payload.data["description"]

    def test_run_input_cannot_turn_a_hard_stop_into_a_success(self) -> None:
        """The recipe's publish node declares ``state`` as a data placeholder, so
        run input lands in ``data`` — the forced verdict must still win."""
        payload = build_terminal_write_payload(
            self._target(),
            run_input={"state": "success", "sha": "abc123"},
            error_detail="blocked",
        )

        assert payload.data["state"] == "failure"

    def test_run_input_cannot_override_the_configured_context(self) -> None:
        """``context`` is the required-check identity the recipe configures.

        The connector-input merge the publisher mirrors lets a run input
        overwrite any value the binding already declares in ``data`` — and the
        recipe declares ``context`` there. Without forcing the configured value
        back, a run input of ``context`` would rename the required check, so the
        verdict would land on a status nobody required.
        """
        payload = build_terminal_write_payload(
            self._target(),
            run_input={"context": "spoofed/context", "sha": "abc123"},
            error_detail="blocked",
        )

        assert payload.data["context"] == "farna-control/verdict"
        assert payload.data["sha"] == "abc123"

    def test_missing_error_detail_uses_the_fallback_description(self) -> None:
        payload = build_terminal_write_payload(self._target(), run_input=None, error_detail=None)

        assert payload.data["description"] == describe_blocking_gate(None)

    def test_description_is_capped_at_the_provider_limit(self) -> None:
        payload = build_terminal_write_payload(
            self._target(),
            run_input={"sha": "abc123"},
            error_detail="x" * 500,
        )

        assert len(payload.data["description"]) == DESCRIPTION_MAX_LENGTH


class TestDescribeBlockingGate:
    def test_collapses_whitespace_to_one_line(self) -> None:
        description = describe_blocking_gate("gate failed\n\nbecause\tit was blocked")

        assert description == "Blocked by gate: gate failed because it was blocked"

    def test_empty_detail_uses_the_fallback(self) -> None:
        assert describe_blocking_gate("   ") == "Farna Control: a blocking gate ended the run."

    def test_long_detail_is_truncated_with_an_ellipsis(self) -> None:
        description = describe_blocking_gate("y" * 400)

        assert len(description) == DESCRIPTION_MAX_LENGTH
        assert description.endswith("…")


class TestMergeRuleParity:
    """The publisher mirrors the engine's connector-input merge rule.

    ``terminal_publisher`` cannot import ``node_runner`` (that would drag
    LangGraph into the API layer, where save-time validation imports this
    module), so the rule is mirrored. These cases pin the mirror to the engine
    function, so a change on either side that breaks parity fails here.
    """

    @pytest.mark.parametrize(
        ("binding_data", "binding_filters", "run_input"),
        [
            (
                {"repo": "", "sha": "", "state": "success"},
                {},
                {"repo": "acme/thing", "sha": "abc", "state": "success"},
            ),
            (
                {"context": "farna-control/verdict"},
                {"repo": "acme/thing"},
                {"sha": "abc", "context": "other"},
            ),
            ({}, {}, {"repo": "acme/thing", "extra": 1}),
            ({"repo": "fixed/repo"}, {"x": 1}, None),
            ({"repo": ""}, {}, [("not", "a"), ("dict", "input")]),
        ],
    )
    def test_data_merge_matches_the_engine_rule(
        self,
        binding_data: dict[str, Any],
        binding_filters: dict[str, Any],
        run_input: Any,
    ) -> None:
        from farna.core.pipeline_engine.node_runner import _connector_inputs

        target = resolve_terminal_verdict_target(
            _graph(binding=_binding(data=binding_data, filters=binding_filters)),
            _defaults(),
        )
        assert target is not None
        payload = build_terminal_write_payload(target, run_input=run_input, error_detail="blocked")

        resource, _filters, engine_data = _connector_inputs(
            {"resource": target.resource, "filters": target.filters, "data": target.data},
            {"run_context": {"input": run_input}},
        )
        forced = {"state", "description"}
        if "context" in binding_data:
            forced.add("context")

        assert payload.resource == resource
        assert {key: value for key, value in payload.data.items() if key not in forced} == {key: value for key, value in engine_data.items() if key not in forced}


class TestAssertTerminalVerdictValid:
    """The shared save-time gate (REST + MCP + the node-conversion chokepoint)."""

    def test_absent_config_is_valid(self) -> None:
        from farna.core.pipeline_engine.terminal_publisher import assert_terminal_verdict_valid

        assert_terminal_verdict_valid(_graph(binding=_binding()), {})

    def test_valid_config_is_valid(self) -> None:
        from farna.core.pipeline_engine.terminal_publisher import assert_terminal_verdict_valid

        assert_terminal_verdict_valid(_graph(binding=_binding()), _defaults())

    def test_malformed_config_raises(self) -> None:
        from farna.core.pipeline_engine.terminal_publisher import assert_terminal_verdict_valid

        with pytest.raises(TerminalVerdictConfigError, match="not a node in the pipeline graph"):
            assert_terminal_verdict_valid(_graph(binding=_binding()), _defaults(node_id="gone"))
