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
  autonomous) mode. The effective level is resolved with the SAME inputs a HITL
  gate uses: the run's ceiling, the context-setter recommendation, and (behind
  the default-OFF ``autonomy_gating`` flag) the pipeline's earned level combined
  with the run's pinned-at-start value (ADR 062). A formal review
  decision is the most consequential write in a review pipeline, so an earned
  DEMOTION must bite here too: a demoted publish step refuses to post
  (fail-closed) rather than auto-posting a decision the evidence no longer
  supports. A promotion never loosens an in-flight run because resolution takes
  ``min(pinned-at-start, live earned)``;
* posts the formal decision through the forge connector and stores the
  :class:`~farna.core.review_publish.PublishDecisionRecord` with its inputs in
  the node output;
* turns every refusal into a FAILED node artifact carrying the reason - a
  refusal to post is a run failure, never a silent skip.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

from farna.connectors.base import ConnectorPayload, connector_binding_operation
from farna.core.pipeline_engine.connector_write_factory import make_connector_write_node_fn
from farna.core.pipeline_engine.node_credential_lifecycle import (
    NodeCredentialError,
    issued_node_connector,
    node_capability_scope,
)
from farna.core.pipeline_engine.node_credential_lifecycle import failed_node_envelope as _failed
from farna.core.review_publish import (
    PublishRefusedError,
    ReviewPublishInput,
    parse_review_input,
    plan_review_write,
    record_from_result,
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


def _configured_gate_ids(binding: dict[str, Any]) -> set[str]:
    """Gate ids this publish node accepts a human approval stamp for (config-declared).

    A pipeline that human-gates the publish step records the decision against the
    upstream HITL gate's ``review_id``; that id is declared on the binding's
    ``review`` block (or the binding data) as ``gate_id`` / ``gate_ids``. The
    node's own id is always accepted (a HITL gate placed ON the publish node).
    """
    data: dict[str, Any] = binding.get("data") or {}
    review_raw = data.get("review")
    review_config: dict[str, Any] = review_raw if isinstance(review_raw, dict) else {}
    gate_ids: set[str] = set()
    for source in (data, review_config):
        raw = source.get("gate_id")
        if isinstance(raw, str) and raw.strip():
            gate_ids.add(raw.strip())
        raw_list = source.get("gate_ids")
        if isinstance(raw_list, (list, tuple)):
            gate_ids.update(str(item).strip() for item in raw_list if str(item).strip())
    return gate_ids


def _human_gate_refusal(
    state: dict[str, Any],
    *,
    node_id: str,
    binding: dict[str, Any] | None = None,
    earned_live: str | None = None,
    gating_enabled: bool = False,
    unavailable_reason: str | None = None,
) -> str | None:
    """Reason the decision may not be posted yet, or ``None`` when it may.

    Under ``manual_approval`` the decision is human-gated: it must not post
    unless a human approval is recorded in state AND that approval is stamped
    for THIS node (its ``review_id`` equals the publish node id or a configured
    upstream gate id). ``_hitl_decision`` persists for the whole run after ANY
    HITL resume (FAR-541), so an approval given at an earlier unrelated gate
    must never authorise posting a formal review. Under the automatic levels
    (``notify_on_complete`` / ``fully_autonomous``) the node posts directly.

    ``earned_live`` / ``gating_enabled`` are the SAME live-earned and
    flag inputs the HITL gate path forwards to :func:`resolve_autonomy`. Passing
    them makes a publish decision resolve autonomy exactly as a gate does, so an
    earned demotion (behind ``autonomy_gating``) refuses to post while a
    promotion cannot loosen an in-flight run. The defaults reproduce base
    resolution, so a caller that omits them (and the flag-OFF default) is
    byte-identical to the pre-FAR-3208 behaviour.
    """
    run_context = state.get("run_context") or {}
    pipeline_default = run_context.get("_pipeline_default_autonomy")
    effective = resolve_autonomy(
        pipeline_default,
        run_context,
        earned_live=earned_live,
        gating_enabled=gating_enabled,
        state_unavailable=unavailable_reason is not None,
    ).effective
    if effective is not AutonomyLevel.MANUAL_APPROVAL:
        return None
    decision = state.get("_hitl_decision")
    if not (isinstance(decision, dict) and decision.get("action") in {"approved", "deliver_manual"}):
        refusal = "review decision is human-gated (manual_approval) but no human approval is recorded"
        return refusal if unavailable_reason is None else f"{refusal}: {unavailable_reason}"
    stamped_gate = decision.get("review_id")
    accepted_stamps = {node_id} | _configured_gate_ids(binding or {})
    if stamped_gate is not None and str(stamped_gate) in accepted_stamps:
        return None
    _log.warning(
        "publish_review.foreign_gate_approval_ignored",
        extra={"node_id": node_id, "decision_review_id": stamped_gate},
    )
    refusal = "review decision is human-gated (manual_approval) but the approval is stamped for a different gate"
    return refusal if unavailable_reason is None else f"{refusal}: {unavailable_reason}"


def _resolve_inputs(binding: dict[str, Any], state: dict[str, Any]) -> ReviewPublishInput:
    """Build the decision inputs from static review config overlaid with upstream output.

    A publish node MUST carry a real verdict: an upstream decision/summary or an
    explicit static ``decision``. Without one the node is misrouted or
    unconnected, and defaulting to ``approve`` would post a formal approval for
    an unreviewed PR - so a missing verdict is refused, never approved.
    """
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
    inputs = parse_review_input(merged)
    if inputs.decision is None and not inputs.summary.strip():
        raise PublishRefusedError(
            "publish node has no review verdict to publish: the upstream review produced no decision or summary (refusing to default to approve)",
        )
    return inputs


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
    session_factory: Any | None = None,
    node_def: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Import lazily: node_runner imports this module, so a top-level import would cycle.
    from farna.core.pipeline_engine import node_runner

    instance_id = node_runner._parse_uuid_opt(binding.get("instance_id"))
    await node_runner._run_conformance_gate(
        state,
        node_id=node_id,
        connector_instance_ids=node_runner._conformance_instance_ids(instance_id),
        node_def=node_def,
    )

    gating_enabled, earned_live, unavailable_reason = await node_runner._resolve_live_autonomy(
        org_id=state.get("_org_id"),
        session_factory=session_factory,
        pipeline_id=state.get("_pipeline_id"),
        run_id=state.get("_run_id"),
        decision_point=node_id,
    )
    refusal = _human_gate_refusal(
        state,
        node_id=node_id,
        binding=binding,
        earned_live=earned_live,
        gating_enabled=gating_enabled,
        unavailable_reason=unavailable_reason,
    )
    if refusal is not None:
        return _failed(node_id, refusal)

    connector, error_artifact = node_runner._connector_resolve_or_error(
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
        plan = plan_review_write(connector_type, pr_ref, inputs)
    except PublishRefusedError as exc:
        _log.info("publish_review.inputs_refused", extra={"node_id": node_id, "reason": exc.reason})
        return _failed(node_id, exc.reason)

    try:
        async with issued_node_connector(
            connector=connector,
            node_id=node_id,
            capability_scope=node_capability_scope(node_def),
            operation="write",
            resources=(plan.resource,),
            filters={},
            data=plan.data,
            state=state,
            session_factory=session_factory,
        ) as active_connector:
            return await _perform_publish(
                node_runner,
                active_connector,
                plan,
                state=state,
                node_id=node_id,
                session_factory=session_factory,
            )
    except NodeCredentialError as exc:
        return _failed(node_id, str(exc), error_code=getattr(exc, "code", None), connector_failure=True)


async def _perform_publish(
    node_runner: Any,
    connector: Any,
    plan: Any,
    *,
    state: dict[str, Any],
    node_id: str,
    session_factory: Any | None,
) -> dict[str, Any]:
    suppress_envelope, intent_active = await node_runner._connector_write_gate_phase(
        state,
        session_factory,
        node_id,
        connector,
        plan.resource,
        {},
        plan.data,
    )
    if suppress_envelope is not None:
        return cast("dict[str, Any]", suppress_envelope)

    try:
        result = await connector.write(ConnectorPayload(resource=plan.resource, data=plan.data))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await node_runner._connector_write_outcome_for_state(
            session_factory,
            connector,
            state,
            node_id,
            plan.resource,
            {},
            plan.data,
            result=None,
            intent_active=intent_active,
            exception=exc,
        )
        _log.info("publish_review.refused", extra={"node_id": node_id, "reason": str(exc)})
        return _failed(node_id, f"{plan.forge} refused the review decision: {exc}")

    success_block = await node_runner._connector_success_phase(
        session_factory,
        connector,
        state,
        node_id,
        "write",
        plan.resource,
        {},
        plan.data,
        intent_active,
        result,
    )
    if success_block is not None:
        return cast("dict[str, Any]", success_block)

    try:
        record = record_from_result(plan, result)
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
    session_factory: Any | None = None,
) -> Any:
    """Return the node function that posts a formal forge review decision."""
    return make_connector_write_node_fn(
        node_def,
        runner=_run_publish_review_node,
        name_prefix="publish_review",
        timeout=timeout,
        session_factory=session_factory,
    )
