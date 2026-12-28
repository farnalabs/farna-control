"""Factory that builds a cancellable LangGraph node function from a node definition.

Node types:
  - standard (agent):  agent/connector node; runs the node body, then checks for
                        outgoing HITL gate edges (handled externally via
                        intermediate gate nodes).
  - hitl_review:         intermediate node inserted by build_graph_from_json for
                        every edge that carries a hitl_review_config.  Calls
                        interrupt(gate_payload) and blocks until a human reviews
                        it, unless the effective autonomy level (from run_context
                        or pipeline default) bypasses the gate.  Also supports
                        conditional gating via a JMESPath ``condition`` on the
                        gate config, and check-before-interrupt for node-scoped
                        check definitions.
  - manual:            placeholder node for SDLC modeling.  No AI agent, no
                        connector binding, no model backend required.  The human
                        provides output directly via the HITL review UI.  Output
                        is validated against output_schema_id before the run
                        continues.  A log entry is recorded on completion.
                        Fields required: id, output_schema_id (optional).
                        Fields NOT required: agent_id, connector_binding,
                        model_backend_id.

Autonomy integration:
  - ``manual_approval`` (default):  gate interrupts for human review.
  - ``notify_on_complete``:         gate auto-approves and records an artifact;
                                    no interrupt is raised.
  - ``fully_autonomous``:           gate is silently skipped.
  - ``human_only`` on gate config:  overrides autonomy —  always interrupts.
    Defaults to True (FAR-609) when the config omits the field.

Conditional gating ((Section 8.17):
  - ``condition`` on ``hitl_review_config``:  JMESPath expression evaluated
    against the current state (upstream node output).  If falsy the gate is
    skipped.  If truthy or absent the gate proceeds to autonomy checks.

Check-before-interrupt ((Section 8.17):
  - ``check_definitions``:  list of ``CheckDefinition`` DTOs scoped to the
    upstream node.  Evaluated *after* the condition check but *before* the
    interrupt.  If any check with ``failure_behaviour='block'`` fails, an
    ``CheckBlockedError`` is raised instead of a ``GraphInterrupt``.
"""

import asyncio
import json
import time as time  # noqa: PLC0414 - compatibility re-export for legacy test seams
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any, NoReturn, cast

from langchain_core.messages import HumanMessage
from langgraph.types import interrupt

from farna.connectors.base import DEFAULT_ON_UNKNOWN, ON_UNKNOWN_MODES, connector_binding_operation
from farna.core import air_gap
from farna.core.capability_scope import filter_run_context_scope
from farna.core.pipeline_engine.ancestor_refs import collect_injected_refs
from farna.core.pipeline_engine.decorator import cancellable_node
from farna.core.pipeline_engine.error_codes import (
    _CODE_CONNECTOR_FAILED,
    _CODE_CONNECTOR_UNKNOWN,
)
from farna.core.pipeline_engine.error_codes import (
    _CODE_SANDBOX_WORKSPACE_INPUTS_DISABLED as _CODE_SANDBOX_WORKSPACE_INPUTS_DISABLED,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.errors import RouterNoMatchError
from farna.core.pipeline_engine.idempotency import (
    read_before_write_ambiguous,
    read_before_write_suppression,
)
from farna.core.pipeline_engine.jmespath_eval import (
    evaluate_jmespath_condition,
)
from farna.core.pipeline_engine.llm_judge import (
    invoke_backend,
    run_coroutine_sync,
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_ACTIONS as _DISPATCH_ACTIONS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_POLL_ERROR_BUDGET_SECONDS as _DISPATCH_POLL_ERROR_BUDGET_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS as _DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_NODE_MARGIN_SECONDS as _DISPATCH_WAIT_NODE_MARGIN_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS as _DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_POLL_INTERVAL_SECONDS as _DISPATCH_WAIT_POLL_INTERVAL_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_RETRY_AFTER_MAX_SECONDS as _DISPATCH_WAIT_RETRY_AFTER_MAX_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_TIMEOUT_DEFAULT_SECONDS as _DISPATCH_WAIT_TIMEOUT_DEFAULT_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _DISPATCH_WAIT_TIMEOUT_MAX_SECONDS as _DISPATCH_WAIT_TIMEOUT_MAX_SECONDS,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    DISPATCH_STATUS_OUTCOME_MAP as DISPATCH_STATUS_OUTCOME_MAP,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    DispatchWaitTimeoutError as DispatchWaitTimeoutError,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _await_dispatch_poll_error as _await_dispatch_poll_error,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _await_dispatch_terminal as _await_dispatch_terminal,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _connector_inputs as _connector_inputs,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _connector_resolve_or_error as _connector_resolve_or_error,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_arg as _dispatch_arg,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_get_run_logs as _dispatch_get_run_logs,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_get_run_status as _dispatch_get_run_status,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_list_runs as _dispatch_list_runs,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_poll_error_budget as _dispatch_poll_error_budget,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_result_to_state as _dispatch_result_to_state,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_status_outcome as _dispatch_status_outcome,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_trigger_failure_envelope as _dispatch_trigger_failure_envelope,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _dispatch_trigger_run as _dispatch_trigger_run,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _enforce_connector_scope as _enforce_connector_scope,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _guard_connector_secret_output as _guard_connector_secret_output,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _is_transient_dispatch_poll_error as _is_transient_dispatch_poll_error,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _resolve_binding_connector as _resolve_binding_connector,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _resolve_dispatch_wait_timeout as _resolve_dispatch_wait_timeout,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _run_connector_action as _run_connector_action,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _run_connector_dispatch as _run_connector_dispatch,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _stamp_dispatch_provenance as _stamp_dispatch_provenance,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _transient_poll_retry_after as _transient_poll_retry_after,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_connector_seam import (
    _validate_connector_dispatch_config as _validate_connector_dispatch_config,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_cost import _E2B_SANDBOX_USD_PER_HOUR as _E2B_SANDBOX_USD_PER_HOUR  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _NODE_OUTPUT_DISPLAY_CLAMP as _NODE_OUTPUT_DISPLAY_CLAMP  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _TOKEN_USAGE_FIELD_MAP as _TOKEN_USAGE_FIELD_MAP  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import RECOVERED_TOKEN_USAGE_ATTR as RECOVERED_TOKEN_USAGE_ATTR  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _attach_recovered_token_usage as _attach_recovered_token_usage  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _build_model_cost_fields as _build_model_cost_fields  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _build_token_usage_fields as _build_token_usage_fields  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _clamp_reported_cost as _clamp_reported_cost  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _compute_sandbox_cost as _compute_sandbox_cost  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _e2b_rate_runtime as _e2b_rate_runtime  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _effective_self_reported_cap as _effective_self_reported_cap  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _extract_reported_cost as _extract_reported_cost  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _is_real_number as _is_real_number  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _read_reported_cost_raw as _read_reported_cost_raw  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import _recover_token_usage_from_raw_output as _recover_token_usage_from_raw_output  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import merge_recovered_token_usage as merge_recovered_token_usage  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_cost import recovered_reported_token_usage as recovered_reported_token_usage  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_credential_lifecycle import (
    NodeCredentialError,
    issued_node_connector,
)
from farna.core.pipeline_engine.node_hitl import _CONDITION_RESULT_FIELD_MAX_CHARS as _CONDITION_RESULT_FIELD_MAX_CHARS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _HUMAN_DECISION_ACTIONS as _HUMAN_DECISION_ACTIONS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import HITL_REVIEW_ANSWER_STATE_KEY_PREFIX as HITL_REVIEW_ANSWER_STATE_KEY_PREFIX  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX as HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import ApprovalRevisionStaleError as ApprovalRevisionStaleError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _bound_condition_expression as _bound_condition_expression  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _build_hitl_review_artifact as _build_hitl_review_artifact  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _build_human_gate_decision as _build_human_gate_decision  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _canonical_output_serialisation as _canonical_output_serialisation  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _clear_human_output_provenance as _clear_human_output_provenance  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _dispatch_reject_correction_best_effort as _dispatch_reject_correction_best_effort  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _dispatch_reject_correction_inner as _dispatch_reject_correction_inner  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _emit_autonomy_clamp_event as _emit_autonomy_clamp_event  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _emit_autonomy_level_applied as _emit_autonomy_level_applied  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _evaluate_check_condition as _evaluate_check_condition  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _ground_human_gate_evidence as _ground_human_gate_evidence  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _ground_human_gate_evidence_body as _ground_human_gate_evidence_body  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _ground_one_human_gate_evidence as _ground_one_human_gate_evidence  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_approve_reject_result as _hitl_review_approve_reject_result  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_autonomy_result as _hitl_review_autonomy_result  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_check_condition_skip as _hitl_review_check_condition_skip  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_condition_evaluate as _hitl_review_condition_evaluate  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_deliver_manual_result as _hitl_review_deliver_manual_result  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _hitl_review_resume_result as _hitl_review_resume_result  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _human_gated_dtos as _human_gated_dtos  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _inject_answer_state as _inject_answer_state  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _normalize_required_team_id as _normalize_required_team_id  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _resolve_gate_check_envelope as _resolve_gate_check_envelope  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _resolve_gate_check_target as _resolve_gate_check_target  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _resolve_hitl_subject as _resolve_hitl_subject  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _resolve_live_autonomy as _resolve_live_autonomy  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _resolve_subject_parent_and_key as _resolve_subject_parent_and_key  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _run_gate_checks as _run_gate_checks  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _serialize_condition_value as _serialize_condition_value  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _stamp_human_output_provenance as _stamp_human_output_provenance  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import _validate_approved_revision as _validate_approved_revision  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import hitl_output_provenance_marker as hitl_output_provenance_marker  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_hitl import make_hitl_review_fn as make_hitl_review_fn  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import SandboxCapacityExceededError as SandboxCapacityExceededError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import SupersededNodeError as SupersededNodeError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _claim_token_attempt_suffix as _claim_token_attempt_suffix  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _dispatch_marker_json as _dispatch_marker_json  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _sandbox_acquire_dispatch_marker as _sandbox_acquire_dispatch_marker  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _sandbox_acquire_dispatch_marker_best_effort as _sandbox_acquire_dispatch_marker_best_effort  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _sandbox_clear_dispatch_marker as _sandbox_clear_dispatch_marker  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _sandbox_store_dispatch_marker_sandbox as _sandbox_store_dispatch_marker_sandbox  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_inflight import _sandbox_store_script_lease as _sandbox_store_script_lease  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_markers import (
    _PR_URL_PATTERN as _PR_URL_PATTERN,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _compile_delivery_sentinel_pattern as _compile_delivery_sentinel_pattern,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _extract_pr_url as _extract_pr_url,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _idempotency_gate_skipped_envelope as _idempotency_gate_skipped_envelope,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _log_marker_uncommitted_failure as _log_marker_uncommitted_failure,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _marker_delivery_done_for_node as _marker_delivery_done_for_node,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _merge_existing_raw_output_marker as _merge_existing_raw_output_marker,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _normalize_marker_text as _normalize_marker_text,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _persist_raw_output_marker as _persist_raw_output_marker,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _RawOutputMarkerRequest as _RawOutputMarkerRequest,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _read_run_raw_output_markers_for_gate as _read_run_raw_output_markers_for_gate,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _retain_raw_output_marker as _retain_raw_output_marker,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _source_contains_delivery_sentinel as _source_contains_delivery_sentinel,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _stamp_marker_idempotency_key as _stamp_marker_idempotency_key,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _write_raw_output_marker as _write_raw_output_marker,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _apply_isolation_via_provider as _apply_isolation_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _build_dispatch_provider as _build_dispatch_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _build_file_io_provider as _build_file_io_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _build_isolation_provider as _build_isolation_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _build_log_tail_provider as _build_log_tail_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _build_profile_provider as _build_profile_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _close_seam_provider as _close_seam_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _file_io_provider_for as _file_io_provider_for,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _file_io_provider_session as _file_io_provider_session,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _get_info_via_provider as _get_info_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _is_legacy_e2b_route as _is_legacy_e2b_route,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _list_fs_entries_via_provider as _list_fs_entries_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _ProfileTypeRef as _ProfileTypeRef,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _ProviderCommands as _ProviderCommands,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _ProviderMediatedHandle as _ProviderMediatedHandle,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _read_diagnostic_log_tail_via_provider as _read_diagnostic_log_tail_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _read_file_via_provider as _read_file_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _read_log_tail_via_provider as _read_log_tail_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _require_dispatch_provider as _require_dispatch_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _require_dispatch_spec as _require_dispatch_spec,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _write_file_via_provider as _write_file_via_provider,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _IDEMPOTENCY_GATE_READ_TIMEOUT as _IDEMPOTENCY_GATE_READ_TIMEOUT,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _MAX_ARTIFACT_LOG as _MAX_ARTIFACT_LOG,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT as _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _SANDBOX_LOG_PATH as _SANDBOX_LOG_PATH,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _conformance_ctx_cv as _conformance_ctx_cv,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _log as _log,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _parse_uuid_opt as _parse_uuid_opt,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _path_matches_any_glob as _path_matches_any_glob,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _redact_raw_output as _redact_raw_output,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _refuse_e2b_probe_when_air_gapped as _refuse_e2b_probe_when_air_gapped,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _runner_binding_env_profile_id as _runner_binding_env_profile_id,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    get_conformance_ctx as get_conformance_ctx,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_sandbox_commands import _EXTRACTED_DATUM_SOURCE_KEYS as _EXTRACTED_DATUM_SOURCE_KEYS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _MAX_ERROR_MSG as _MAX_ERROR_MSG  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _MAX_OTEL_LOG_ATTR as _MAX_OTEL_LOG_ATTR  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _NO_OUTPUT_LOG_TAIL as _NO_OUTPUT_LOG_TAIL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _NO_OUTPUT_RAW_SNIPPET as _NO_OUTPUT_RAW_SNIPPET  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _NO_OUTPUT_SANDBOX_ID_MAX as _NO_OUTPUT_SANDBOX_ID_MAX  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _NO_OUTPUT_STDERR_TAIL as _NO_OUTPUT_STDERR_TAIL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _NO_OUTPUT_STDOUT_TAIL as _NO_OUTPUT_STDOUT_TAIL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SANDBOX_AGENT_COST_DATUM_FIELDS as _SANDBOX_AGENT_COST_DATUM_FIELDS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SANDBOX_AGENT_EXTRACTION_DATUM_FIELDS as _SANDBOX_AGENT_EXTRACTION_DATUM_FIELDS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SANDBOX_SESSION_LOST_SUMMARY as _SANDBOX_SESSION_LOST_SUMMARY  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SANDBOX_TAIL_INTERVAL as _SANDBOX_TAIL_INTERVAL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SANDBOX_TAIL_READ_TIMEOUT as _SANDBOX_TAIL_READ_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _UNSET as _UNSET  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import LEGACY_SYNTHETIC_FAILURE_MARKERS as LEGACY_SYNTHETIC_FAILURE_MARKERS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import SYNTHETIC_FAILURE_MARKER as SYNTHETIC_FAILURE_MARKER  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _bounded_tail as _bounded_tail  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _bridge_escalation_failure_detail as _bridge_escalation_failure_detail  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _build_no_output_message as _build_no_output_message  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_envs as _build_sandbox_envs  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_node_envelope as _build_sandbox_node_envelope  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _build_schema_failure_message as _build_schema_failure_message  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _classify_no_output_cause as _classify_no_output_cause  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _emit_script_span_event as _emit_script_span_event  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_acquire_dispatch_marker as _exec_acquire_dispatch_marker  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_clear_dispatch_marker as _exec_clear_dispatch_marker  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_issue_run_credential_for_sandbox as _exec_issue_run_credential_for_sandbox  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_store_dispatch_marker_sandbox as _exec_store_dispatch_marker_sandbox  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_store_script_lease as _exec_store_script_lease  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _exec_stream_outcome as _exec_stream_outcome  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _ExecStreamOutcome as _ExecStreamOutcome  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _finalize_exec_wait as _finalize_exec_wait  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _format_sandbox_provider_error as _format_sandbox_provider_error  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _invoke_stream_callback as _invoke_stream_callback  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _is_sandbox_session_lost_echo as _is_sandbox_session_lost_echo  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _kill_exec_process as _kill_exec_process  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _pump_exec_chunks as _pump_exec_chunks  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _render_sandbox_prompt_and_command as _render_sandbox_prompt_and_command  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _sandbox_extracted_datum_is_reported as _sandbox_extracted_datum_is_reported  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _sandbox_issue_run_credential_for_sandbox as _sandbox_issue_run_credential_for_sandbox  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _sandbox_reported_datum_provenance as _sandbox_reported_datum_provenance  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _sandbox_reported_extraction_datums as _sandbox_reported_extraction_datums  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _sandbox_summary_is_reported as _sandbox_summary_is_reported  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SandboxExecContext as _SandboxExecContext  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _SandboxNodeOutput as _SandboxNodeOutput  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _secret_ref_re as _secret_ref_re  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _set_envelope_sentinels as _set_envelope_sentinels  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import _wait_command_with_exec_process as _wait_command_with_exec_process  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import resolve_env_var_refs as resolve_env_var_refs  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.node_sandbox_commands import validate_runner_binding_targets as validate_runner_binding_targets  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _LEGACY_EGRESS_POSTURE_LABEL as _LEGACY_EGRESS_POSTURE_LABEL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _LEGACY_NODE_ID_LABEL as _LEGACY_NODE_ID_LABEL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _LEGACY_ORG_ID_LABEL as _LEGACY_ORG_ID_LABEL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _LEGACY_RUN_ID_LABEL as _LEGACY_RUN_ID_LABEL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _SANDBOX_BINDING_RESOLVE_TIMEOUT_DEFAULT_S as _SANDBOX_BINDING_RESOLVE_TIMEOUT_DEFAULT_S  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import SandboxBindingResolutionError as SandboxBindingResolutionError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _resolve_sandbox_dispatch_route_for_run as _resolve_sandbox_dispatch_route_for_run  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_binding_resolve_timeout as _sandbox_binding_resolve_timeout  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_build_dispatch_metadata as _sandbox_build_dispatch_metadata  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_fenced_dispatch_acquire as _sandbox_fenced_dispatch_acquire  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_prepare_dispatch as _sandbox_prepare_dispatch  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_resolve_managed_workspace_inputs as _sandbox_resolve_managed_workspace_inputs  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.dispatch import _sandbox_resolve_runner_bindings as _sandbox_resolve_runner_bindings  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _CANCEL_DELIVERY_GRACE_SECONDS as _CANCEL_DELIVERY_GRACE_SECONDS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _CANCEL_DRAIN_FAILED_EVENT as _CANCEL_DRAIN_FAILED_EVENT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _CANCEL_TRIAGE_ATTEMPT_KEY_PREFIX as _CANCEL_TRIAGE_ATTEMPT_KEY_PREFIX  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _CANCEL_TRIAGE_SUFFIX_FALLBACK as _CANCEL_TRIAGE_SUFFIX_FALLBACK  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _DECORATOR_GRACE as _DECORATOR_GRACE  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _FULL_MODE_DEFAULT_MAX_BYTES as _FULL_MODE_DEFAULT_MAX_BYTES  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT as _IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _ORG_SANDBOX_STDOUT_RETENTION_MAX_BYTES as _ORG_SANDBOX_STDOUT_RETENTION_MAX_BYTES  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _ROUTE_HUB_CLOSE_TIMEOUT as _ROUTE_HUB_CLOSE_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _SCHEMA_MODE_CACHE as _SCHEMA_MODE_CACHE  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _SCHEMA_MODE_RESOLVE_TIMEOUT as _SCHEMA_MODE_RESOLVE_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _STDOUT_RETENTION_MODES as _STDOUT_RETENTION_MODES  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _WORK_ITEM_REFS_INPUT_PROP as _WORK_ITEM_REFS_INPUT_PROP  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import SANDBOX_AGENT_FAILED_SUMMARY as SANDBOX_AGENT_FAILED_SUMMARY  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import SandboxRateLimitedError as SandboxRateLimitedError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _append_conformance_audit as _append_conformance_audit  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _BoundedFinalDrain as _BoundedFinalDrain  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _build_sandbox_node_config as _build_sandbox_node_config  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _cancel_triage_attempt_key as _cancel_triage_attempt_key  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _coerce_org_stdout_ceiling as _coerce_org_stdout_ceiling  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _coerce_stdout_max_bytes as _coerce_stdout_max_bytes  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _coerce_stdout_percentage_delta as _coerce_stdout_percentage_delta  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _coerce_stdout_retention_mode as _coerce_stdout_retention_mode  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _dispatch_node as _dispatch_node  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _filter_watch_globs as _filter_watch_globs  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _handle_conformance_block as _handle_conformance_block  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _handle_conformance_resume as _handle_conformance_resume  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _missing_backend_stub as _missing_backend_stub  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _parse_loop_intercept_config as _parse_loop_intercept_config  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _read_org_stdout_retention_ceiling as _read_org_stdout_retention_ceiling  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _recheck_after_conformance_interrupt as _recheck_after_conformance_interrupt  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _registry_gated_stub as _registry_gated_stub  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _render_agent_prompt as _render_agent_prompt  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolve_node_run_overrides as _resolve_node_run_overrides  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolve_sandbox_git_content_config as _resolve_sandbox_git_content_config  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolve_schema_validator_mode as _resolve_schema_validator_mode  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolve_stdout_cap as _resolve_stdout_cap  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolve_stdout_retention as _resolve_stdout_retention  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _resolved_e2b_key_for_enforcement as _resolved_e2b_key_for_enforcement  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _retain_cancellation_evidence as _retain_cancellation_evidence  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _run_conformance_gate as _run_conformance_gate  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _run_identity_strs as _run_identity_strs  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _sandbox_agent_impl as _sandbox_agent_impl  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _sandbox_cancel_retention_persist as _sandbox_cancel_retention_persist  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _script_enforcement_requires_remote as _script_enforcement_requires_remote  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _translate_provider_dispatch_error as _translate_provider_dispatch_error  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import _uncancel_current_task as _uncancel_current_task  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.entrypoint import make_sandbox_agent_fn as make_sandbox_agent_fn  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _MAX_DRAIN_WINDOW as _MAX_DRAIN_WINDOW  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _OUTPUT_READ_TIMEOUT as _OUTPUT_READ_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_BUDGET_POLL_INTERVAL_TICKS as _SANDBOX_BUDGET_POLL_INTERVAL_TICKS  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_EGRESS_RESOLVE_TIMEOUT as _SANDBOX_EGRESS_RESOLVE_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_IDLE_TIMEOUT as _SANDBOX_IDLE_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_IO_TIMEOUT as _SANDBOX_IO_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_KILL_TIMEOUT as _SANDBOX_KILL_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SANDBOX_METRICS_POLL_TIMEOUT as _SANDBOX_METRICS_POLL_TIMEOUT  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _STREAM_FLUSH_INTERVAL as _STREAM_FLUSH_INTERVAL  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import ScriptBudgetKilledError as ScriptBudgetKilledError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import ScriptInvalidOutputError as ScriptInvalidOutputError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import ScriptModeError as ScriptModeError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import ScriptSideEffectUnknownError as ScriptSideEffectUnknownError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _agent_produced_a_step as _agent_produced_a_step  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _attach_no_output_transient_signal as _attach_no_output_transient_signal  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _check_wallclock_budget_pre_run as _check_wallclock_budget_pre_run  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _configure_stall_detector as _configure_stall_detector  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _delta_ratio as _delta_ratio  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _has_enforcement_sandbox_controls as _has_enforcement_sandbox_controls  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _is_script_post_claim_fault as _is_script_post_claim_fault  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _persist_full_stderr_artifact as _persist_full_stderr_artifact  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _persist_full_stdout_artifact as _persist_full_stdout_artifact  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _resolve_egress_allowlist as _resolve_egress_allowlist  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_apply_policy_and_exec as _sandbox_apply_policy_and_exec  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_apply_runtime_policy as _sandbox_apply_runtime_policy  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_build_exec_runtime as _sandbox_build_exec_runtime  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_capture_output_streams as _sandbox_capture_output_streams  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_command_argv_for_provider as _sandbox_command_argv_for_provider  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_derive_command_error as _sandbox_derive_command_error  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_exec_command as _sandbox_exec_command  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_final_drain_and_drift as _sandbox_final_drain_and_drift  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_init_exec_artifact_writer as _sandbox_init_exec_artifact_writer  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_map_exec_environment as _sandbox_map_exec_environment  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_prepare_command as _sandbox_prepare_command  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_prepare_exec_environment as _sandbox_prepare_exec_environment  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_read_output_json as _sandbox_read_output_json  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_reject_unusable_output as _sandbox_reject_unusable_output  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_resolve_stall_window as _sandbox_resolve_stall_window  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_retain_stall_evidence as _sandbox_retain_stall_evidence  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_stall_or_timeout as _sandbox_stall_or_timeout  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_wallclock_budget_exceeded as _sandbox_wallclock_budget_exceeded  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _sandbox_wrap_command_with_bridge as _sandbox_wrap_command_with_bridge  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxApplyPolicyExecRequest as _SandboxApplyPolicyExecRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxBuildExecRuntimeRequest as _SandboxBuildExecRuntimeRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxDispatchState as _SandboxDispatchState  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxExecOutcome as _SandboxExecOutcome  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxExecRuntime as _SandboxExecRuntime  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxMaterialisation as _SandboxMaterialisation  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxPrepareCommandRequest as _SandboxPrepareCommandRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxPreparedCommand as _SandboxPreparedCommand  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxWatchdog as _SandboxWatchdog  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _script_budget_killed_message as _script_budget_killed_message  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _should_apply_sandbox_policy as _should_apply_sandbox_policy  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _StallDetector as _StallDetector  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _WatchdogWallClock as _WatchdogWallClock  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _WatchdogWatchConfig as _WatchdogWatchConfig  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.execution import _wrap_sandbox_command_with_log_redirect as _wrap_sandbox_command_with_log_redirect  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import OutputSchemaValidationError as OutputSchemaValidationError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import ScriptFailedError as ScriptFailedError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _build_error_enforcement_record as _build_error_enforcement_record  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _finalize_artifact_writer as _finalize_artifact_writer  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _persist_enforcement_record_best_effort as _persist_enforcement_record_best_effort  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_derive_status as _sandbox_derive_status  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_emit_output_span as _sandbox_emit_output_span  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_fail_schema_validation as _sandbox_fail_schema_validation  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_finalise_envelope as _sandbox_finalise_envelope  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_interpret_result as _sandbox_interpret_result  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _sandbox_validate_output_schema as _sandbox_validate_output_schema  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _SandboxInterpretation as _SandboxInterpretation  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _SandboxInterpretRequest as _SandboxInterpretRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _SandboxSchemaFailureRequest as _SandboxSchemaFailureRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _SandboxSchemaValidationRequest as _SandboxSchemaValidationRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.interpretation import _validate_against_schema as _validate_against_schema  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SANDBOX_LIFETIME_GRACE_S as _SANDBOX_LIFETIME_GRACE_S  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SANDBOX_PROVISIONING_TIMEOUT_DEFAULT_S as _SANDBOX_PROVISIONING_TIMEOUT_DEFAULT_S  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SANDBOX_RATE_LIMIT_BASE_BACKOFF_S as _SANDBOX_RATE_LIMIT_BASE_BACKOFF_S  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SANDBOX_RATE_LIMIT_MAX_RETRIES as _SANDBOX_RATE_LIMIT_MAX_RETRIES  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _VALID_SCHEMA_PROFILES as _VALID_SCHEMA_PROFILES  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import SandboxQueueTimeoutError as SandboxQueueTimeoutError  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _is_rate_limited_error as _is_rate_limited_error  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _read_org_vault_secret as _read_org_vault_secret  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _resolve_provider_id_from_agent as _resolve_provider_id_from_agent  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _resolve_schema_profile as _resolve_schema_profile  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_build_env_vars_extra as _sandbox_build_env_vars_extra  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_create_workspace as _sandbox_create_workspace  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_provision_and_materialise as _sandbox_provision_and_materialise  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_provision_inputs_in_sandbox as _sandbox_provision_inputs_in_sandbox  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_provisioning_timeout as _sandbox_provisioning_timeout  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_resolve_secret_ref as _sandbox_resolve_secret_ref  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_upload_context_files as _sandbox_upload_context_files  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_write_prompt_or_input as _sandbox_write_prompt_or_input  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_write_schema_contract as _sandbox_write_schema_contract  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SandboxCreateWorkspaceRequest as _SandboxCreateWorkspaceRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SandboxMaterialiseRequest as _SandboxMaterialiseRequest  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SandboxNodeConfig as _SandboxNodeConfig  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_agent.provisioning import _SandboxProvisioned as _SandboxProvisioned  # noqa: PLC0414 - explicit re-export
from farna.core.pipeline_engine.sandbox_errors import (
    SandboxNodeFailedError as SandboxNodeFailedError,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.sandbox_errors import (
    SandboxTierRefusedError as SandboxTierRefusedError,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.sandbox_mode import sandbox_jinja_environment as sandbox_jinja_environment  # noqa: PLC0414 - explicit re-export
from farna.core.provenance import (
    PROVENANCE_REPORTED,
)
from farna.core.schema_registry.rendering import SchemaProfile, render_for_profile
from farna.db.lifecycle_refs import (
    _SOURCE_RANK,
    WORK_ITEM_REFS_KEY,
    notify_refs_event,
    validate_ref_entry,
)
from farna.db.rls import set_rls_execution_context as set_rls_execution_context  # noqa: PLC0414 - explicit re-export
from farna.db.rls import set_rls_org
from farna.settings import work_item_refs_cap

# FAR-794 slice 2b: node INPUT injection — when a node's ``input_schema_json``
# declares the ``work_item_refs`` INPUT property, the run's create-time refs
# are injected READ-ONLY at node start (a prompt template can bind
# ``{{ work_item_refs }}``). This is a declare-and-opt-in channel, parallel to
# ``output_schema_json``; the declaration lives on the NODE definition (and
# the snapshot), not on user input, so caller input can never switch an
# undeclared node onto this injection path.
_WORK_ITEM_REFS_INPUT_PROPS = {"work_item_refs", WORK_ITEM_REFS_KEY}

# Same unified cap as the self-report normalisation + finalise merge
# (FAR-794 slice 2b ONE cap). Drop order is the deterministic rank map.
_NODE_INPUT_REFS_CAP_DROPPED = "refs_cap_dropped"


def _node_declares_work_item_refs(node_def: dict[str, Any]) -> bool:
    """True when the node's ``input_schema_json`` declares work-item refs.

    Accepts EITHER the reserved carrier key (``_work_item_refs``, slice 2a)
    or the clean template alias ``work_item_refs`` — both feed the same
    injected ``work_item_refs`` template variable.
    """
    schema_json = node_def.get("input_schema_json")
    if not isinstance(schema_json, dict):
        return False
    properties = schema_json.get("properties")
    return isinstance(properties, dict) and bool(_WORK_ITEM_REFS_INPUT_PROPS & set(properties))


def _validate_node_input_ref_entries(raw: list[Any], node_id: str) -> tuple[list[dict[str, Any]], int]:
    """Validate each create-time ref entry, fail-open (FAR-795).

    Returns ``(validated, malformed)``. A read or validation failure degrades
    to fewer/empty validated refs with a warning log (capped at 3) plus a
    counter event surfaced by the caller.
    """
    validated: list[dict[str, Any]] = []
    malformed = 0
    for i, entry in enumerate(raw):
        try:
            validated.append(validate_ref_entry(entry))
        except (ValueError, TypeError) as exc:
            malformed += 1
            if malformed <= 3:
                _log.warning(
                    "node_work_item_refs.validation_failed",
                    extra={"node_id": node_id, "index": i, "reason": str(exc)},
                )
    return validated, malformed


def _validated_node_input_refs(node_id: str, run_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the VALIDATED, UNCAPPED create-time work-item refs (FAR-795).

    This is the validation half of ``_node_input_work_item_refs`` — same
    reserved carrier (the create-time ``run_context.input._work_item_refs``
    key from slice 2a; the alias ``work_item_refs`` is a declaration-level
    key, not a data carrier), same per-entry canonicalisation, same fail-open
    guarantees (a read or validation failure degrades to fewer/empty refs
    with a warning log plus a counter event). NO cap is applied here: the
    union injection path (``collect_injected_refs``) applies the unified cap
    over create-time + DAG-ancestor refs, keeping ONE cap over the union —
    separately capping the supplies could drop a create-time entry that the
    union cap would have kept.
    """
    input_obj = run_context.get("input")
    validated: list[dict[str, Any]] = []
    malformed = 0
    if isinstance(input_obj, dict):
        raw = input_obj.get(WORK_ITEM_REFS_KEY)
        if isinstance(raw, list):
            validated, malformed = _validate_node_input_ref_entries(raw, node_id)
    if malformed:
        notify_refs_event("malformed_entry", surface="node_input", node_id=node_id, count=malformed)
    return validated


def _node_input_work_item_refs(node_id: str, run_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the run's CREATE-TIME work-item refs for node input injection.

    Read-only: the carrier is the create-time ``run_context.input._work_item_refs``
    key reserved in FAR-794 slice 2a; the entry validator canonicalises each
    entry, so caller input can never forge a malformed stamp through here.
    This NEVER raises — a read or validation failure degrades to fewer/empty
    refs with a warning log plus a counter event. Capped at the unified
    ``work_item_refs_cap`` with the deterministic rank-ascending drop
    order (agent first, then derived, then caller, then array position).
    """
    candidates = [(i, entry) for i, entry in enumerate(_validated_node_input_refs(node_id, run_context))]
    cap = work_item_refs_cap()
    ranked = sorted(
        range(len(candidates)),
        key=lambda j: (
            _SOURCE_RANK.get(str(candidates[j][1].get("source")), 0),
            candidates[j][0],
        ),
    )
    for j in ranked[: max(len(candidates) - cap, 0)]:
        notify_refs_event(
            _NODE_INPUT_REFS_CAP_DROPPED,
            node_id=node_id,
            kind=str(candidates[j][1].get("kind")),
            ref=str(candidates[j][1].get("ref")),
        )
    kept_positions = sorted(ranked[len(candidates) - cap :]) if cap else []
    return [candidates[j][1] for j in kept_positions]


# Artifact statuses that mark an attempt as completed-AND-committed: a
# successful node artifact carries ``completed``; stub/side-effecting nodes
# without a model backend carry ``executed``. Everything else (``skipped``,
# ``failed``, ``blocked``, ``interrupted``, ``awaiting_human``) contributes
# nothing to the ancestor injection supply.
_COMPLETED_EMISSION_STATUSES = frozenset({"completed", "executed"})

# Module-level counter event for the ancestor-assembly failure path. Written
# through ``notify_refs_event`` (the refs telemetry channel) — NEVER into
# ``outputs_json`` / ``node_telemetry_json`` (the Agent Return Contract
# columns a failure marker would wedge (FAR-188 rule 2)).
_ANCESTOR_REFS_ASSEMBLY_FAILED = "ancestor_refs_assembly_failed"


def _fold_ancestor_emission_refs(state: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Fold per-node work-item ref emissions out of accumulated run artifacts.

    ``state["artifacts"]`` holds ONE entry per completed attempt — a reject or
    correction re-run appends another entry under the SAME node_id — so the
    fold over the accumulated entries is a UNION per node (the per-node dedupe
    then happens downstream in the collector's (kind, ref) identity map,
    meaning retried ancestors add nothing duplicate). Only completion statuses
    contribute; a skipped / not-executed node has no matching artifact entry
    and is simply absent as a key. Fail-open: malformed entries are skipped
    outright, never raised.
    """
    completed_node_outputs: dict[str, list[dict[str, Any]]] = {}
    artifacts = state.get("artifacts")
    if not isinstance(artifacts, list):
        return completed_node_outputs
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        if artifact.get("status") not in _COMPLETED_EMISSION_STATUSES:
            continue
        output = artifact.get("output")
        if not isinstance(output, dict):
            continue
        raw = output.get("work_item_refs")
        if not isinstance(raw, list):
            continue
        emissions = completed_node_outputs.setdefault(str(artifact.get("node_id")), [])
        for entry in raw:
            try:
                emissions.append(validate_ref_entry(entry))
            except (ValueError, TypeError):
                continue
    return completed_node_outputs


def _node_ancestor_injected_work_item_refs(
    node_id: str,
    run_context: dict[str, Any],
    state: dict[str, Any],
    dag_ancestor_ids: frozenset[str] | None,
) -> list[dict[str, Any]]:
    """Compute the FULL injected refs set for a declaring node (FAR-795).

    Create-time refs (validated, uncapped) plus the refs emitted by the
    node's DAG ancestors (folded from the accumulated artifacts), through the
    pure ``collect_injected_refs`` collector — one unified cap over the union,
    deduped by (kind, ref). FAIL-OPEN: any unexpected assembly failure
    degrades to an EMPTY injection (the node declares the refs variable, so an
    empty list is the safe bound) plus this counter event — the node itself
    never fails because of the injection. The target node's own id is never
    in its ancestor set, so its own emissions can never be re-injected.
    """
    try:
        return collect_injected_refs(
            run_create_time_refs=_validated_node_input_refs(node_id, run_context),
            dag_ancestor_ids=set(dag_ancestor_ids or ()),
            completed_node_outputs=_fold_ancestor_emission_refs(state),
            cap=work_item_refs_cap(),
        )
    except Exception:
        _log.exception(
            "node_work_item_refs.ancestor_assembly_failed",
            extra={"node_id": node_id},
        )
        notify_refs_event(_ANCESTOR_REFS_ASSEMBLY_FAILED, surface="node_input", node_id=node_id)
        return []


class ConnectorNodeFailedError(Exception):
    """Raised after a connector action fails and its typed envelope is built.

    The envelope remains attached to the exception so the executor can persist
    the observed connector failure after the P5 retry/edge/compensation wrapper
    has made its decision. ``cause`` preserves the original failure class for
    retry classification.
    """

    def __init__(self, *, node_id: str, envelope: dict[str, Any], cause: BaseException) -> None:
        self.node_id = node_id
        self.envelope = envelope
        self.cause = cause
        super().__init__(str(cause))


#: FAR-2977: the typed air-gap probe refusal now lives in ``farna.core.air_gap``
#: so this module and ``farna.core.pipeline_engine.evidence`` raise the SAME
#: class (one class name, one ``sandbox.probe_refused`` code) with no import
#: cycle. Kept as a module attribute for the probe seams and callers below.
AirGapProbeRefusedError = air_gap.AirGapProbeRefusedError


# Single source of truth for JMESPath guard truthiness — `bool(result)`.
# Test-pinned in tests/unit/pipeline_engine/test_conditional_transitions.py.
_is_truthy = bool

# FAR-792: default cap for a node that opts into ``stdout_retention_mode="full"``
# without specifying ``stdout_max_bytes``. The "tail" default keeps
# ``_MAX_ARTIFACT_LOG`` (512KB).
# FAR-811: org-level hard ceiling key in ``system_config``.  When set, no
# node's effective stdout/stderr retention cap may exceed it.


# FAR-228: best-effort marker persist bounded inside a caught CancelledError
# (5s — the node is being cancelled, the write must not delay the re-raise).
#: FAR-1914 B2: bounded post-cancel grace before the final retention drain.
#: A ``gh pr create`` line can be flushed by the sandbox process just AFTER the
#: cancellation lands; one extra look at the log tail after this short wait is
#: what lets the delivery evidence (``pr_url`` / sentinel) reach the marker.
#: Deliberately tiny: the node is already cancelled, so this must not delay the
#: re-raise beyond the existing bounded persist budget.
#: FAR-1914: the single log event for a post-cancel retention drain that failed
#: (on the timeout boundary, while awaited, or after a timed-out wait). Defined
#: once so the three emitters can never drift apart (SonarCloud S1192).
# FAR-458: the per-connector-per-write ``on_unknown`` modes and default live in
# ONE place — ``modulo.connectors.base`` (a stdlib-only leaf imported by both
# the pipeline engine's gate read and the REST connector's config validation)
# so the mode set can never drift between the two. The default
# ``DEFAULT_ON_UNKNOWN`` (``"fail_open"``) re-fires the write on ambiguity
# (possible duplicate, usually recoverable); ``fail_closed`` SUPPRESSES it
# (possible silent miss; the operator reconciles); ``off`` bypasses the gate
# entirely. A CONFIRMED-delivered write (delivery_done + matching key) is
# ALWAYS suppressed regardless of the mode (that is the point of dedup).


# FAR-510: the summary stamped on the sandbox_agent synthetic failure
# envelopes (the generic-exception path and the schema-validation path RETURN
# a failed envelope instead of raising). Kept as the human-readable failure
# detail — the executor's downgrade predicate keys on the machine marker
# below, never on this text. Single source of truth so runner and executor
# cannot drift.


#: FAR-1994: provenance class of token counters recovered from a retained
#: agent raw-output stream. The numbers are parsed from the AGENT'S OWN
#: opencode event stream — agent-reported, never server-measured — so they
#: ride the existing ``reported_*`` union family (FAR-491) and are never
#: written into the canonical server-measured counters.
RECOVERED_TOKEN_USAGE_PROVENANCE: str = PROVENANCE_REPORTED


# ---------------------------------------------------------------------------
# FAR-1050 R4 — the dispatch rewire (create / stream / kill)
# ---------------------------------------------------------------------------
#
# The dispatch runs through the RuntimeProvider ABC unconditionally (FAR-1050
# R6 retired ``FARNA_CONTROL_E2B_VIA_PROVIDER`` and the legacy direct path): create,
# stream and kill remain ONE atomic sequence — the provider is resolved once,
# before create, and disposed in the finally block — so a sandbox is never
# provider-created but legacy-killed (or the reverse).


# Bound for disposing the ROUTE's hub in the dispatch finally (FAR-1051). The
# hub's registrations beyond the dispatch provider hold no client until used,
# so this is the ADR 029 bookkeeping pass — bounded + best-effort. Kept
# distinct from ``_OUTPUT_READ_TIMEOUT`` (a sandbox-output read bound) so the
# two unrelated concerns cannot drift (reviewer feedback on PR #1277).


# FAR-458 connector-write idempotency: the connector node's write boundary is the
# connector-specific UNKNOWN-recovery decision point. These helpers mirror the
# sandbox marker machinery (`_retain_raw_output_marker` / `_persist_raw_output_marker`)
# but read BOTH the run's persisted idempotency key AND its markers, and stamp a
# `delivery_done` marker when a connector write genuinely succeeds — the evidence
# the read-before-write suppression (`read_before_write_suppression`) requires.


async def _read_connector_idempotency_gate_state(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read a rewrite-write run's ``(raw_output_markers, idempotency_key)``.

    Bounded by ``_IDEMPOTENCY_GATE_READ_TIMEOUT`` (3s); fail-open to
    ``(None, None)`` (the write proceeds, no suppression) on any failure — the
    gate must never block a connector write. Reads the run row directly (no
    claim-token fencing — a connector node has no dispatch lease), so only the
    run id + org id are required; the fenced markers read passes
    ``fence_status=False`` (qa Minor 4) because the old connector rewrite read
    had NO status predicate either — a concurrently-cancelled run must still
    serve its suppression evidence. Returns the parsed markers dict (or
    ``None``) and the persisted ``idempotency_key`` (or ``None`` when the run
    is missing or carries no persisted key).

    FENCING (FAR-458 MAJOR 3): the marker read is taken under
    ``SELECT ... FOR UPDATE`` so concurrent re-runs of the same UNKNOWN write
    serialise on the run row rather than both observing "no delivery_done" and
    both firing the write. The deletion sentinel / delivery evidence is only
    ever committed under the same row lock (``_write_raw_output_marker`` also
    takes ``with_for_update``), so a gate decision cannot read past an
    in-progress concurrent terminalization/stamp.

    REMAINING WINDOW (honest, documented): this fences + serialises the gate
    READS against the row, and the marker WRITE side takes the same lock, but
    the actual upstream connector write executes between the gate returning and
    the later ``delivery_done`` stamp — so two concurrently-started re-runs can
    both pass the (now serialised) gate and both send the write before either
    stamps. Fully closing that residual double-write requires a
    ``write_started`` lease stamped under FOR UPDATE and held across the write;
    that is intentionally NOT added here because a stale lease from a dead
    pre-UNKNOWN execution would fail-CLOSED and block legitimate recovery
    (the write never deferred). The marker write lock is what the sandbox path
    relies on; this connector read now matches it.
    """
    if session_factory is None or not run_id:
        return None, None
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return None, None
    from sqlalchemy import text as _sql_text

    from farna.db.crud.run_node_outputs import read_run_markers_fenced
    from farna.db.rls import set_rls_execution_context, set_rls_org

    async def _read() -> tuple[dict[str, Any] | None, str | None]:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # FAR-1601 (verified — this is NOT an unbounded hot-`runs` wait):
            # bounded CLIENT-side by ``asyncio.wait_for(_read(),
            # _IDEMPOTENCY_GATE_READ_TIMEOUT)`` (3 s) at the call below — a
            # contended run-row lock waits at most 3 s, and any expiry fails
            # open to ``(None, None)`` with the
            # ``connector.idempotency_gate_read_failed`` WARNING (the
            # documented gate contract: never block a connector write). A
            # server-side ``SET LOCAL lock_timeout``
            # (``mutation_row_lock_timeout_ms``, 5000 ms) would sit ABOVE
            # that 3 s client bound and could therefore never fire —
            # deliberately not added.
            row = (
                await session.execute(
                    _sql_text("SELECT id, idempotency_key FROM runs WHERE id=:rid AND organisation_id=:oid FOR UPDATE"),
                    {"rid": run_id, "oid": str(org_uuid)},
                )
            ).fetchone()
            if row is None:
                return None, None
            # FAR-583 storage re-point (qa M5), semantics pinned precisely (qa
            # Minor 4): what is PRESERVED from the old connector rewrite read
            # is (a) the run-row lock (the raw SELECT ... FOR UPDATE above;
            # for_update=True re-takes it inside the same transaction — a
            # no-op same-transaction re-lock) and (b) the ABSENCE of a status
            # predicate — the old read had none, so fence_status=False keeps
            # it that way: during a concurrent cancel the read still serves
            # the suppression evidence (delivery_done markers) instead of a
            # fence-miss None (which would suppress nothing → duplicate
            # connector write). What was NEVER here stays absent: no
            # claim-token fence (a connector node has no dispatch lease).
            # Marker VALUES reassemble via the repo's SINGLE fenced
            # markers-scoped reader, on the SAME locked transaction so the
            # gate decision cannot read past an in-progress concurrent stamp.
            markers_dict = await read_run_markers_fenced(
                session,
                run_id=uuid.UUID(run_id),
                organisation_id=org_uuid,
                claim_token=None,
                for_update=True,
                fence_status=False,
            )
            persisted_key = row[1]
            return markers_dict, (str(persisted_key) if persisted_key else None)

    try:
        return await asyncio.wait_for(_read(), timeout=_IDEMPOTENCY_GATE_READ_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "connector.idempotency_gate_read_failed",
            extra={"node_id": node_id, "run_id": run_id},
            exc_info=True,
        )
        return None, None


def _connector_write_payload_hash(resource: str, filters: dict[str, Any] | None, data: dict[str, Any]) -> str:
    """Stable full-write-identity hash for a connector write's key derivation.

    Folds the WHOLE write identity into the key — not just ``data`` — so a
    re-run that changes the write TARGET (``resource``, or a write-relevant
    ``provider_ref``) with byte-identical ``data`` derives a DIFFERENT key and
    is not wrongly suppressed. ``resource`` is the ``ConnectorPayload.resource``
    (the write's destination/verb); ``provider_ref`` (the shell connector's
    execution target) may live in either ``filters`` or ``data``, so both are
    consulted. ``data`` is the rendered write body (``ConnectorPayload.data``).

    It is serialised deterministically (sorted keys) so an unchanged re-run
    produces the identical payload component — and thus the identical
    idempotency key — while a genuinely-edited content-version OR target
    produces a different one. ``str`` coercion covers non-JSON values (dates,
    Paths) without raising.
    """
    import json as _json

    provider_ref = filters.get("provider_ref") if isinstance(filters, dict) else None
    if provider_ref is None and isinstance(data, dict):
        provider_ref = data.get("provider_ref")
    identity: dict[str, Any] = {"resource": resource, "provider_ref": provider_ref, "data": data}
    # ``json.dumps(..., default=str)`` would stringify set/frozenset members via
    # ``str(set)``, whose ordering is PYTHONHASHSEED-dependent — so the gate and
    # stamp sides could derive DIFFERENT keys across worker processes and the
    # connector-write dedup would be silently defeated. Pre-canonicalise only the
    # non-JSON-native set containers to sorted lists (everything else is passed
    # through unchanged, so the primary ``default=str`` path keeps handling
    # dates/Paths as before and existing non-set keys are unaffected). The
    # ``default`` hook is :func:`_canonical_scalar` (NOT bare ``str``): an object
    # with the default ``__str__``/``__repr__`` renders its MEMORY ADDRESS, which
    # differs in every worker process — the same nondeterminism in another form.
    identity = _canonicalize_sets(identity)
    try:
        return _json.dumps(identity, sort_keys=True, default=_canonical_scalar)
    except (TypeError, ValueError):
        # ``_canonical_scalar`` handles the common non-JSON scalars (dates, Paths),
        # so this branch only triggers on a genuinely unserialisable structure.
        # Fall back to a DETERMINISTIC coercion (every value stringified, keys
        # sorted) rather than ``repr`` — ``repr`` is NOT canonical across
        # processes, so two different invocations could derive DIFFERENT keys and
        # silently defeat the dedup (gate vs stamp side disagree). See
        # ``canonical_payload_hash`` in trigger_engine/pre_guardrail.py.
        return _json.dumps(_canonical_coerce(identity), sort_keys=True)


# The object-default ``__str__``/``__repr__`` method objects (captured once) —
# their runtime identity marks a type whose stringification embeds the instance
# memory address (see :func:`_canonical_scalar`).
_OBJECT_DEFAULT_STR = object.__str__
_OBJECT_DEFAULT_REPR = object.__repr__


def _canonical_scalar(obj: Any) -> str:
    """Deterministic string rendering for a non-JSON-native leaf value.

    ``str()`` of an object that defines NEITHER ``__str__`` NOR ``__repr__``
    falls back to ``object.__repr__``, which embeds the instance's memory
    address (``<pkg.X object at 0x7f...>``) — a value that differs in every
    worker process. A payload containing such an object would hash DIFFERENTLY
    on the gate and stamp sides and silently defeat the connector-write dedup.
    For those objects render a stable type-identity string instead; every type
    with a custom ``__str__``/``__repr__`` (datetime, Path, UUID, Decimal, ...)
    keeps its meaningful, process-independent ``str()``. Used as the
    ``json.dumps`` ``default`` hook in :func:`_connector_write_payload_hash` and
    as the leaf coercion in :func:`_canonical_coerce`.
    """
    obj_type = type(obj)
    # Runtime identity check against the object defaults (getattr keeps the
    # method objects as plain attributes, so the comparison is well-defined).
    if getattr(obj_type, "__str__", None) is _OBJECT_DEFAULT_STR and getattr(obj_type, "__repr__", None) is _OBJECT_DEFAULT_REPR:
        return f"<{obj_type.__module__}.{obj_type.__qualname__}>"
    return str(obj)


def _canonicalize_sets(obj: Any) -> Any:
    """Recursively convert set/frozenset containers to sorted lists.

    ``json.dumps`` has no native encoding for sets and would otherwise fall back
    to ``str(set)`` (via the default hook), whose member order depends on
    ``PYTHONHASHSEED`` — producing different serialisations across worker
    processes and silently defeating the connector-write dedup. Converting sets
    to sorted lists (sorted by the canonical scalar rendering of the coerced
    member, matching :func:`_canonical_coerce`) makes the output byte-identical
    across processes. All other containers and scalars are passed through
    unchanged so the primary ``json.dumps(..., default=_canonical_scalar)`` path
    keeps handling dates/Paths as before.
    """
    if isinstance(obj, dict):
        return {k: _canonicalize_sets(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize_sets(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted((_canonicalize_sets(v) for v in obj), key=_canonical_scalar)
    return obj


def _canonical_coerce(obj: Any) -> Any:
    """Deterministically coerce *obj* into a JSON-serialisable structure.

    Every scalar becomes ``str`` and every mapping/sequence is rebuilt with
    sorted/stable ordering so the result is byte-identical across processes —
    used as the safe fallback in :func:`_connector_write_payload_hash` when the
    primary ``json.dumps(...)`` still raises. Leaves go through
    :func:`_canonical_scalar` so an object with the default address-embedded
    ``__str__``/``__repr__`` renders its type identity (never a memory address).
    """
    if isinstance(obj, dict):
        return {str(k): _canonical_coerce(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_canonical_coerce(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        # Set iteration order is nondeterministic across processes
        # (PYTHONHASHSEED); sort the coerced members so the serialisation stays
        # byte-identical between the gate and stamp sides — otherwise two
        # invocations could derive DIFFERENT keys and silently defeat the dedup.
        return sorted((_canonical_coerce(v) for v in obj), key=_canonical_scalar)
    return _canonical_scalar(obj)


def _connector_marker_attempt_key(run_id: str, node_id: str) -> str:
    """Stable marker key for a connector node's delivery record.

    Unlike the sandbox path (which keys by ``claim_count`` per attempt), the
    connector node makes ONE logical write per invocation, so a stable
    ``run:{run_id}:node:{node_id}`` key lets a retry's marker merge with (and
    preserve) the prior attempt's ``delivery_done`` via
    ``_merge_existing_raw_output_marker``.
    """
    return f"run:{run_id}:node:{node_id}:connector"


def _connector_on_unknown(connector: Any, resource: str) -> str:
    """Read the effective ``on_unknown`` mode for a connector write to *resource*.

    FAR-458: decisions of fail-open vs fail-closed on the ambiguous
    (couldn't-confirm-delivery) path belong to the ACTION's semantics, so each
    connector-op declares its own mode (``ConnectorBase.on_unknown_for``; REST
    reads a per-op config value defaulting to ``fail_open``). The lookup is
    defensive: a connector that does not expose ``on_unknown_for`` (or a reader
    that raises) falls back to the fail-open default, so the gate never blocks a
    write on a missing/illegible policy. Any value outside the three valid modes
    is also coerced to ``fail_open`` (an invalid value is a config error the
    connector surfaces loudly at parse time; the gate stays fail-open).
    """
    reader = getattr(connector, "on_unknown_for", None)
    if not callable(reader):
        return DEFAULT_ON_UNKNOWN
    try:
        mode = reader(resource)
    except Exception:
        _log.warning(
            "connector.idempotency_gate.on_unknown_read_failed",
            extra={"resource": resource},
            exc_info=True,
        )
        return DEFAULT_ON_UNKNOWN
    return mode if mode in ON_UNKNOWN_MODES else DEFAULT_ON_UNKNOWN


async def _resolve_connector_write_outcome(
    session_factory: Callable[..., Any] | None,
    *,
    connector: Any,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    resource: str,
    filters: dict[str, Any] | None,
    data: dict[str, Any],
    result: Any = None,
    intent_active: bool,
    exception: BaseException | None = None,
) -> None:
    """Post-write resolution for a connector write (FAR-458 + FAR-531 AC6).

    The SINGLE authority deciding what the marker slot records after the
    upstream write — every terminal transition flows through here:

    - A RAISED error (``exception`` is not None, QA Fix 1) is classified
      AMBIGUOUS and the in-flight intent marker is left AS-IS — no
      ``no_delivery_confirmed`` is persisted. A raised error cannot tell the
      engine WHETHER the write reached upstream: a read-timeout /
      connection-reset AFTER dispatch may have landed it, so persisting
      definite no-delivery evidence would be a lie (and fail_closed's
      documented "possible silent miss" suppression would never engage). Under
      ``fail_closed`` the in-flight intent suppresses the re-fire; under
      ``fail_open`` it re-fires (unchanged). Note a deterministic PRE-dispatch
      failure (e.g. payload validation raising) therefore also stays ambiguous
      under fail_closed — that IS the contract: only the connector's OWN
      reported-failure shape is trusted as definite.
    - A reported failure (the connector's ``write_reported_failure`` hook,
      default False — connectors whose results carry a failure shape OPT IN) is
      a DEFINITE no-delivery: ``delivery_done`` is NEVER stamped (the
      pre-FAR-458 silent-miss guard), and an in-flight intent marker resolves
      to ``no_delivery_confirmed`` so a later attempt re-fires under BOTH
      modes. Without intent markers this is exactly the pre-FAR-531 behaviour
      (no stamp at all).
    - Otherwise the write genuinely delivered: stamp ``delivery_done``
      (promoting the intent marker in place).
    """
    if exception is not None:
        # QA Fix 1: ambiguous — leave the in-flight intent AS-IS (if any).
        if intent_active:
            _log.warning(
                "connector.idempotency_intent_left_in_flight_on_error",
                extra={
                    "run_id": run_id,
                    "node_id": node_id,
                    "error_type": type(exception).__name__,
                    "hint": "raised_connector_error_is_ambiguous_fail_closed_suppresses",
                },
            )
        return
    if _connector_write_reported_failure(connector, result):
        if intent_active:
            await _mark_connector_write_no_delivery(
                session_factory,
                run_id=run_id,
                org_id_raw=org_id_raw,
                node_id=node_id,
                resource=resource,
                filters=filters,
                data=data,
                reason="connector_reported_failure",
            )
        return
    await _stamp_connector_write_delivered(
        session_factory,
        run_id=run_id,
        org_id_raw=org_id_raw,
        node_id=node_id,
        resource=resource,
        filters=filters,
        data=data,
        result=result,
    )


async def _stamp_connector_write_delivered(  # NOSONAR S1172 - result preserves connector hook contract
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    resource: str,
    filters: dict[str, Any] | None,
    data: dict[str, Any],
    result: Any = None,
) -> None:
    """Best-effort persist of a ``delivery_done`` marker for a successful connector write.

    FAR-458 MAJOR 1: the stamp fires only when the write GENUINELY succeeded —
    the CALLER owns that decision (FAR-531 AC6: it consults the connector's
    ``write_reported_failure`` hook, so connectors that report a failed write in
    their return value without raising — e.g. ``ShellConnector.write`` for the
    ``command`` resource returning ``{"exit_code": <non-zero>}`` — are routed to
    :func:`_mark_connector_write_no_delivery` instead of here). Stamping
    ``delivery_done`` on a failed result would suppress the operator's
    recover-by-re-run of the SAME run (the exact "silent miss" the code warns
    about).

    Mirrors the sandbox marker persist (bounded, never raises) — the evidence
    a connector write genuinely reached upstream. Fail-open: a persistence
    failure is logged and ignored, so a DB hiccup cannot convert a successful
    write into a failed node. When no run id / session factory is available the
    marker is skipped (the write still succeeds).

    ``resource`` / ``filters`` / ``data`` are the FULL write identity folded
    into the marker's derived ``idempotency_key`` (via
    :func:`_connector_write_payload_hash`) on BOTH the stamp and gate sides, so
    a re-run that edits the content OR the target derives the matching key.

    MAJOR 1 (FAR-458): the connector marker slot is keyed ONCE per
    ``(run, node)``; a content-edit re-run must PROMOTE the newest delivered
    key (``promote_newest_key=True``) rather than pin the slot to a superseded
    key — otherwise a later re-run of the edited payload misfires (double
    submit) while a re-run of the superseded original is wrongly suppressed.
    FAR-531: the stamp UPDATES-IN-PLACE the slot an in-flight intent marker
    (:func:`_persist_connector_write_intent`) already occupies — the merge
    promotes ``delivery_done: True`` over the intent, never a duplicate row.

    DURABILITY (FAR-458 MAJOR 4; mode-dependent per FAR-531 QA Fix 6):
    persistence is best-effort, so a lost stamp's consequence depends on what
    evidence survives. With an in-flight intent marker still in the slot
    (killswitch on), a lost DELIVERY stamp leaves the write AMBIGUOUS:
    ``fail_open`` re-fires the delivered write (potential double-submit) while
    ``fail_closed`` SUPPRESSES the re-fire (possible silent miss — the operator
    reconciles; NOT a double-submit). With no marker at all (killswitch off, or
    the intent persist was lost too) the re-run re-fires in every mode
    (potential double-submit). Emits the structured
    ``connector.idempotency_marker_lost`` counter on any non-persisted marker
    so the loss is observable in analytics/metrics; the underlying failure is
    already logged by ``_persist_raw_output_marker``.

    NEVER RAISES (QA Fix 5, FAR-531): the payload-hash computation and the
    persist are bounded by this body — a hostile payload (``str(obj)`` raising
    escapes the hash's ``except (TypeError, ValueError)``) or any persist
    failure degrades to "no marker" with a log, never a node failure.
    """
    if session_factory is None or not run_id:
        return
    try:
        payload = _connector_write_payload_hash(resource=resource, filters=filters, data=data)
        attempt_key = _connector_marker_attempt_key(run_id, node_id)
        marker: dict[str, Any] = {
            "_modulo_marker": True,
            "status": "completed",
            "summary": "connector write delivered (delivery_done)",
            "node_id": node_id,
            "attempt_key": attempt_key,
            "delivery_done": True,
        }
        persisted = await _persist_raw_output_marker(
            session_factory,
            run_id=run_id,
            org_id_raw=org_id_raw,
            node_id=node_id,
            attempt_key=attempt_key,
            marker=marker,
            index=None,
            payload=payload,
            promote_newest_key=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "connector.idempotency_stamp_failed",
            extra={"run_id": run_id, "node_id": node_id},
        )
        return
    if not persisted:
        _log.warning(
            "connector.idempotency_marker_lost",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "attempt_key": attempt_key,
                "hint": "delivery_marker_not_persisted_fail_open_double_submit_or_fail_closed_suppressed",
            },
        )


# ── FAR-531 intent markers (write-before / stamp-after) ──────────────────────
# The FAR-458 gate's ``on_unknown: fail_closed`` could never engage in
# production: ``read_before_write_ambiguous`` requires a marker carrying the
# write's derived key WITHOUT ``delivery_done``, but the only production writer
# (``_stamp_connector_write_delivered``) always stamps ``delivery_done: True``
# — and a crash/timeout between write dispatch and stamp left NO marker at all.
# The intent marker closes that gap: it is persisted AFTER the gate proceeds
# and BEFORE the upstream write fires, in the SAME marker slot the delivery
# stamp updates (update-in-place, no duplicate rows). State machine per
# ``(run, node)`` slot + derived key:
#
#   (absent) --gate proceed--> INTENT (in-flight, ambiguous)
#   INTENT --write succeeds--> DELIVERED (delivery_done: True; suppressed in
#                              every mode except ``off``)
#   INTENT --reported failure-> NO_DELIVERY (no_delivery_confirmed: True;
#                              NOT ambiguous — re-fires under BOTH modes; the
#                              connector's OWN result shape reported the
#                              failure via ``write_reported_failure`` so the
#                              no-delivery is DEFINITE)
#   INTENT --write raises-----> stays INTENT (AMBIGUOUS — QA Fix 1: a raised
#                              error cannot tell whether the write landed (a
#                              read-timeout AFTER dispatch vs a pre-dispatch
#                              validation failure look identical), so it is
#                              NOT trusted as a definite no-delivery:
#                              fail_closed suppresses ("possible silent
#                              miss"), fail_open re-fires. A deterministic
#                              pre-dispatch failure therefore also stays
#                              ambiguous under fail_closed — that IS the
#                              contract.)
#   INTENT --crash/timeout----> stays INTENT (ambiguous: fail_closed
#                              suppresses — the headline FAR-531 fix; fail_open
#                              re-fires, unchanged)
#
# RESIDUAL (killswitch flip-OFF orphan, QA Fix 7): intent written →
# crash/timeout → operator flips the killswitch OFF → a re-run bypasses the
# gate ENTIRELY (the write re-fires un-deduped) and the slot still holds the
# in-flight intent → if that re-run's write fails, no resolution is persisted
# (the intent path is disabled with the killswitch) → the ORPHANED in-flight
# intent survives. Re-enabling the killswitch with ``fail_closed`` then
# suppresses a re-run of a write that may have DEFINITELY failed (the slot
# looks ambiguous) until an operator reconciles/clears the orphaned slot.
# Accepted within fail_closed's documented "possible silent miss" contract.

_CONNECTOR_INTENT_MARKER_KIND = "connector_write_intent"
_CONNECTOR_NO_DELIVERY_MARKER_KIND = "connector_write_no_delivery"


def _connector_gate_enabled(on_unknown: str, *, node_id: str | None = None, run_id: str | None = None) -> bool:
    """Whether the connector-write gate may act on this op's outcome (QA Fix 3).

    The SINGLE authority for gate eligibility: the per-op ``on_unknown`` mode is
    not ``off`` (the op bypasses the gate entirely) AND the opt-in killswitch
    ``connector_write_gate_enabled`` is enabled. The killswitch read is
    fail-open — an exception reads as disabled (the gate proceeds on the same
    failure).

    Consumed by BOTH ``_connector_write_gate`` (may I suppress?) and
    ``_connector_intent_marker_enabled`` (should I persist an intent marker?),
    so the feature's correctness invariant — an intent marker is written
    if-and-only-if the gate could suppress on ambiguity — is enforced in ONE
    place instead of parallel copies that can drift.
    """
    if on_unknown == "off":
        return False
    try:
        from farna.settings import get_settings

        return bool(getattr(get_settings(), "connector_write_gate_enabled", False))
    except Exception:
        # Killswitch read failure must not block a write — proceed (fail-open).
        _log.warning(
            "connector.idempotency_gate_killswitch_check_failed",
            extra={"node_id": node_id, "run_id": run_id},
            exc_info=True,
        )
        return False


def _connector_intent_marker_enabled(on_unknown: str) -> bool:
    """Whether an intent marker should be written for a connector write.

    An intent marker only exists to be consumed by the read-before-write gate,
    so it is written ONLY when the gate could actually suppress on ambiguity.
    Delegates to :func:`_connector_gate_enabled` (QA Fix 3) — the same
    killswitch + ``off``-bypass policy the gate itself evaluates, so the marker
    write and the gate can never disagree. Deliberate scope note: the marker is
    written for ``fail_open`` too, not only ``fail_closed`` — one uniform
    marker state machine, and the evidence survives an operator later flipping
    the mode to fail_closed (fail_open gate semantics are unchanged: the
    ambiguous branch still never suppresses under fail_open).
    """
    return _connector_gate_enabled(on_unknown)


def _connector_write_reported_failure(connector: Any, result: Any) -> bool:
    """Defensively read the connector's ``write_reported_failure`` hook (AC6).

    True ONLY when the connector exposes the hook, calling it does not raise,
    and the hook reports a failure for this non-raising write result. Any
    missing hook, read error, or non-bool answer is treated as "not a reported
    failure" (the pre-FAR-531 default for connectors that raise on failure).
    """
    reader = getattr(connector, "write_reported_failure", None)
    if not callable(reader):
        return False
    try:
        return bool(reader(result))
    except Exception:
        _log.warning(
            "connector.idempotency_gate.write_reported_failure_read_failed",
            extra={"connector_type": str(getattr(connector, "connector_type", ""))},
            exc_info=True,
        )
        return False


async def _persist_connector_write_intent(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    resource: str,
    filters: dict[str, Any] | None,
    data: dict[str, Any],
) -> None:
    """Persist the IN-FLIGHT intent marker BEFORE the upstream write fires.

    FAR-531: called exactly between the gate returning "proceed" and the
    connector write, carrying the SAME derived key the gate reads (identical
    ``resource`` / ``filters`` / ``data`` identity and the run's persisted
    idempotency key via ``_write_raw_output_marker``). A crash, timeout, or
    worker kill between this persist and the delivery stamp leaves the marker
    in-flight — the ambiguous state ``read_before_write_ambiguous`` reports, so
    a later attempt's gate SUPPRESSES the re-fire under ``fail_closed`` (the
    headline fix) and re-fires under ``fail_open`` (unchanged).

    The marker occupies the SAME slot (``_connector_marker_attempt_key``) the
    delivery stamp updates, so a successful write promotes it in place to
    ``delivery_done: True`` (no duplicate rows). Best-effort and bounded
    exactly like the delivery stamp — an intent-write failure must never fail
    the node (fail-open, logged).

    NEVER RAISES (QA Fix 5, FAR-531): the payload-hash computation and the
    persist are bounded by this body — a hostile payload (``str(obj)`` raising
    escapes the hash's ``except (TypeError, ValueError)``) or any persist
    failure degrades to "no marker" with a log. The node therefore always
    proceeds to the write; the pre-write intent persist can never fail it.
    """
    if session_factory is None or not run_id:
        return
    try:
        payload = _connector_write_payload_hash(resource=resource, filters=filters, data=data)
        attempt_key = _connector_marker_attempt_key(run_id, node_id)
        marker: dict[str, Any] = {
            "_modulo_marker": True,
            "status": "running",
            "summary": "connector write intent (in-flight, delivery unconfirmed)",
            "node_id": node_id,
            "attempt_key": attempt_key,
            "marker_kind": _CONNECTOR_INTENT_MARKER_KIND,
        }
        await _persist_raw_output_marker(
            session_factory,
            run_id=run_id,
            org_id_raw=org_id_raw,
            node_id=node_id,
            attempt_key=attempt_key,
            marker=marker,
            index=None,
            payload=payload,
            promote_newest_key=True,
            # The intent describes a write that has NOT happened yet — it must
            # never inherit ``delivery_done: True`` from a SUPERSEDED key's
            # delivered marker sharing the slot (that would claim the new key
            # was already delivered before the write fired). A SAME-KEY
            # delivered marker's evidence IS inherited (QA Fix 2): a
            # concurrent-attempt intent persist must not wipe delivered
            # evidence for the identical write.
            preserve_delivery_done=False,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "connector.idempotency_intent_persist_failed",
            extra={"run_id": run_id, "node_id": node_id},
        )


async def _mark_connector_write_no_delivery(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    resource: str,
    filters: dict[str, Any] | None,
    data: dict[str, Any],
    reason: str,
) -> None:
    """Resolve the in-flight intent marker to a DEFINITE no-delivery state.

    FAR-531: fired when the write DEFINITELY did not reach upstream — ONLY the
    non-raising path where the connector's OWN result shape reported the
    failure (``reason="connector_reported_failure"`` via the
    ``write_reported_failure`` hook, AC6). A RAISED connector error is NOT
    routed here (QA Fix 1): a raise cannot tell whether the write reached
    upstream, so it is classified AMBIGUOUS and the in-flight intent is left
    as-is (fail_closed suppresses, fail_open re-fires). The marker flips to
    ``no_delivery_confirmed: True`` in the SAME slot, so a later attempt's gate
    treats the key as NOT ambiguous (``read_before_write_ambiguous`` excludes
    it) and RE-FIRES the write under BOTH modes — honouring FAR-458's "never
    suppress a definite failure".

    RESIDUAL (documented, within fail_closed's contract): the resolve is
    best-effort. A crash between the failure being detected and this persist
    leaves the in-flight intent marker → ambiguous → fail_closed suppresses a
    definitely-failed write ONCE ("possible silent miss"; the operator
    reconciles). Best-effort + bounded exactly like the delivery stamp.

    NEVER RAISES (QA Fix 5, FAR-531): the payload-hash computation and the
    persist are bounded by this body — a hostile payload (``str(obj)`` raising
    escapes the hash's ``except (TypeError, ValueError)``) or any persist
    failure degrades to "no marker" with a log; the connector's original error
    or result is never masked by a persist failure.
    """
    if session_factory is None or not run_id:
        return
    try:
        payload = _connector_write_payload_hash(resource=resource, filters=filters, data=data)
        attempt_key = _connector_marker_attempt_key(run_id, node_id)
        marker: dict[str, Any] = {
            "_modulo_marker": True,
            "status": "failed",
            "summary": f"connector write did not reach upstream ({reason})",
            "node_id": node_id,
            "attempt_key": attempt_key,
            "marker_kind": _CONNECTOR_NO_DELIVERY_MARKER_KIND,
            "no_delivery_confirmed": True,
        }
        await _persist_raw_output_marker(
            session_factory,
            run_id=run_id,
            org_id_raw=org_id_raw,
            node_id=node_id,
            attempt_key=attempt_key,
            marker=marker,
            index=None,
            payload=payload,
            promote_newest_key=True,
            # Same reasoning as the intent marker: a definite no-delivery for
            # the newest key must not inherit a SUPERSEDED key's delivery
            # evidence — but a SAME-KEY delivered marker's evidence IS
            # inherited (QA Fix 2): the delivery genuinely happened for this
            # key, and wiping it would re-fire a delivered write.
            preserve_delivery_done=False,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "connector.idempotency_no_delivery_persist_failed",
            extra={"run_id": run_id, "node_id": node_id},
        )


async def _connector_write_gate(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    resource: str,
    filters: dict[str, Any] | None,
    data: dict[str, Any],
    on_unknown: str = "fail_open",
) -> dict[str, Any] | None:
    """FAR-458 read-before-write gate for a connector write.

    Suppresses (returns a skipped envelope) in EXACTLY two situations:

    1. **CONFIRMED delivery** (the dedup's whole point, mode-INDEPENDENT): the
       run's persisted idempotency key derives a per-node key that a recorded
       marker carries WITH ``delivery_done is True`` — a genuine prior upstream
       delivery. Always suppressed, regardless of ``on_unknown``.
    2. **AMBIGUOUS delivery** (governed by ``on_unknown``): a recorded marker
       carries the SAME derived key but WITHOUT ``delivery_done is True`` AND
       WITHOUT ``no_delivery_confirmed is True`` — a prior attempt touched this
       exact write but its delivery could not be confirmed. With the FAR-531
       intent markers this is the IN-FLIGHT intent marker left by a
       crash/timeout between the intent persist and the delivery stamp.
       ``on_unknown="fail_closed"`` suppresses (possible silent miss; the
       operator reconciles); ``on_unknown="fail_open"`` (default) does NOT
       suppress (the write fires, possible duplicate — usually recoverable).

    A first-time write (no marker), a changed-payload/target re-run (a
    DIFFERENT derived key), and a DEFINITE-failure re-run (the intent marker
    was resolved to ``no_delivery_confirmed: True`` — the connector's result
    reported failure; a connector that RAISED is ambiguous instead and its
    intent marker stays in-flight) are NEVER suppressed — the definite failure
    re-fires under BOTH modes (FAR-458: never suppress a definite failure).
    ``on_unknown="off"`` bypasses the gate entirely — the write always fires,
    never deduped.

    The fail-closed suppression envelope records ``delivery_done: False``
    (FAR-531 AC4): the suppressed write was NOT confirmed delivered — claiming
    otherwise would misreport a suppressed-never-fired write as delivered.
    (Suppressed ≠ delivered.)

    ``on_unknown`` (FAR-458) is the per-connector-per-write idempotency mode read
    from the connector's write op config (see ``ConnectorBase.on_unknown_for`` /
    ``_connector_on_unknown``). The default ``fail_open`` preserves the
    pre-existing fail-open gate contract: an ambiguous-but-unconfirmed delivery is
    re-attempted rather than silently dropped. A CONFIRMED-delivered write is
    still suppressed in every mode except ``off``.

    ``resource`` / ``filters`` / ``data`` (MAJOR 2) are the FULL write identity
    folded into the derived key (via :func:`_connector_write_payload_hash`) on
    BOTH this gate side and the marker-stamp side, so a re-run that edits the
    content OR the write target (resource / ``provider_ref``) derives a
    DIFFERENT key and is NOT suppressed (the edit or new target is never
    silently deduped), while an unchanged re-run reuses the same key and IS
    suppressed. Threads the write-content ``payload`` into the key derivation.

    Fail-open in every direction (missing run id / session factory / persisted
    key, killswitch off, DB error, malformed key) returns ``None`` — the write
    proceeds, never blocked. The killswitch
    ``connector_write_gate_enabled`` is GENUINELY OPT-IN: it defaults to
    ``False`` (set in ``modulo.settings``), so a deploy never silently suppresses
    byte-identical re-executed connector writes — a behavioural change vs. the
    pre-FAR-458 contract where every visit fired. Operators enable it explicitly.
    """
    if session_factory is None or not run_id:
        return None
    # QA Fix 3: the per-op ``off`` bypass + the opt-in killswitch live in ONE
    # shared eligibility helper (also consumed by the intent-marker writer), so
    # "gate can act" and "intent marker written" can never drift apart. The
    # ``off`` check short-circuits before the killswitch and the marker read
    # (the gate is bypassed entirely for that op).
    if not _connector_gate_enabled(on_unknown, node_id=node_id, run_id=run_id):
        return None
    payload = _connector_write_payload_hash(resource=resource, filters=filters, data=data)
    markers, persisted_key = await _read_connector_idempotency_gate_state(
        session_factory,
        run_id=run_id,
        org_id_raw=org_id_raw,
        node_id=node_id,
    )
    if not persisted_key:
        return None
    try:
        suppressed = read_before_write_suppression(
            markers,
            run_ref=persisted_key,
            node_ref=node_id,
            index=None,
            payload=payload,
        )
    except ValueError:
        return None
    if suppressed:
        _log.info(
            "connector.idempotency_gate.suppressed_write",
            extra={"run_id": run_id, "node_id": node_id},
        )
        return _idempotency_gate_skipped_envelope(node_id, gate_tag="connector_write_suppressed")
    if on_unknown == "fail_closed":
        try:
            ambiguous = read_before_write_ambiguous(
                markers,
                run_ref=persisted_key,
                node_ref=node_id,
                index=None,
                payload=payload,
            )
        except ValueError:
            ambiguous = False
        if ambiguous:
            _log.info(
                "connector.idempotency_gate.fail_closed_suppressed",
                extra={"run_id": run_id, "node_id": node_id},
            )
            # FAR-531 AC4: the suppressed write is NOT confirmed delivered — the
            # envelope must not claim ``delivery_done: True`` for it.
            return _idempotency_gate_skipped_envelope(node_id, gate_tag="connector_write_fail_closed", delivered=False)
    return None


# FAR-215 mid-run conformance re-check context. Set per-run by the executor
# (before graph streaming) so the node builders — created at graph-compile time
# via build_graph_from_json — can perform the capability re-check at NODE RUN
# TIME against the live manifest without threading the session factory / org /
# environment profile through every node builder signature.
#
# The tuple also carries the executor's HOISTED claim discovery: the claimed
# guardrail DTOs for the pipeline (one query per run) and a fail-closed marker
# for a run-start load failure. ``_run_conformance_gate`` forwards these to
# ``check_node_start`` so the per-node path pays zero guardrail-load queries.


def set_conformance_ctx(
    session_factory: Any,
    org_id: Any,
    environment_profile_id: Any,
    pipeline_id: Any,
    claimed_guardrails: list[Any] | None = None,
    claims_load_failed: bool = False,
    run_id: Any = None,
) -> None:
    """Set the run-scoped conformance context (executor calls before streaming).

    *claimed_guardrails* is the hoisted per-run list of claimed guardrail DTOs
    (computed once by the executor); ``claims_load_failed`` marks a run-start
    load failure so the node gate fails CLOSED rather than skipping claims.

    *run_id* is appended for the continuous-improvement node wrappers (FAR-2939),
    which record findings and coverage against the run. It is optional and last
    so every existing positional caller is unchanged; a wrapper that needs it
    treats its absence as "not in a run" and logs rather than guessing.
    """
    _conformance_ctx_cv.set((session_factory, org_id, environment_profile_id, pipeline_id, claimed_guardrails, claims_load_failed, run_id))


def get_run_id_from_conformance_ctx() -> Any:
    """Return the run id from the conformance context, or ``None`` when absent.

    Older contexts (and unit tests that build a six-element tuple) have no
    run id; the continuous-improvement wrappers then skip persistence with a
    log rather than fabricating one.
    """
    ctx = _conformance_ctx_cv.get()
    if ctx is None or len(ctx) < 7:
        return None
    return ctx[6]


# FIX E: mode-resolution helper — single source of truth, replaces 3 copy-pasted blocks
# FAR-899: bound the mode-resolution DB read (3s — a hung DB must fail open to
# the last-known-good cache / env / default, never hang the node hot path).


# ---------------------------------------------------------------------------
# FIX 6 (FAR-898): defensive schema bounds — reject schemas that are
# likely to 400 or hang the provider before they reach the model.
# ---------------------------------------------------------------------------

_MAX_SCHEMA_BYTES = 100_000  # 100 KB — prevents oversized payloads
_MAX_SCHEMA_DEPTH = 10  # prevents pathological nesting


def _is_safe_schema(schema: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(True, "")`` when *schema* is within provider-safe bounds.

    Rejects schemas that are not a dict, are not JSON-serialisable, exceed
    a max serialised size, exceed a max nesting depth, or contain an
    external ``$ref`` (a ``$ref`` whose value is not a local ``#...``
    pointer).  On rejection the caller falls back to no native structured
    output — the schema is NOT sent to the provider.
    """
    if not isinstance(schema, dict):
        return False, "schema is not a dict"

    try:
        serialised = json.dumps(schema)
    except (TypeError, ValueError):
        # Defensive: output_schema_json is sourced from node_def JSON and is
        # therefore serialisable today, but a TypeError (non-serialisable
        # value) or ValueError (e.g. a circular reference) must fall back to
        # no native structured output rather than raise before dispatch.
        return False, "schema is not JSON-serialisable"
    if len(serialised) > _MAX_SCHEMA_BYTES:
        return False, f"schema serialises to {len(serialised)} bytes (max {_MAX_SCHEMA_BYTES})"

    depth = _schema_depth(schema)
    if depth > _MAX_SCHEMA_DEPTH:
        return False, f"schema nesting depth {depth} exceeds max {_MAX_SCHEMA_DEPTH}"

    if _schema_has_external_ref(schema):
        return False, "schema contains external $ref (not a local # pointer)"

    return True, ""


def _schema_depth(obj: Any, current: int = 0) -> int:
    """Recursive nesting depth of a JSON-like object, capped at the limit."""
    if current > _MAX_SCHEMA_DEPTH:
        return current
    if isinstance(obj, dict):
        return max((_schema_depth(v, current + 1) for v in obj.values()), default=current)
    if isinstance(obj, list):
        return max((_schema_depth(v, current + 1) for v in obj), default=current)
    return current


def _schema_has_external_ref(obj: Any) -> bool:
    """True when *obj* contains a ``$ref`` that is not a local ``#`` pointer."""
    if isinstance(obj, dict):
        if "$ref" in obj:
            ref = obj["$ref"]
            if isinstance(ref, str) and not ref.startswith("#"):
                return True
        return any(_schema_has_external_ref(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_schema_has_external_ref(v) for v in obj)
    return False


# ---------------------------------------------------------------------------
# FAR-900: schema profile resolution + provider extraction
# ---------------------------------------------------------------------------


def _extract_provider_id(backend: Any) -> str | None:
    """Extract the provider identifier from a backend's ``backend_id``.

    Backend IDs follow the pattern ``"<provider>/<model_id>"`` (e.g.
    ``"openai/gpt-4"``, ``"anthropic/claude-sonnet-4-6"``).  Returns the
    lowercased provider prefix, or ``None`` when the ID does not match
    the expected pattern.
    """
    backend_id = getattr(backend, "backend_id", None)
    if not isinstance(backend_id, str) or "/" not in backend_id:
        return None
    return backend_id.split("/", 1)[0].lower()


async def _invoke_node_model(
    rendered_prompt: str,
    model_backend_id_str: str,
    node_id: str,
    output_schema_json: dict[str, Any] | None = None,
    schema_profile: SchemaProfile | None = None,
    _native_output_flag: list[bool] | None = None,
) -> Any:
    """Invoke the configured model backend and return its parsed output.

    Resolves the ModelBackendHub (ContextVar), builds a HumanMessage from the
    rendered prompt, invokes the backend, and best-effort JSON-parses a
    string response. Raises when the hub is unavailable.

    When *output_schema_json* is truthy and the backend declares
    ``supports_native_structured_output``, the schema is rendered for the
    target profile (FAR-900) and the RENDERED schema is forwarded to the
    provider's native structured-output decoding path (so translation actually
    takes effect).  An empty dict ``{}`` is treated as "no schema" (truthiness
    guard).  Before dispatch the rendered schema is bounds-checked (size,
    depth, external ``$ref``); if it fails (e.g. ``$ref`` inlining amplified
    it past a limit) the raw schema is sent when IT passes bounds, otherwise
    no native structured output is requested.

    Best-effort: if rendering fails, falls back to the raw schema and
    continues — the node must never fail because of translation.
    """
    from farna.core.pipeline_engine.decorator import get_model_backend_hub

    hub = get_model_backend_hub()
    if hub is None:
        raise RuntimeError(f"ModelBackendHub not available for node {node_id!r}")

    backend_id = uuid.UUID(model_backend_id_str)
    backend = await hub.get(backend_id)

    messages = [HumanMessage(content=rendered_prompt)]
    invoke_kwargs: dict[str, Any] = {}
    # FIX 2 (FAR-898): truthiness guard — an empty dict {} is treated as "no
    # schema", matching the prior None guard behaviour while also catching
    # the degenerate empty-schema case.
    # FAR-900: render the schema for the target provider before dispatch.
    # The effective profile defaults to "verbatim" when None (no override).
    if output_schema_json and backend.supports_native_structured_output:
        invoke_kwargs = _prepare_native_output_schema(
            output_schema_json,
            backend,
            schema_profile=schema_profile,
            node_id=node_id,
            native_output_flag=_native_output_flag,
        )
    response = await backend.invoke(messages, **invoke_kwargs)

    content = response.content if hasattr(response, "content") else str(response)
    output_data: Any = content
    if isinstance(content, str):
        with suppress(json.JSONDecodeError, ValueError):
            output_data = json.loads(content)
    return output_data


def _prepare_native_output_schema(
    output_schema_json: dict[str, Any],
    backend: Any,
    *,
    schema_profile: SchemaProfile | None,
    node_id: str,
    native_output_flag: list[bool] | None,
) -> dict[str, Any]:
    """Build the ``invoke_kwargs`` for native structured output (FAR-898 / FAR-900).

    Renders the schema for the target provider profile, bounds-checks the
    RENDERED copy (inlining can amplify a schema past the size/depth limits),
    then falls back to the RAW schema when it passes bounds (the provider
    resolves ``$ref`` itself), and finally to no native schema at all.
    Best-effort: a rendering failure never blocks the node.
    """
    invoke_kwargs: dict[str, Any] = {}
    effective_profile: SchemaProfile = schema_profile or "verbatim"
    provider_id = _extract_provider_id(backend)
    # Bounds-check the RAW schema as the fallback: rendering inlines
    # ``$ref``s and can amplify a schema past the limits, in which case we
    # send the raw schema (which the provider resolves itself) rather than
    # silently dropping native structured output.
    raw_ok, _raw_reason = _is_safe_schema(output_schema_json)
    try:
        rendered = render_for_profile(output_schema_json, effective_profile, provider_id)
        schema_to_check = rendered.schema
        if rendered.skipped:
            _log.info(
                "node_model.schema_render_skipped",
                extra={
                    "node_id": node_id,
                    "profile": effective_profile,
                    "reason": rendered.skip_reason,
                },
            )
    except Exception:
        # Best-effort: rendering failure must never block the node.
        _log.warning(
            "node_model.schema_render_failed; falling back to verbatim",
            extra={"node_id": node_id, "profile": effective_profile},
            exc_info=True,
        )
        schema_to_check = output_schema_json
    rendered_ok, rendered_reason = _is_safe_schema(schema_to_check)
    if rendered_ok:
        invoke_kwargs["output_schema"] = schema_to_check
        if native_output_flag is not None:
            native_output_flag[0] = True
    elif raw_ok:
        invoke_kwargs["output_schema"] = output_schema_json
        if native_output_flag is not None:
            native_output_flag[0] = True
    else:
        _log.warning(
            "node_model.schema_bounds_rejected",
            extra={"node_id": node_id, "reason": rendered_reason},
        )
    return invoke_kwargs


def _finalize_node_result(
    node_id: str,
    output_data: Any,
    output_schema_json: dict[str, Any] | None,
    routing_mode: str | None,
    *,
    mode: str = "lenient",
    schema_id: str = "unknown",
    schema_version: int = 0,
    _repair_invoke_fn: Any | None = None,
    resolved_profile: str | None = None,
    native_output: bool = False,
) -> dict[str, Any]:
    """Validate schema, build the node artifact result, and surface a routed hop."""
    # FAR-902: accumulated enforcement payload for the caller to persist.
    _result_enforcement: dict[str, Any] | None = None
    if isinstance(output_schema_json, dict) and output_schema_json:
        # FAR-902: collect repair stats for the enforcement record.
        _repair_info: dict[str, int] = {}
        try:
            outcome, errors, effective_output = _validate_against_schema(
                output_data,
                output_schema_json,
                mode=mode,
                schema_id=schema_id,
                schema_version=schema_version,
                _repair_invoke_fn=_repair_invoke_fn,
                _repair_info=_repair_info,
            )
        except OutputSchemaValidationError as _schema_exc:
            # FAR-902 (D3): a terminal validation failure must STILL produce an
            # enforcement record — the most severe outcomes (repair_exhausted /
            # native_decode_failed / native_decode_not_json / lenient required
            # violation) would otherwise never reach schema_enforcement_json.
            # The record rides on the exception for the caller to persist
            # before terminalization; the exception is re-raised unchanged.
            _schema_exc.enforcement_record = _build_error_enforcement_record(
                _schema_exc,
                resolved_profile=resolved_profile,
                native_output=native_output,
                repair_info=_repair_info,
            )
            raise
        # A successful strict-mode repair replaces the schema-invalid payload;
        # otherwise effective_output IS output_data. Never emit a payload that
        # failed the declared contract after repair reported success.
        output_data = effective_output
        # FAR-902: build the enforcement record for the caller to persist.
        # The record is attached to the result dict under a reserved key so
        # the caller (``_node``) can extract and persist it to
        # ``run_node_outputs`` BEFORE terminalization (D3 ordering).
        from farna.core.pipeline_engine.schema_enforcement import build_enforcement_record

        _enforcement_payload = build_enforcement_record(
            outcome=outcome,
            resolved_profile=resolved_profile,
            native_output=native_output,
            repair_attempts=_repair_info.get("repair_attempts", 0),
            wasted_attempts=_repair_info.get("wasted_attempts", 0),
            validation_errors=errors,
        )
        # ``build_enforcement_record`` returns None only for NO_SCHEMA, which
        # cannot occur here (the block is guarded by a non-empty schema), but
        # assigning directly is equivalent and keeps the None-safe contract.
        _result_enforcement = _enforcement_payload
        # Log outcome for observability
        if errors:
            _log.info(
                "schema_validation.outcome",
                extra={"node_id": node_id, "outcome": outcome, "error_count": len(errors)},
            )

    result: dict[str, Any] = {
        "artifacts": [{"node_id": node_id, "status": "completed", "output": output_data}],
        "output": output_data,
    }

    # FAR-902: carry the enforcement record for the caller to persist.
    if _result_enforcement is not None:
        result["_schema_enforcement_record"] = _result_enforcement

    # Extract _next_node from LLM routing output for the router.
    if routing_mode == "llm" and isinstance(output_data, dict):
        next_node = output_data.pop("_next_node", None)
        if next_node is not None:
            result["_llm_next_node"] = next_node

    return result


def _build_repair_invoke(model_backend_id_str: str) -> Any:
    """Build the strict-mode repair re-invoke callable for an agent node.

    FIX B (FAR-899): the standard agent path has access to the
    ModelBackendHub and can re-invoke the same backend with the repair
    prompt. ``run_repair_loop`` calls this SYNCHRONOUSLY while the node
    coroutine is already on the event loop, so bridge to the async backend
    with ``run_coroutine_sync`` (the same worker-loop bridge the model-judge
    callable uses, bounded per FAR-1652). An async repair fn here would hand
    ``json.loads`` an un-awaited coroutine and crash the node instead of
    repairing it.

    The backend id is parsed safely - non-UUID backend ids (mock/stub/aliased
    backends, common in unit tests and some real graphs) must not crash the
    node: when the id cannot be resolved to a UUID this returns ``None``,
    skipping the repair invoke entirely so the node takes the existing
    documented hard-fail path (strict-mode validation failures are terminal).
    """
    from farna.core.pipeline_engine.decorator import get_model_backend_hub

    hub = get_model_backend_hub()
    backend_id = _parse_uuid_opt(model_backend_id_str)
    if backend_id is None:
        return None

    def _std_repair_invoke(prompt: str) -> str:
        """Re-invoke the same model backend with the repair prompt."""
        if hub is None:
            raise RuntimeError("ModelBackendHub not available for repair invoke")
        resp = run_coroutine_sync(invoke_backend(hub, backend_id, [HumanMessage(content=prompt)]))
        return resp.content if hasattr(resp, "content") else str(resp)

    return _std_repair_invoke


async def _stamp_schema_enforcement(
    record: Any,
    *,
    node_id: str,
    state: dict[str, Any],
) -> None:
    """Persist a FAR-902 schema-enforcement record before terminalization.

    D3 ordering: the record rides on the result (success arm) or on the
    ``OutputSchemaValidationError`` (terminal-failure arm) and is written
    UNCHANGED to ``run_node_outputs`` via the conformance-context session
    factory BEFORE the node result returns / the exception propagates.
    Persistence is best-effort - any error is logged and swallowed by
    ``_persist_enforcement_record_best_effort`` (``CancelledError`` still
    propagates). A ``None`` record is a no-op inside that helper.
    """
    ctx = get_conformance_ctx()
    session_factory = ctx[0] if ctx is not None else None
    org_id = ctx[1] if ctx is not None else None
    run_id = state.get("_run_id")
    await _persist_enforcement_record_best_effort(
        record,
        session_factory=session_factory,
        run_id=run_id,
        org_id=org_id,
        node_id=node_id,
        attempt_key=(f"run:{run_id}:node:{node_id}:agent" if run_id is not None else None),
    )


async def _run_agent_node(
    node_def: dict[str, Any],
    state: dict[str, Any],
    *,
    node_id: str,
    model_backend_id_str: str,
    prompt_template: str,
    raw_input: Any,
    dag_ancestor_ids: frozenset[str] | None,
) -> dict[str, Any]:
    """Render, invoke, validate and finalize an agent (model-backed) node.

    The agent path after ``_dispatch_node`` handed over a resolved backend:
    scope the run_context view (FAR-418), inject declared work-item refs
    (FAR-794/795), render the prompt (FAR-332/342), invoke the model backend
    (FAR-898/899/900), validate the output, and carry the FAR-902
    schema-enforcement record off to retention BEFORE the node result is
    returned (D3 ordering) - the record never leaks into node telemetry.
    """
    run_context: dict[str, Any] = state.get("run_context") or {}
    output_schema_json = node_def.get("output_schema_json")

    # FAR-418: context_scope - the agent's run_context VIEW (the keys fed to
    # the prompt template) is allowlist-gated to the node's need-to-know set.
    # The machinery reads (run_overrides, autonomy) still use the full
    # run_context so internal control keys are never starved.
    _node_cap = node_def.get("capability_scope") or {}
    scoped_run_context = filter_run_context_scope(run_context, _node_cap.get("context_scope"))
    # FAR-418 (MAJOR-3 fix): the need-to-know boundary must also bind the
    # ``state.run_context`` view. ``state`` otherwise carries the full,
    # unscoped run_context, so a template could read gated keys via
    # ``{{ state.run_context.<key> }}`` and defeat the boundary. Pass a
    # shallow copy with the scoped run_context in place - the live state dict
    # is never mutated.
    scoped_state = dict(state)
    scoped_state["run_context"] = scoped_run_context
    # FAR-794 slice 2b: declare-and-inject the run's refs when
    # THIS node's input schema declares ``work_item_refs`` - read-only at
    # node start, never failing the node (a read failure yields [], not a
    # raise), and capped deterministically by the unified refs cap.
    # FAR-795: the injection is now the FULL set - create-time refs plus
    # the refs emitted by this node's DAG ancestors (folded from the
    # accumulated artifacts; skipped/failed attempts contribute per
    # status), deduped and capped over the union by the pure collector.
    # ``dag_ancestor_ids`` is frozen at compile time from graph_json
    # (graph_cache); a None (unthreaded caller) degrades to create-time
    # refs only, never to a raise.
    node_work_item_refs = _node_ancestor_injected_work_item_refs(node_id, run_context, state, dag_ancestor_ids) if _node_declares_work_item_refs(node_def) else None
    rendered_prompt, routing_mode = _render_agent_prompt(
        state=scoped_state,
        run_context=scoped_run_context,
        raw_input=raw_input,
        prompt_template=prompt_template,
        node_def=node_def,
        work_item_refs=node_work_item_refs,
    )

    # FAR-900: resolve the schema_profile for rendering before dispatch.
    _node_schema_profile = _resolve_schema_profile(node_def)
    # FAR-902: track whether the provider actually used native structured output.
    _native_output_flag: list[bool] = [False]
    output_data = await _invoke_node_model(
        rendered_prompt,
        model_backend_id_str,
        node_id,
        output_schema_json=output_schema_json,
        schema_profile=_node_schema_profile,
        _native_output_flag=_native_output_flag,
    )

    # FAR-899: schema validator mode - resolved from the effective-setting
    # store (org.settings_json -> system_config -> env var -> "lenient").
    # FIX E: single helper replaces 3 copy-pasted blocks.
    _ctx = get_conformance_ctx()
    _sf = _ctx[0] if _ctx is not None else None
    _schema_validator_mode = await _resolve_schema_validator_mode(
        state,
        session_factory=_sf,
        node_id=node_id,
    )

    # FIX B: create a repair invoke callable so the repair loop is reachable
    # (rationale lives in ``_build_repair_invoke``).
    _repair_fn = _build_repair_invoke(model_backend_id_str)

    try:
        _node_result = _finalize_node_result(
            node_id,
            output_data,
            output_schema_json,
            routing_mode,
            mode=_schema_validator_mode,
            schema_id=node_def.get("output_schema_id", "unknown"),
            schema_version=node_def.get("output_schema_version", 0),
            _repair_invoke_fn=_repair_fn,
            resolved_profile=_node_schema_profile or "verbatim",
            native_output=_native_output_flag[0],
        )
    except OutputSchemaValidationError as _schema_exc:
        # FAR-902 (D3): persist the terminal-failure enforcement record
        # BEFORE the node is terminalized, then re-raise unchanged.
        await _stamp_schema_enforcement(
            getattr(_schema_exc, "enforcement_record", None),
            node_id=node_id,
            state=state,
        )
        raise

    # FAR-902: persist the enforcement record BEFORE terminalization.
    # The record was built by _finalize_node_result and carried on the
    # result dict under ``_schema_enforcement_record``.  Persist it via
    # the conformance-context session_factory and remove it from the
    # result so it never leaks into node telemetry (D3 ordering).
    _enforcement_rec = _node_result.pop("_schema_enforcement_record", None)
    if _enforcement_rec is not None:
        await _stamp_schema_enforcement(_enforcement_rec, node_id=node_id, state=state)

    return _node_result


def make_node_fn(
    node_def: dict[str, Any],
    *,
    role: str | None = None,
    timeout: float | None = None,
    max_input_length: int | None = None,
    token_budget: int | None = None,  # NOSONAR S1172 - API kwarg (graph_cache); budget enforced at executor level
    dag_ancestor_ids: frozenset[str] | None = None,
) -> Any:
    """Return a decorated async node function for use in a StateGraph.

    Renders the agent's prompt template against state via SandboxedEnvironment,
    invokes the configured model backend via ModelBackendHub, validates the
    output against the output schema (if defined), and returns the result
    in state["artifacts"] and state["output"].

    Nodes without a ``model_backend_id`` (connector-bindings, etc.) return a
    stub artifact without invoking a model.

    When *max_input_length* is set, input text from ``run_context["input"]`` is
    truncated before being passed to the LLM.

    When *token_budget* is set, per-node token budget is enforced at the
    executor level via ``node_token_budgets`` during ``_stream_graph()``.
    The closure is a thin orchestrator: ``_dispatch_node`` runs the node-start
    gates and stub branches (FAR-215/764/1115, truncation, FAR-332/342
    overrides), while ``_run_agent_node`` scopes, renders, invokes,
    validates and carries the FAR-902 enforcement record to retention.
    """
    node_id: str = str(node_def["id"])

    @cancellable_node(timeout=timeout, role=role)
    async def _node(state: dict[str, Any]) -> dict[str, Any]:
        # Thin orchestrator (S3776 structural split): the node-start gates,
        # stub branches, truncation and run overrides live in
        # ``_dispatch_node``; the agent path (scope, render, invoke,
        # validate, FAR-902 enforcement carry) lives in ``_run_agent_node``.
        agent_id = _parse_uuid_opt(node_def.get("agent_id"))
        stub, model_backend_id_str, prompt_template, raw_input = await _dispatch_node(
            node_def,
            state,
            node_id=node_id,
            agent_id=agent_id,
            max_input_length=max_input_length,
        )
        if stub is not None:
            return stub
        return await _run_agent_node(
            node_def,
            state,
            node_id=node_id,
            model_backend_id_str=model_backend_id_str,
            prompt_template=prompt_template,
            raw_input=raw_input,
            dag_ancestor_ids=dag_ancestor_ids,
        )

    _node.__name__ = f"node_{node_id}"
    return _node


def _parse_router_rules(
    rules: list[dict[str, Any]],
) -> tuple[list[tuple[str | None, str | None]], str | None]:
    """Split Router rules into ``(rule_targets, default_target)``.

    ``rule_targets`` holds ``(guard_expr, target)`` for every non-default rule;
    the first ``default`` rule's target becomes ``default_target``. The guards
    are evaluated through the shared JMESPath evaluator so Router and the
    conditional-edge compile path share ONE truthiness rule.
    """
    rule_targets: list[tuple[str | None, str | None]] = []
    default_target: str | None = None
    for rule in rules:
        target = rule.get("target") or rule.get("target_port")
        if rule.get("default"):
            default_target = target
            continue
        rule_targets.append((rule.get("guard"), target))
    return rule_targets, default_target


def _first_matching_rule_target(
    state: dict[str, Any],
    rule_targets: list[tuple[str | None, str | None]],
) -> str | None:
    """First rule whose guard matches *state* (first-match-wins), or ``None``.

    A rule with no target is skipped — its guard is not even evaluated (the
    ``and`` short-circuits), matching the original inline loop.
    """
    for guard, target in rule_targets:
        if target is not None and evaluate_jmespath_condition(state, guard):
            return target
    return None


def _classifier_rule_target(state: dict[str, Any], rules: list[dict[str, Any]]) -> str | None:
    """Target of the rule whose ``label`` matches the LLM routing decision.

    LLM routing mode (``mode == "classifier"``) matches the ``_llm_next_node``
    state value against each rule's ``label``. Returns ``None`` when the state
    carries no decision or no rule label matches (the caller falls back to the
    default rule).
    """
    label = state.get("_llm_next_node")
    if label is None:
        return None
    for rule in rules:
        if rule.get("label") == label:
            matched: str | None = rule.get("target") or rule.get("target_port")
            if matched is not None:
                return matched
    return None


def make_router_node_fn(
    router_config: dict[str, Any],
    *,
    node_id: str | None = None,
) -> Callable[[dict[str, Any]], str]:
    """Build a LangGraph *routing* function for a Router node (FAR-402 P1 / F2-A).

    Evaluates ordered ``rules`` ``{guard (JMESPath), target}`` against state,
    first-match-wins. An explicit ``default`` rule maps to its target. LLM
    routing mode (``mode == "classifier"``) matches the ``_llm_next_node`` state
    value against each rule's ``label`` (falling back to the default rule).

    The function reuses the shared JMESPath evaluator
    (:func:`evaluate_jmespath_condition`) — the same engine the existing
    conditional-edge compile path uses — so Router lowers onto that machinery.
    Every other branching primitive shares one truthiness rule.

    When no rule matches and there is no ``default`` rule, raises
    :class:`RouterNoMatchError` so the executor terminalizes the run with the
    ``router_no_match`` status (a terminal, non-failure outcome). Compile-time
    default-rule enforcement (see :func:`_validate_router_config`) is the
    primary guard; this runtime raise is the backstop for a mis-configured
    graph that slipped past validation.
    """
    rules: list[dict[str, Any]] = list(router_config.get("rules", []))
    classifier_mode: bool = router_config.get("mode") == "classifier"
    rule_targets, default_target = _parse_router_rules(rules)

    def _router(state: dict[str, Any]) -> str:
        first = _first_matching_rule_target(state, rule_targets)
        if first is not None:
            return first
        if classifier_mode:
            matched = _classifier_rule_target(state, rules)
            if matched is not None:
                return matched
        if default_target:
            return default_target
        raise RouterNoMatchError(node_id=node_id)

    _router.__name__ = f"router_{node_id}" if node_id else "router"
    return _router


def _manual_resume_output(
    decision: dict[str, Any],
    output_schema_json: dict[str, Any] | None,
    *,
    mode: str = "lenient",
    schema_id: str = "unknown",
    schema_version: int = 0,
    _repair_invoke_fn: Any | None = None,
) -> dict[str, Any] | None:
    """Manual output carried by a decision stamped for THIS node, schema-validated.

    A decision's ``output`` that is not a dict resumes with ``None`` (the node
    completes with no human payload). When the node declares an
    ``output_schema_json`` and an output IS present, it is validated before
    the node continues.
    """
    resume_data = decision.get("output")
    manual_output: dict[str, Any] | None = resume_data if isinstance(resume_data, dict) else None
    if output_schema_json and manual_output is not None:
        _validate_against_schema(
            manual_output,
            output_schema_json,
            mode=mode,
            schema_id=schema_id,
            schema_version=schema_version,
            _repair_invoke_fn=_repair_invoke_fn,
        )
    return manual_output


def _manual_completion_artifact(node_id: str, manual_output: dict[str, Any] | None) -> dict[str, Any]:
    """State envelope for a completed manual node."""
    return {
        "artifacts": [
            {
                "node_id": node_id,
                "status": "completed",
                "human_output": manual_output,
            }
        ],
        "manual_output": manual_output,
    }


def make_manual_node_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,  # NOSONAR S1172 - API kwarg (graph_cache); manual nodes never time out
) -> Any:
    """Return a node function for a manual-input node.

    The node immediately interrupts and waits for human output. On resume the
    output is validated against output_schema_id (if defined) before continuing.
    """
    node_id: str = str(node_def["id"])
    output_schema_json: dict[str, Any] | None = node_def.get("output_schema_json")
    manual_prompt: str = node_def.get("manual_prompt", "")

    async def _manual_node(state: dict[str, Any]) -> dict[str, Any]:
        # Check if this is a resume with human output.
        # FAR-541: the decision must be STAMPED with THIS node's id —
        # ``_hitl_decision`` persists in state for the whole run, so a decision
        # made at an earlier gate must never complete this node (historically
        # with ``manual_output=None``). A mismatched/missing stamp fails
        # closed: the node re-interrupts and keeps waiting for its own input.
        decision = state.get("_hitl_decision")
        stamped_gate = decision.get("review_id") if isinstance(decision, dict) else None
        if isinstance(decision, dict) and stamped_gate == node_id:
            # FAR-899: schema validator mode — resolved from the effective-
            # setting store (org.settings_json → system_config → env var →
            # "lenient").  FIX E: single helper replaces 3 copy-pasted blocks.
            _mctx = get_conformance_ctx()
            _msf = _mctx[0] if _mctx is not None else None
            _schema_validator_mode = await _resolve_schema_validator_mode(
                state,
                session_factory=_msf,
                node_id=node_id,
            )

            # FIX B: manual path has no model backend — repair invoke is
            # explicitly None. Strict-mode validation failures are terminal
            # with no auto-repair (the human provides the output, not a model).
            manual_output = _manual_resume_output(
                decision,
                output_schema_json,
                mode=_schema_validator_mode,
                schema_id=node_def.get("output_schema_id", "unknown"),
                schema_version=node_def.get("output_schema_version", 0),
                _repair_invoke_fn=None,  # FIX B: no model backend for manual nodes
            )

            _log.info(
                "manual_node.completed",
                extra={
                    "node_id": node_id,
                    "has_output_schema": output_schema_json is not None,
                },
            )

            return _manual_completion_artifact(node_id, manual_output)
        if decision is not None:
            _log.warning(
                "manual_node.foreign_decision_ignored",
                extra={"node_id": node_id, "decision_review_id": stamped_gate},
            )

        # First invocation —  record pending artifact and interrupt.
        artifacts: list[dict[str, Any]] = list(state.get("artifacts") or [])
        artifacts.append({"node_id": node_id, "status": "awaiting_human"})
        state["artifacts"] = artifacts

        _log.info(
            "manual_node.awaiting_human",
            extra={
                "node_id": node_id,
                "prompt": manual_prompt or "",
            },
        )

        decision = interrupt(
            {
                "manual": True,
                # FAR-541 (iteration 3): the interrupt payload carries its own
                # identity stamp. ``_handle_graph_interrupt`` keys the pending
                # claim row on ``review_id`` VERBATIM — without this member the
                # manual node's claim row was keyed "" (invisible to the
                # recover-node 422 guard, unclaimable through the HITL API).
                # The stamp equals the node id, matching the consumer's check.
                "review_id": node_id,
                "node_id": node_id,
                "prompt": manual_prompt,
                "output_schema_id": node_def.get("output_schema_id"),
            }
        )
        return await _manual_node({**state, "_hitl_decision": decision})

    _manual_node.__name__ = f"manual_{node_id}"
    return _manual_node


def _licence_gate_input_map(raw_input: Any, key: str, *, required: bool) -> dict[str, str] | None:
    """Validate a manifest / inventory map from ``run_context.input``."""
    from farna.core.licence_gate.errors import LicenceGateConfigurationError

    if not isinstance(raw_input, dict):
        raise LicenceGateConfigurationError("licence gate run input is not an object")
    value = raw_input.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, dict) or (required and not value):
        qualifier = "a non-empty" if required else "a"
        raise LicenceGateConfigurationError(f"licence gate run input '{key}' must be {qualifier} mapping")
    for entry_key, entry_value in value.items():
        if not isinstance(entry_key, str) or not isinstance(entry_value, str):
            raise LicenceGateConfigurationError(f"licence gate run input '{key}' must map strings to strings")
    return dict(value.items())


def _licence_gate_runtime_scope() -> tuple[Any, uuid.UUID, uuid.UUID]:
    """Resolve the run's session factory, org and pipeline (fail closed).

    Reads slots 0 (session factory), 1 (org) and 3 (pipeline) of the
    seven-element conformance tuple; the appended ``run_id`` (slot 6) is not
    used here.
    """
    from farna.core.licence_gate.errors import LicenceGateConfigurationError

    ctx = get_conformance_ctx()
    if ctx is None:
        raise LicenceGateConfigurationError("licence gate has no run conformance context")
    session_factory, org_raw, _environment_profile_id, pipeline_raw, *_rest = ctx
    org_id = _parse_uuid_opt(org_raw)
    pipeline_id = _parse_uuid_opt(pipeline_raw)
    if session_factory is None or org_id is None or pipeline_id is None:
        raise LicenceGateConfigurationError("licence gate cannot resolve the run's session, org or pipeline")
    return session_factory, org_id, pipeline_id


def make_licence_gate_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,
) -> Any:
    """Build the deterministic licence-and-dependency gate node (FAR-2935).

    The node reads the manifest snapshot from ``run_context.input``, resolves the
    pipeline's ``collection_install_id`` (the baseline/waiver scope), runs the
    deterministic scan + policy + baseline evaluation through
    :func:`farna.core.licence_gate.baseline.run_gate` (which RECORDS the verdict),
    and raises when the verdict blocks. It never calls a model: the downstream
    summary agent is the only model-using node.

    The verdict transaction commits BEFORE a blocking error is raised, so the
    persisted verdict is the blocking one even though the node/run fails.
    """
    node_id = str(node_def["id"])
    manifest_key = str(node_def.get("manifest_input_key") or "dependency_manifests")
    inventory_key = str(node_def.get("licence_inventory_input_key") or "licence_inventory")

    @cancellable_node(timeout=timeout, role="context_setter")
    async def _licence_gate_node(state: dict[str, Any]) -> dict[str, Any]:
        from farna.core.licence_gate.baseline import run_gate
        from farna.core.licence_gate.content import VERDICT_INPUT_KEY
        from farna.core.licence_gate.errors import LicenceGateBlockedError, LicenceGateConfigurationError
        from farna.db.models.pipeline import Pipeline

        run_context = dict(state.get("run_context") or {})
        raw_input = run_context.get("input") or {}
        manifests = _licence_gate_input_map(raw_input, manifest_key, required=True)
        inventory = _licence_gate_input_map(raw_input, inventory_key, required=False)
        session_factory, org_id, pipeline_id = _licence_gate_runtime_scope()

        assert manifests is not None  # required=True guarantees a mapping

        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            pipeline = await session.get(Pipeline, pipeline_id)
            if pipeline is None or pipeline.organisation_id != org_id:
                raise LicenceGateConfigurationError("licence gate cannot resolve the pipeline in this organisation")
            install_id = pipeline.collection_install_id
            if install_id is None:
                raise LicenceGateConfigurationError("licence gate pipeline is not bound to a collection install, so it has no baseline scope")
            verdict = await run_gate(
                session,
                org_id=org_id,
                install_id=install_id,
                manifests=manifests,
                licence_inventory=inventory,
            )

        verdict_dict = verdict.to_dict()
        if verdict.verdict == "fail":
            # The transaction above committed the blocking verdict.
            raise LicenceGateBlockedError(verdict_dict)
        updated_context = {**run_context, VERDICT_INPUT_KEY: verdict_dict}
        return {
            "artifacts": [{"node_id": node_id, "status": "completed", "output": verdict_dict}],
            "output": verdict_dict,
            "run_context": updated_context,
        }

    _licence_gate_node.__name__ = f"licence_gate_{node_id}"
    return _licence_gate_node


def _state_run_id(state: dict[str, Any]) -> str:
    """The run id carried in state, as a string ("" when absent)."""
    return str(state.get("_run_id", "") or "")


def _conformance_instance_ids(instance_id: uuid.UUID | None) -> list[uuid.UUID]:
    """Singleton list for the conformance gate, or an empty list."""
    return [instance_id] if instance_id is not None else []


async def _connector_write_gate_phase(
    state: dict[str, Any],
    session_factory: Callable[..., Any] | None,
    node_id: str,
    connector: Any,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """FAR-458 / FAR-531 pre-write phase for a connector WRITE.

    Only a WRITE is side-effecting; a query never double-submits. The gate
    reads the run's persisted idempotency key + markers, and suppresses a
    CONFIRMED-delivered duplicate (matching key + ``delivery_done``) in EVERY
    mode, and additionally suppresses an AMBIGUOUS (matching key, no
    ``delivery_done``, no ``no_delivery_confirmed``) write when the
    connector's ``on_unknown`` policy is ``fail_closed``. Fail-open in every
    direction — no run id / session factory / persisted key, the killswitch,
    a DB error, or ``on_unknown="off"`` all proceed to send the write
    normally; default ``fail_open`` lets an unconfirmed write fire.

    FAR-531 intent marker (write-before / stamp-after): persisted AFTER the
    gate proceeds and BEFORE the upstream write fires, in the SAME slot the
    delivery stamp updates. A crash/timeout between here and the stamp leaves
    the marker in-flight — the ambiguous state fail_closed suppresses on a
    later attempt (the headline fix; fail_open re-fires, unchanged). Guarded
    by the killswitch + ``on_unknown != off`` — pointless when the gate can
    never suppress. Best-effort: an intent-write failure never fails the node.

    Returns ``(suppression_envelope, intent_active)``; a non-None envelope
    means the write must NOT fire (duplicate suppressed) and is returned from
    the node directly.
    """
    run_id = _state_run_id(state)
    on_unknown_mode = _connector_on_unknown(connector, resource)
    gate_result = await _connector_write_gate(
        session_factory,
        run_id=run_id,
        org_id_raw=state.get("_org_id"),
        node_id=node_id,
        resource=resource,
        filters=filters,
        data=data,
        on_unknown=on_unknown_mode,
    )
    if gate_result is not None:
        return gate_result, False
    intent_active = _connector_intent_marker_enabled(on_unknown_mode)
    if intent_active:
        # QA Fix 5: the intent persist (incl. its payload-hash computation)
        # must never fail the node BEFORE the write — any failure degrades to
        # "no marker" and the write still fires.
        try:
            await _persist_connector_write_intent(
                session_factory,
                run_id=run_id,
                org_id_raw=state.get("_org_id"),
                node_id=node_id,
                resource=resource,
                filters=filters,
                data=data,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception(
                "connector.connector_write_intent_persist_failed",
                extra={"run_id": run_id, "node_id": node_id},
            )
    return None, intent_active


async def _connector_write_outcome_for_state(
    session_factory: Callable[..., Any] | None,
    connector: Any,
    state: dict[str, Any],
    node_id: str,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    *,
    result: Any = None,
    intent_active: bool = False,
    exception: BaseException | None = None,
) -> None:
    """Resolve the connector-write marker for THIS node's run context (FAR-458)."""
    await _resolve_connector_write_outcome(
        session_factory,
        connector=connector,
        run_id=_state_run_id(state),
        org_id_raw=state.get("_org_id"),
        node_id=node_id,
        resource=resource,
        filters=filters,
        data=data,
        result=result,
        intent_active=intent_active,
        exception=exception,
    )


async def _connector_action_failure(
    session_factory: Callable[..., Any] | None,
    connector: Any,
    state: dict[str, Any],
    node_id: str,
    op: str,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    intent_active: bool,
    exc: Exception,
) -> NoReturn:
    """Classify a RAISED connector error and return a failure envelope.

    The raised connector error is classified by the SINGLE authority
    (``_resolve_connector_write_outcome``) as AMBIGUOUS — a raise cannot tell
    whether the write landed (read-timeout after dispatch vs pre-dispatch
    validation failure), so the in-flight intent marker is left AS-IS:
    fail_closed suppresses the re-fire ("possible silent miss"), fail_open
    re-fires (unchanged). No no-delivery evidence is persisted for a raise.

    The envelope is attached to a raised ``ConnectorNodeFailedError`` rather
    than returned. This preserves the P5 retry/edge/compensation wrapper and
    lets the executor recover the typed envelope at finalization (FAR-2090).
    """
    await _connector_write_outcome_for_state(
        session_factory,
        connector,
        state,
        node_id,
        resource,
        filters,
        data,
        result=None,
        intent_active=intent_active,
        exception=exc,
    )
    error_code = _CODE_CONNECTOR_FAILED if op not in {"write", "dispatch"} else _CODE_CONNECTOR_UNKNOWN
    envelope = {
        "artifacts": [
            {
                "node_id": node_id,
                "status": "failed",
                "error": str(exc),
                "error_code": error_code,
                "output": None,
            }
        ],
        "connector_failure": True,
        "error_code": error_code,
    }
    raise ConnectorNodeFailedError(node_id=node_id, envelope=envelope, cause=exc) from exc


async def _connector_success_phase(
    session_factory: Callable[..., Any] | None,
    connector: Any,
    state: dict[str, Any],
    node_id: str,
    op: str,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    intent_active: bool,
    result: Any,
) -> dict[str, Any] | None:
    """FAR-458 / FAR-531 AC6 post-action phase: stamp a confirmed write, guard output.

    A successful connector WRITE genuinely reached upstream — stamp the
    delivery marker (bounded, fail-open) so a re-run reusing the SAME
    persisted key suppresses the duplicate. The full write identity
    (resource + filters + data) is folded into the derived key on BOTH the
    gate and the stamp so a target/content edit derives a fresh key. Whether a
    non-raising result actually delivered is the connector's call
    (``write_reported_failure`` hook) — a reported failure is a DEFINITE
    no-delivery (the intent marker resolves to ``no_delivery_confirmed``),
    never a delivery stamp.

    Then enforces the FAR-418 secret-output hygiene guard. Returns the block
    envelope on violation, else ``None``.
    """
    if op == "write":
        reported_failure = _connector_write_reported_failure(connector, result)
        await _connector_write_outcome_for_state(
            session_factory,
            connector,
            state,
            node_id,
            resource,
            filters,
            data,
            result=result,
            intent_active=intent_active,
        )
        if reported_failure:
            guard_block = _guard_connector_secret_output(result, node_id)
            failure_reason = "Connector reported operation failure"
            guarded_output = result
            if guard_block is not None:
                failure_reason = str(guard_block["artifacts"][0]["error"])
                guarded_output = None
            return {
                "artifacts": [
                    {
                        "node_id": node_id,
                        "status": "failed",
                        "error": failure_reason,
                        "error_code": _CODE_CONNECTOR_FAILED,
                        "output": guarded_output,
                    }
                ],
                "connector_failure": True,
                "error_code": _CODE_CONNECTOR_FAILED,
            }
    return _guard_connector_secret_output(result, node_id)


async def _connector_invoke_phase(
    connector: Any,
    op: str,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    *,
    dispatch_action: str,
    await_completion: bool,
    dispatch_wait_seconds: float | None,
    session_factory: Callable[..., Any] | None,
    state: dict[str, Any],
    node_id: str,
    intent_active: bool,
) -> tuple[bool, Any]:
    """Run the connector action (+ optional dispatch wait).

    Returns ``(True, result)`` on success. A raised connector action is
    re-raised after its typed envelope is attached, so the P5 wrapper can apply
    retry, edge-retry, or compensation semantics.
    """

    try:
        result = await _run_connector_action(connector, op, resource, filters, data, dispatch_action=dispatch_action)
        if op == "dispatch" and dispatch_action == "trigger_run" and await_completion:
            # FAR-1141: trigger_run fired EXACTLY ONCE above; this loop only
            # observes the substrate until it settles or the window expires.
            result = await _await_dispatch_terminal(
                connector,
                result,
                wait_timeout=dispatch_wait_seconds or _DISPATCH_WAIT_TIMEOUT_DEFAULT_SECONDS,
            )
        return True, result
    except DispatchWaitTimeoutError:
        raise
    except Exception as exc:
        await _connector_action_failure(
            session_factory,
            connector,
            state,
            node_id,
            op,
            resource,
            filters,
            data,
            intent_active,
            exc,
        )
        raise AssertionError("_connector_action_failure must raise") from exc  # pragma: no cover


async def _run_connector_node_action(
    state: dict[str, Any],
    connector: Any,
    *,
    instance_id: uuid.UUID | None,
    node_id: str,
    op: str,
    dispatch_action: str,
    await_completion: bool,
    dispatch_wait_seconds: float | None,
    session_factory: Callable[..., Any] | None,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
) -> dict[str, Any]:
    suppress_envelope: dict[str, Any] | None = None
    intent_active = False
    if op == "write":
        suppress_envelope, intent_active = await _connector_write_gate_phase(state, session_factory, node_id, connector, resource, filters, data)
    if suppress_envelope is not None:
        return suppress_envelope

    ok, result = await _connector_invoke_phase(
        connector,
        op,
        resource,
        filters,
        data,
        dispatch_action=dispatch_action,
        await_completion=await_completion,
        dispatch_wait_seconds=dispatch_wait_seconds,
        session_factory=session_factory,
        state=state,
        node_id=node_id,
        intent_active=intent_active,
    )
    if not ok:
        return cast(dict[str, Any], result)

    if op == "dispatch":
        result = _stamp_dispatch_provenance(result, str(instance_id) if instance_id is not None else "")

    success_block = await _connector_success_phase(
        session_factory,
        connector,
        state,
        node_id,
        op,
        resource,
        filters,
        data,
        intent_active,
        result,
    )
    if success_block is not None:
        return success_block

    if op == "dispatch" and dispatch_action == "trigger_run":
        failed_envelope = _dispatch_trigger_failure_envelope(node_id, result)
        if failed_envelope is not None:
            return failed_envelope

    return {
        "artifacts": [{"node_id": node_id, "status": "completed", "output": result}],
        "output": result,
    }


async def _run_connector_node(
    state: dict[str, Any],
    *,
    binding: dict[str, Any],
    node_id: str,
    connector_type: str,
    allowed_connectors: list[str] | None,
    op: str,
    dispatch_action: str,
    await_completion: bool,
    dispatch_wait_seconds: float | None,
    session_factory: Callable[..., Any] | None,
    capability_scope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    instance_id = _parse_uuid_opt(binding.get("instance_id"))
    await _run_conformance_gate(
        state,
        node_id=node_id,
        connector_instance_ids=_conformance_instance_ids(instance_id),
    )

    connector, error_artifact = _connector_resolve_or_error(binding, node_id, connector_type, allowed_connectors)
    if error_artifact is not None:
        return error_artifact

    resource, filters, data = _connector_inputs(binding, state)
    try:
        async with issued_node_connector(
            connector=connector,
            node_id=node_id,
            capability_scope=capability_scope,
            operation=op,
            resources=(resource,),
            filters=filters,
            data=data,
            state=state,
            session_factory=session_factory,
        ) as active_connector:
            return await _run_connector_node_action(
                state,
                active_connector,
                instance_id=instance_id,
                node_id=node_id,
                op=op,
                dispatch_action=dispatch_action,
                await_completion=await_completion,
                dispatch_wait_seconds=dispatch_wait_seconds,
                session_factory=session_factory,
                resource=resource,
                filters=filters,
                data=data,
            )
    except NodeCredentialError as exc:
        return {
            "artifacts": [
                {
                    "node_id": node_id,
                    "status": "failed",
                    "error": str(exc),
                    "error_code": exc.code,
                    "output": None,
                },
            ],
            "connector_failure": True,
            "error_code": exc.code,
        }


def make_connector_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,
    session_factory: Callable[..., Any] | None = None,
) -> Any:
    """Return a decorated async node function that resolves a connector
    from the ConnectorHub and executes a connector action (query/write/dispatch).

    The node_def must have a 'connector_binding' dict with:
      - instance_id: uuid of the ConnectorInstance
      - type: connector type (e.g. 'shell')
      - operation: 'query', 'write' or 'dispatch' (optional; defaults to
        'query', or to 'dispatch' when node_type == 'dispatch')
      - dispatch_action: for operation 'dispatch', the CI-runner method to
        call (default 'trigger_run')
      - input: dict of input parameters (optional)

    FAR-1141: ``operation == "dispatch"`` routes to the CI-runner method named
    by ``dispatch_action`` (``trigger_run`` / ``get_run_status`` /
    ``get_run_logs`` / ``list_runs``). An unknown ``dispatch_action`` raises
    ``ValueError`` at construction — a misconfigured dispatch node never
    compiles into a query. A dispatch is NOT a write for FAR-458 idempotency
    purposes: it never enters the write gate / intent-marker / delivery-stamp
    path below (only ``op == "write"`` does).

    FAR-1141 slice 2 (wait semantics): two node-level fields are read from
    ``node_def`` — ``await_completion`` (bool, default false) and
    ``wait_timeout`` (seconds, default 300, max 3600). With
    ``await_completion`` true on a ``trigger_run`` dispatch the node fires the
    job ONCE and then polls ``get_run_status`` until the substrate reports a
    terminal status (the ADR-042 mapping table
    :data:`DISPATCH_STATUS_OUTCOME_MAP`) or the window expires — a expiry raises
    the terminal :class:`DispatchWaitTimeoutError` (``dispatch.wait_timeout``,
    never retried). Every successful dispatch output is stamped with witness
    provenance (``witnessed_via`` / ``execution_identity`` /
    ``declared_external_cost`` / ``substrate_status``) so it can never read as a
    node Modulo executed. The fields are rejected on any non-dispatch
    operation, and are validated at graph build (bool / range) so a hand-written
    graph fails loud here rather than silently no-opping at run time.

    ``session_factory`` (FAR-458) enables the connector-write UNKNOWN-recovery
    read-before-write dedupe: for a ``write`` operation the node loads the run's
    persisted idempotency key + markers and, when ``read_before_write_suppression``
    reports the write was already delivered on the SAME derived key, returns a
    skipped envelope WITHOUT re-sending the duplicate upstream write. On a
    successful write it stamps a ``delivery_done`` marker (the evidence the
    suppression consumes). Both paths are STRICTLY fail-open: a missing run id /
    session factory / persisted key, or a DB error, proceeds exactly as before
    (write sent, no suppression), so the gate can never block or change a
    connector write that has no idempotency context.

    FAR-458 refinement: the AMBIGUOUS (couldn't-confirm-delivery) decision is
    per-connector-per-write via the connector's ``on_unknown`` mode
    (``ConnectorBase.on_unknown_for`` / ``_connector_on_unknown``). The default
    ``fail_open`` keeps the gate fail-open on ambiguity (possible duplicate);
    ``fail_closed`` suppresses an ambiguous write (possible silent miss);
    ``off`` bypasses the gate entirely. The CONFIRMED-delivered suppression is
    mode-independent.

    FAR-531 intent markers: after the gate proceeds and BEFORE the upstream
    write fires, an IN-FLIGHT intent marker (same derived key, same marker
    slot) is persisted when the shared gate-eligibility policy says the gate
    could suppress (killswitch enabled, mode not ``off``). Success promotes it
    in place to ``delivery_done: True``; a reported failure (the connector's
    result shape reports failure via the ``write_reported_failure`` hook)
    resolves it to ``no_delivery_confirmed: True`` so a later attempt re-fires
    under BOTH modes. A RAISED connector error is AMBIGUOUS (QA Fix 1) — the
    intent stays in-flight: fail_closed suppresses, fail_open re-fires. A
    crash/timeout between the intent persist and the resolution leaves it
    in-flight — the ambiguous state fail_closed suppresses (the previously
    unreachable protection) and fail_open re-fires (unchanged).
    """
    node_id: str = str(node_def["id"])
    binding = node_def.get("connector_binding") or {}
    node_type: str = str(node_def.get("node_type") or "agent")
    # A write of a formal forge review decision is the "publish node" (FAR-2932):
    # it reads the upstream review verdict from state and stores the decision
    # with its inputs, so it is a dedicated node rather than a raw connector
    # write. Lazy import keeps this module free of a build-time cycle.
    from farna.core.pipeline_engine.publish_review_node import is_publish_review_binding, make_publish_review_fn
    from farna.core.pipeline_engine.triage_apply_node import is_triage_apply_binding, make_triage_apply_fn

    if is_publish_review_binding(node_def):
        return make_publish_review_fn(node_def, timeout=timeout, session_factory=session_factory)
    # FAR-2938: a triage apply node reads the upstream triage report from state
    # and performs the gated label/comment writes, so it is a dedicated node
    # rather than a raw connector write (whose data comes only from run input).
    if is_triage_apply_binding(node_def):
        return make_triage_apply_fn(node_def, timeout=timeout, session_factory=session_factory)
    # FAR-1141: the verb comes from the ONE shared resolver
    # (``graph_validator.connector_binding_operation``) — the engine's route,
    # the run's ``execution_origin`` classification and the executor's
    # non-idempotency gate all ask it the same question, so they cannot drift
    # (an explicit binding operation wins; a ``dispatch``-typed node with none
    # falls back to the dispatch verb, everything else queries).
    op: str = connector_binding_operation(node_def)
    dispatch_action: str = str(binding.get("dispatch_action") or "trigger_run")
    await_completion, dispatch_wait_seconds = _validate_connector_dispatch_config(
        node_def,
        node_id=node_id,
        op=op,
        node_type=node_type,
        dispatch_action=dispatch_action,
        timeout=timeout,
    )
    # FAR-418: node-level capability_scope. ``allowed_connectors`` narrows (never
    # widens) which connectors this node may resolve — deny-by-default within the
    # scope. Absent/empty (the UNRESTRICTED default) preserves the pre-scope
    # behaviour: the node may use anything the hub fetched.
    scope = node_def.get("capability_scope") or {}
    allowed_connectors: list[str] | None = scope.get("allowed_connectors")
    capability_scope: Mapping[str, Any] = scope if isinstance(scope, Mapping) else {}
    connector_type: str = binding.get("type", "")

    @cancellable_node(timeout=timeout)
    async def _connector_node(state: dict[str, Any]) -> dict[str, Any]:
        return await _run_connector_node(
            state,
            binding=binding,
            node_id=node_id,
            connector_type=connector_type,
            allowed_connectors=allowed_connectors,
            op=op,
            dispatch_action=dispatch_action,
            await_completion=await_completion,
            dispatch_wait_seconds=dispatch_wait_seconds,
            session_factory=session_factory,
            capability_scope=capability_scope,
        )

    _connector_node.__name__ = f"connector_{node_id}"
    return _connector_node


# FAR-2082: the cancellation-retention marker gets its OWN attempt-key identity.
#
# A node-deadline kill writes the FAR-704 triage marker from inside the
# CancelledError handler. Storing it under the node's NORMAL attempt key
# (``run:<run>:node:<node>:<claim_count>``) made "this attempt wrote a marker
# row" and "this attempt produced something" the same observation: a kill that
# produced nothing was indistinguishable from work by row existence, and the
# triage write also merged into (and so overwrote) the attempt's real marker.
#
# The key is DELIBERATELY UNPARSEABLE by the ``run:<uuid>:node:<id>:<suffix>``
# grammar, exactly like the run-level ``terminal-triage:`` / ``redispatch-triage:``
# keys in ``cron_helpers``. That is load-bearing, not cosmetic:
#   * it derives the ``__unknown__`` sentinel node id (an ALLOWED ``__``
#     bookkeeping row — FAR-188 preserves the full key as evidence), so every
#     existing reader that already excludes the reserved
#     ``SENTINEL_NODE_ID_PREFIX`` namespace treats the row as bookkeeping rather
#     than node progress, with NO new exclusion rule anywhere;
#   * a PARSEABLE key deriving a new ``__cancel_triage__`` node id would be
#     REJECTED by ``run_node_outputs._validate_sentinel_keys`` (qa M19b:
#     sentinel squatting via the grammar), so the unparseable shape is also the
#     only sentinel-namespace attribution the write path permits.
#
# The NODE ID and the attempt's own suffix both ride in the key, so it stays
# unique per (node, attempt): two nodes in one run cancelled on the same claim
# count must not collide (``write_run_markers`` keys the merged dict by this
# string, so a collision would silently drop one node's evidence). The marker
# PAYLOAD keeps the REAL ``node_id`` / ``attempt_key`` fields — the evidence
# attribution every content-driven reader uses (``_marker_delivery_done_for_node``
# matches ``:node:<node_id>:`` in ``marker["attempt_key"]``; the FAR-704 triage
# projection and the log-correlation reader both read ``marker["node_id"]``),
# so moving the ROW's identity does not move the delivery/triage attribution.
# Used when the caller had no attempt key (the same ``fallback`` suffix
# ``_write_raw_output_marker`` falls back to).
