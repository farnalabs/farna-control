"""The publish node: post a formal forge review decision and store the record.

A connector node authored with ``operation: write`` and a review-decision
resource (``pr_review`` for GitHub, ``mr_review`` for GitLab) whose
``connector_binding.data`` carries a ``review`` block is a *publish node*. It:

* takes the decision inputs from the upstream review node's output
  (``state["output"]``: findings / summary / veto reason / proposed verdict)
  overlaid on the static ``review`` config (question-set version, model, tier),
  so the decision is recorded with the inputs it was derived from;
* respects the pipeline autonomy switch - under ``manual_approval`` (the safe
  default) it refuses to post unless a human approval is recorded in state, so
  the SAME node serves the human-gated default and the automatic (fully
  autonomous) mode;
* posts the formal decision through the forge connector and stores the
  :class:`~farna.core.review_publish.PublishDecisionRecord` with its inputs in
  the node output;
* turns every refusal into a FAILED node artifact carrying the reason - a
  refusal to post is a run failure, never a silent skip.
"""

from __future__ import annotations

import logging
from typing import Any

from farna.connectors.base import connector_binding_operation
from farna.core.pipeline_engine.decorator import cancellable_node
from farna.core.review_publish import (
    PublishRefusedError,
    ReviewPublishInput,
    parse_review_input,
    publish_review_decision,
)
from farna.core.run_context.autonomy import AutonomyLevel, resolve_autonomy

_log = logging.getLogger(__name__)

__all__ = [
    "is_publish_review_binding",
    "make_publish_review_fn",
]

#: The forge write resources that carry a formal review decision.
_PUBLISH_REVIEW_RESOURCES: frozenset[str] = frozenset({"pr_review", "mr_review"})

#: Upstream review-output keys the publish node consumes when present.
_DECISION_INPUT_KEYS: tuple[str, ...] = ("decision", "findings", "summary", "veto_reason")


def is_publish_review_binding(node_def: dict[str, Any]) -> bool:
    """Whether *node_def* is a publish node (a write of a formal review decision).

    Requires all three: a ``write`` connector binding, a review-decision
    resource, and a ``review`` config block in the binding data. The ``review``
    marker keeps a raw ``pr_review`` write node (one that supplies its own
    ``event``/``body``) on the ordinary connector-write path.
    """
    if not isinstance(node_def, dict):
        return False
    binding = node_def.get("connector_binding")
    if not isinstance(binding, dict) or not binding:
        return False
    if connector_binding_operation(node_def) != "write":
        return False
    if str(binding.get("resource") or "") not in _PUBLISH_REVIEW_RESOURCES:
        return False
    data = binding.get("data")
    return isinstance(data, dict) and isinstance(data.get("review"), dict)


def _failed(node_id: str, reason: str) -> dict[str, Any]:
    return {"artifacts": [{"node_id": node_id, "status": "failed", "error": reason}]}


def _human_gate_refusal(state: dict[str, Any]) -> str | None:
    """Reason the decision may not be posted yet, or ``None`` when it may.

    Under ``manual_approval`` the decision is human-gated: it must not post
    unless a human approval is recorded in state (the HITL gate upstream stamps
    ``_hitl_decision`` with ``action == "approved"``). Under the automatic levels
    (``notify_on_complete`` / ``fully_autonomous``) the node posts directly.
    """
    run_context = state.get("run_context") or {}
    pipeline_default = run_context.get("_pipeline_default_autonomy")
    effective = resolve_autonomy(pipeline_default, run_context).effective
    if effective is not AutonomyLevel.MANUAL_APPROVAL:
        return None
    decision = state.get("_hitl_decision")
    if isinstance(decision, dict) and decision.get("action") == "approved":
        return None
    return "review decision is human-gated (manual_approval) but no human approval is recorded"


def _resolve_inputs(binding: dict[str, Any], state: dict[str, Any]) -> ReviewPublishInput:
    """Build the decision inputs from static review config overlaid with upstream output."""
    data = binding.get("data") or {}
    review_config = data.get("review")
    if not isinstance(review_config, dict):
        raise PublishRefusedError("publish node is missing its 'review' config block")
    merged: dict[str, Any] = dict(review_config)
    for source in (state.get("output"), state.get("manual_output")):
        if isinstance(source, dict):
            for key in _DECISION_INPUT_KEYS:
                if source.get(key) is not None:
                    merged[key] = source[key]
    return parse_review_input(merged)


def _resolve_pr_ref(binding: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Resolve the PR/MR reference from the binding target, else the run input."""
    data = binding.get("data") or {}
    target = data.get("target")
    if isinstance(target, dict) and target:
        return dict(target)
    run_context = state.get("run_context") or {}
    run_input = run_context.get("input")
    if isinstance(run_input, dict):
        ref = {key: run_input[key] for key in ("repo", "pull_number", "project", "iid") if key in run_input}
        if ref:
            return ref
    raise PublishRefusedError("publish node has no target PR/MR reference ('target' config or run input)")


async def _run_publish_review_node(
    state: dict[str, Any],
    *,
    node_id: str,
    binding: dict[str, Any],
    connector_type: str,
    allowed_connectors: list[str] | None,
) -> dict[str, Any]:
    # Import lazily: node_runner imports this module, so a top-level import would cycle.
    from farna.core.pipeline_engine.node_runner import _connector_resolve_or_error

    refusal = _human_gate_refusal(state)
    if refusal is not None:
        return _failed(node_id, refusal)

    connector, error_artifact = _connector_resolve_or_error(
        binding,
        node_id,
        connector_type,
        allowed_connectors,
    )
    if error_artifact is not None:
        return error_artifact

    try:
        inputs = _resolve_inputs(binding, state)
        pr_ref = _resolve_pr_ref(binding, state)
    except PublishRefusedError as exc:
        _log.info("publish_review.inputs_refused", extra={"node_id": node_id, "reason": exc.reason})
        return _failed(node_id, exc.reason)

    try:
        record = await publish_review_decision(
            connector,
            connector_type=connector_type,
            pr_ref=pr_ref,
            inputs=inputs,
        )
    except PublishRefusedError as exc:
        _log.info("publish_review.refused", extra={"node_id": node_id, "reason": exc.reason})
        return _failed(node_id, exc.reason)

    record_dict = record.model_dump(mode="json")
    return {
        "artifacts": [{"node_id": node_id, "status": "completed", "output": record_dict}],
        "output": record_dict,
        "publish_decision": record_dict,
    }


def make_publish_review_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,
    session_factory: Any | None = None,  # NOSONAR S1172 - parity with the connector factory; unused
) -> Any:
    """Return the node function that posts a formal forge review decision."""
    node_id: str = str(node_def["id"])
    binding = node_def.get("connector_binding") or {}
    connector_type: str = str(binding.get("type", ""))
    scope = node_def.get("capability_scope") or {}
    allowed_connectors: list[str] | None = scope.get("allowed_connectors")

    @cancellable_node(timeout=timeout)
    async def _publish_node(state: dict[str, Any]) -> dict[str, Any]:
        return await _run_publish_review_node(
            state,
            node_id=node_id,
            binding=binding,
            connector_type=connector_type,
            allowed_connectors=allowed_connectors,
        )

    _publish_node.__name__ = f"publish_review_{node_id}"
    return _publish_node
