"""Shared types for graph validation."""

from dataclasses import dataclass, field
from typing import Any, Literal, TypeGuard

from farna.util.uuid import try_parse_uuid, try_parse_uuids

__all__ = [
    "ValidationIssue",
    "ValidationResult",
    "is_non_negative_int",
    "try_parse_uuid",
    "try_parse_uuids",
    "validate_edge_max_iterations",
]


def is_non_negative_int(value: object) -> TypeGuard[int]:
    """True for a genuine (non-bool) int that is >= 0."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_edge_max_iterations(value: Any) -> int | None:
    """Field-validator body for an edge ``max_iterations`` on a write model.

    Uses :func:`is_non_negative_int`, the same predicate ``GraphValidator``
    applies, so the REST and CLI write models cannot drift from validation.
    """
    if value is None:
        return None
    if not is_non_negative_int(value):
        raise ValueError("max_iterations must be a non-negative integer")
    return value


# Canonical graph payload field sets.
#
# These live here, in a dependency-free leaf, rather than in
# ``pipeline_engine.graph_cache`` because the graph validator must reuse the
# runtime compiler's contract without importing the compiler (which pulls in
# LangGraph and would make the API layer transitively import LangGraph, breaking
# the ``api-does-not-import-langgraph-directly`` layering contract). Both
# ``graph_cache`` and the validator import these names, so the two cannot drift.
#
# ``graph_cache._reject_unknown_graph_fields`` enforces these sets at compile
# time; the validator mirrors that rejection at validation time, per FAR-3248.
_GRAPH_TOP_LEVEL_FIELDS = frozenset({"nodes", "edges"})
_GRAPH_EDGE_FIELDS = frozenset(
    {
        "id",
        "source_node_id",
        "target_node_id",
        "source",
        "target",
        "edge_type",
        "type",
        "hitl_review_config",
        "condition_expression",
        "source_port",
        "target_port",
        # Routing/loop metadata is persisted on edges and consumed by the
        # compiler. Keep the legacy aliases too: imported snapshots may still
        # use source/target/type while current writes use *_node_id/edge_type.
        "default_target",
        "max_iterations",
        "routing_label",
        # Per-edge retry policy and compensation target are validated by
        # graph_validator and consumed by the retry/compensation wrapper.
        "retry",
        "on_failure_target",
    }
)
_GRAPH_NODE_FIELDS = frozenset(
    {
        "id",
        "node_type",
        "agent_id",
        "position",
        "connector_binding",
        "output_schema_id",
        "input_schema_pin",
        "output_schema_pin",
        "capability_scope",
        "label",
        "role",
        "autonomy_recommendation",
        "idempotent",
        "composite_ref",
        "composite_parameter_values",
        "composite_input_mapping",
        "composite_output_mapping",
        "parameter_schema_id",
        "parameter_set_id",
        "parameter_overrides",
        "template_id",
        "mode",
        "agent_commands",
        "commands_concatenation_string",
        "agent_prompt",
        "script_command",
        "model_class",
        "egress_policy",
        "egress_allowlist",
        "resource_limits",
        "read_only",
        "git_credentials",
        "wallclock_budget_seconds",
        "delivery_sentinel",
        "single_pr_per_run",
        "env_vars",
        "context_files",
        "timeout_seconds",
        "output_schema_json",
        "schema_profile",
        "description",
        "stall_timeout_seconds",
        "enable_heartbeat",
        "watch_log_path",
        "stdout_percentage_delta",
        "watch_globs",
        "router_config",
        "hitl_config",
        # Licence-gate node config (run-input key names).
        "manifest_input_key",
        "licence_inventory_input_key",
        "policy_gate",
        "fan_out",
        "collect",
        "aggregate",
        "join_partial_policy",
        "inputs",
        "outputs",
        "stdout_retention_mode",
        "stdout_max_bytes",
        "workspace_inputs",
        "await_completion",
        "wait_timeout",
        "max_input_length",
        "token_budget",
        # Router metadata is read by the compiler but may be present only in
        # imported or historical snapshots rather than the current API model.
        "routing_mode",
        "default_target",
        # Runtime provenance retained on graph nodes by snapshot/export paths.
        "execution_metadata",
        # Legacy execution fields the compiler/runner still reads from a node
        # in imported or historical snapshots even though the current API write
        # model no longer carries them. Rejecting them would break replay/compile
        # of valid older graphs.
        "model_backend_id",
        "prompt_template",
        "routing_prompt",
        "manual_prompt",
        "allowed_hosts",
        "input_schema_json",
        "output_schema_version",
        "loop_intercept",
        # Per-node retry policy is validated by graph_validator and read by the
        # retry/compensation wrapper at compile time.
        "retry",
        # Composite sub-nodes and older snapshots may carry the bare ``prompt``
        # alias; the composite expander injects parameters into it.
        "prompt",
    }
)


@dataclass
class ValidationIssue:
    severity: Literal["error", "warning"]
    code: str
    message: str
    node_id: str | None = None


@dataclass
class ValidationResult:
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)

    def error(self, code: str, message: str, node_id: str | None = None) -> None:
        self.issues.append(ValidationIssue("error", code, message, node_id))

    def warning(self, code: str, message: str, node_id: str | None = None) -> None:
        self.issues.append(ValidationIssue("warning", code, message, node_id))
