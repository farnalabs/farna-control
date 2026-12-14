"""Canonical graph node field contract shared by the compiler and import path.

The API write model (``PipelineGraphNode``) validates these fields at write
time, but snapshots and imported graphs can bypass that boundary. The runtime
compiler rejects unknown node keys via
:func:`farna.core.pipeline_engine.graph_cache._reject_unknown_graph_fields`, and
the workflow import path strips them *before* persistence with the same set --
so both boundaries agree on one definition. This module holds only the
constant, deliberately free of the engine/LangGraph imports in ``graph_cache``,
so a lower layer (workflow import/export) can depend on the contract without
transitively pulling in the graph runtime.
"""

from __future__ import annotations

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
        # FAR-2935: licence-gate node config (run-input key names).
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
        # (``node_def.get(...)``) in imported or historical snapshots even
        # though the current API write model no longer carries them. Rejecting
        # them would break replay/compile of valid older graphs.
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
