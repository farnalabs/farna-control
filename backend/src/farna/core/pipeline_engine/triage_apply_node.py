"""The triage apply node: apply labels + a comment above the confidence threshold.

A connector node authored with ``operation: write`` and a ``triage`` block in
its ``connector_binding.data`` is a *triage apply* node. It is the deterministic
half of the shipped issue-triage entry (FAR-2938): it reads the upstream triage
report from ``state["output"]``, evaluates it against the configured confidence
threshold (``farna.core.triage.evaluate_triage``) and:

* **at or above the threshold** posts the suggested labels and a triage comment
  through the GitHub connector (``issue_label`` + ``issue_comment``);
* **below the threshold** (or with no usable confidence) applies NOTHING and
  leaves the whole classification to the human gate that follows it.

Assignment and priority are never written here: they are human-owned at every
confidence and the downstream HITL gate is what records them.

The node records the decision (confidence, threshold, threshold source,
``auto_applied``, ``requires_human``) on its output as a ``triage`` record, so
the run's terminal classification carries the same evidence the apply node
acted on. It is modelled on :mod:`farna.core.pipeline_engine.publish_review_node`
(a connector write that reads its inputs from upstream state) rather than
re-inventing a parallel executor.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from farna.connectors.base import ConnectorPayload, connector_binding_operation
from farna.core.pipeline_engine.connector_write_factory import make_connector_write_node_fn
from farna.core.pipeline_engine.node_credential_lifecycle import (
    NodeCredentialError,
    issued_node_connector,
    node_capability_scope,
)
from farna.core.pipeline_engine.node_credential_lifecycle import failed_node_envelope as _failed
from farna.core.triage import (
    DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD,
    TRIAGE_RECORD_KEY,
    TriageDecision,
    evaluate_triage,
    resolve_confidence_threshold,
)

_log = logging.getLogger(__name__)

__all__ = [
    "is_triage_apply_binding",
    "make_triage_apply_fn",
]

#: The connector type the apply node's writes target. The resources below are
#: GitHub issue operations, so the node is GitHub-only: a non-GitHub binding
#: carrying a ``triage`` marker must not be routed here (it would call
#: ``issue_label`` / ``issue_comment`` against a connector that has no such
#: resources and fail at run time). The save-time model rejects that shape too.
_TRIAGE_CONNECTOR_TYPE = "github"

#: The write resources the apply node performs, in order. Labels first so a
#: comment's reference to the applied labels is accurate.
_LABEL_RESOURCE = "issue_label"
_COMMENT_RESOURCE = "issue_comment"


def is_triage_apply_binding(node_def: dict[str, Any]) -> bool:
    """Whether *node_def* is a triage apply node.

    Requires a ``github`` ``write`` connector binding plus a ``triage`` dict in
    the binding data — the explicit marker that keeps an ordinary ``issue_label``
    write node (one supplying its own labels) on the generic connector path, and
    the connector-type check that keeps a non-GitHub binding off this
    GitHub-resource node.
    """
    if not isinstance(node_def, dict):
        return False
    binding = node_def.get("connector_binding")
    if not isinstance(binding, dict) or not binding:
        return False
    if binding.get("type") != _TRIAGE_CONNECTOR_TYPE:
        return False
    if connector_binding_operation(node_def) != "write":
        return False
    data = binding.get("data")
    return isinstance(data, dict) and isinstance(data.get("triage"), dict)


def _triage_config(binding: dict[str, Any]) -> dict[str, Any]:
    data = binding.get("data") or {}
    triage = data.get("triage")
    return triage if isinstance(triage, dict) else {}


def _upstream_report(state: dict[str, Any]) -> dict[str, Any] | None:
    """The upstream triage report, unwrapping a nested ``output`` envelope once."""
    for source in (state.get("output"), state.get("manual_output")):
        if isinstance(source, Mapping):
            nested = source.get("output")
            if isinstance(nested, Mapping):
                return dict(nested)
            return dict(source)
    return None


def _resolve_target(binding: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``repo`` + ``issue_number`` from the binding target, else run input."""
    target = _triage_config(binding).get("target")
    if isinstance(target, Mapping) and target:
        resolved = dict(target)
    else:
        run_context = state.get("run_context") or {}
        run_input = run_context.get("input")
        resolved = {}
        if isinstance(run_input, Mapping):
            resolved = {key: run_input[key] for key in ("repo", "issue_number") if key in run_input}
    missing = [key for key in ("repo", "issue_number") if key not in resolved]
    if missing:
        raise ValueError(f"triage apply node has no issue target (missing {', '.join(missing)} in the binding target or run input)")
    return resolved


def _resolve_threshold(binding: dict[str, Any], state: dict[str, Any]) -> tuple[float, str]:
    """The threshold in force and its source (run input > node config > default)."""
    run_context = state.get("run_context") or {}
    run_input = run_context.get("input")
    if isinstance(run_input, Mapping) and run_input.get("confidence_threshold") is not None:
        return resolve_confidence_threshold(run_input), "run_input"
    triage_config = _triage_config(binding)
    if triage_config.get("confidence_threshold") is not None:
        return resolve_confidence_threshold(triage_config), "node_config"
    return DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD, "default"


def _record_payload(decision: TriageDecision, source: str) -> dict[str, Any]:
    record = replace(decision.to_record(), threshold_source=source)
    return record.to_dict()


def _write_payloads(
    decision: TriageDecision,
    target: Mapping[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """The connector writes to perform, in order, for an auto-apply decision."""
    if not decision.auto_apply:
        return []
    payloads: list[tuple[str, dict[str, Any]]] = []
    if decision.labels:
        payloads.append((_LABEL_RESOURCE, {**target, "labels": list(decision.labels)}))
    if decision.comment:
        payloads.append((_COMMENT_RESOURCE, {**target, "body": decision.comment}))
    return payloads


async def _apply_one(
    node_runner: Any,
    connector: Any,
    state: dict[str, Any],
    *,
    node_id: str,
    resource: str,
    data: dict[str, Any],
    session_factory: Any | None,
) -> dict[str, Any] | None:
    """Perform one gated connector write; return a failure envelope or ``None``."""
    suppress_envelope, intent_active = await node_runner._connector_write_gate_phase(
        state,
        session_factory,
        node_id,
        connector,
        resource,
        {},
        data,
    )
    if suppress_envelope is not None:
        return cast("dict[str, Any]", suppress_envelope)
    try:
        result = await connector.write(ConnectorPayload(resource=resource, data=data))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # a failed apply is a run failure, never a silent skip
        await node_runner._connector_write_outcome_for_state(
            session_factory,
            connector,
            state,
            node_id,
            resource,
            {},
            data,
            result=None,
            intent_active=intent_active,
            exception=exc,
        )
        _log.info("triage_apply.write_refused", extra={"node_id": node_id, "resource": resource, "reason": str(exc)})
        return _failed(node_id, f"triage apply could not write {resource}: {exc}")
    return cast(
        "dict[str, Any] | None",
        await node_runner._connector_success_phase(
            session_factory,
            connector,
            state,
            node_id,
            "write",
            resource,
            {},
            data,
            intent_active,
            result,
        ),
    )


async def _resolve_connector_for_apply(
    node_runner: Any,
    state: dict[str, Any],
    *,
    node_id: str,
    binding: dict[str, Any],
    connector_type: str,
    allowed_connectors: list[str] | None,
    node_def: dict[str, Any] | None,
) -> tuple[Any, dict[str, Any] | None]:
    """Run the conformance gate, then resolve the connector for the writes."""
    instance_id = node_runner._parse_uuid_opt(binding.get("instance_id"))
    await node_runner._run_conformance_gate(
        state,
        node_id=node_id,
        connector_instance_ids=node_runner._conformance_instance_ids(instance_id),
        node_def=node_def,
    )
    return cast(
        "tuple[Any, dict[str, Any] | None]",
        node_runner._connector_resolve_or_error(
            binding,
            node_id,
            connector_type,
            allowed_connectors,
        ),
    )


async def _perform_writes(
    node_runner: Any,
    connector: Any,
    state: dict[str, Any],
    *,
    node_id: str,
    payloads: list[tuple[str, dict[str, Any]]],
    session_factory: Any | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Apply the writes in order; return (failure block, applied resources)."""
    applied: list[str] = []
    for resource, data in payloads:
        block = await _apply_one(
            node_runner,
            connector,
            state,
            node_id=node_id,
            resource=resource,
            data=data,
            session_factory=session_factory,
        )
        if block is not None:
            return block, applied
        applied.append(resource)
    return None, applied


async def _apply_above_threshold(
    node_runner: Any,
    state: dict[str, Any],
    *,
    node_id: str,
    binding: dict[str, Any],
    connector_type: str,
    allowed_connectors: list[str] | None,
    session_factory: Any | None,
    node_def: dict[str, Any] | None,
    decision: TriageDecision,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Resolve the target/connector and apply an above-threshold decision."""
    try:
        target = _resolve_target(binding, state)
    except ValueError as exc:
        return _failed(node_id, str(exc), error_code=getattr(exc, "code", None)), []
    payloads = _write_payloads(decision, target)
    connector, error_artifact = await _resolve_connector_for_apply(
        node_runner,
        state,
        node_id=node_id,
        binding=binding,
        connector_type=connector_type,
        allowed_connectors=allowed_connectors,
        node_def=node_def,
    )
    if error_artifact is not None:
        return error_artifact, []
    try:
        async with issued_node_connector(
            connector=connector,
            node_id=node_id,
            capability_scope=node_capability_scope(node_def),
            operation="write",
            resources=tuple(resource for resource, _data in payloads),
            filters={},
            data=payloads[0][1] if payloads else {},
            state=state,
            session_factory=session_factory,
        ) as active_connector:
            return await _perform_writes(
                node_runner,
                active_connector,
                state,
                node_id=node_id,
                payloads=payloads,
                session_factory=session_factory,
            )
    except NodeCredentialError as exc:
        return _failed(node_id, str(exc), error_code=getattr(exc, "code", None), connector_failure=True), []


async def _run_triage_apply_node(
    state: dict[str, Any],
    *,
    node_id: str,
    binding: dict[str, Any],
    connector_type: str,
    allowed_connectors: list[str] | None,
    session_factory: Any | None = None,
    node_def: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Import lazily: node_runner imports this module, so a top-level import cycles.
    from farna.core.pipeline_engine import node_runner

    report = _upstream_report(state)
    if report is None:
        return _failed(node_id, "triage apply node has no upstream triage report in state['output']")

    try:
        threshold, source = _resolve_threshold(binding, state)
        decision = evaluate_triage(report, threshold=threshold)
    except ValueError as exc:
        return _failed(node_id, str(exc), error_code=getattr(exc, "code", None))

    applied: list[str] = []
    # Resolve the connector and target ONLY when there is something to apply:
    # a below-threshold classification must reach the human gate even if the
    # connector is unavailable, because it writes nothing.
    if decision.auto_apply:
        block, applied = await _apply_above_threshold(
            node_runner,
            state,
            node_id=node_id,
            binding=binding,
            connector_type=connector_type,
            allowed_connectors=allowed_connectors,
            session_factory=session_factory,
            node_def=node_def,
            decision=decision,
        )
        if block is not None:
            return block

    record = _record_payload(decision, source)
    merged = dict(report)
    merged[TRIAGE_RECORD_KEY] = record
    return {
        "artifacts": [{"node_id": node_id, "status": "completed", "output": merged}],
        "output": merged,
        "triage_record": record,
        # Deterministic signal (used by the graph's downstream routing and by
        # operators reading state): the resources actually written this run.
        "triage_applied": applied,
    }


def make_triage_apply_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,
    session_factory: Any | None = None,
) -> Any:
    """Return the node function that applies a triage classification."""
    return make_connector_write_node_fn(
        node_def,
        runner=_run_triage_apply_node,
        name_prefix="triage_apply",
        timeout=timeout,
        session_factory=session_factory,
    )
