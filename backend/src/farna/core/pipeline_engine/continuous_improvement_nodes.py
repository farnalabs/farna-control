"""Engine wrappers for the continuous-improvement entries (FAR-2939).

An agent node in one of the two catalogue pipelines declares a role:

* ``improve_codebase_output`` / ``bug_hunter_output`` — the node's model output
  is the entry's artefact. The wrapper fingerprints its findings, suppresses
  duplicates against the store, records the unique ones, and merges the
  deterministic envelope (``output_kind``, counts, dedupe decisions) into the
  node output. The artefact kind comes from the ENTRY, never the model, so the
  bug hunter can never become a pull request.
* ``continuous_improvement_coverage`` — the wrapper always writes a coverage
  row, even when the upstream run found nothing.

The wrapper is **failure-isolated**: the model work already succeeded, so a
persistence failure logs and never fails the node or forces a retry. Cancellation
alone propagates. It uses the run's own session factory and organisation context
(``node_runner.get_conformance_ctx``); a unit graph built without a run context
skips persistence with a warning rather than fabricating scope.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from farna.core.continuous_improvement import runtime
from farna.core.continuous_improvement.runtime import (
    CONTINUOUS_IMPROVEMENT_ROLES,
    OUTPUT_ROLES,
    ROLE_COVERAGE,
)

_log = logging.getLogger(__name__)

NodeFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _parse_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        return None


def is_continuous_improvement_role(role: str | None) -> bool:
    """Whether *role* is one the engine wraps."""
    return role in CONTINUOUS_IMPROVEMENT_ROLES


def _merge_output(result: dict[str, Any], extra: dict[str, Any]) -> None:
    """Merge *extra* into the node's output and every dict artifact output."""
    output = result.get("output")
    if not isinstance(output, dict):
        output = {}
        result["output"] = output
    output.update(extra)
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if isinstance(artifact, dict) and isinstance(artifact.get("output"), dict):
                artifact["output"].update(extra)


async def _persist(role: str, state: dict[str, Any], result: dict[str, Any], session_factory: Any) -> None:
    from farna.core.pipeline_engine.node_runner import get_conformance_ctx, get_run_id_from_conformance_ctx
    from farna.db.rls import set_rls_org

    ctx = get_conformance_ctx()
    if session_factory is None or ctx is None:
        _log.warning("pipeline.continuous_improvement_no_session", extra={"role": role})
        return
    if len(ctx) < 4:
        _log.warning("pipeline.continuous_improvement_malformed_context", extra={"role": role})
        return
    org_id = _parse_uuid(ctx[1])
    pipeline_id = _parse_uuid(ctx[3])
    run_id = _parse_uuid(get_run_id_from_conformance_ctx())
    if org_id is None or pipeline_id is None:
        _log.warning("pipeline.continuous_improvement_malformed_context", extra={"role": role})
        return
    if run_id is None:
        # An older six-element context has no run id. The record would be
        # unattributable, so skip rather than fabricate one.
        _log.warning("pipeline.continuous_improvement_no_run_id", extra={"role": role, "pipeline_id": str(pipeline_id)})
        return

    output = result.get("output")
    output_dict = output if isinstance(output, dict) else {}

    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        if role in OUTPUT_ROLES:
            record = await runtime.record_output(
                session,
                pipeline_id=pipeline_id,
                run_id=run_id,
                role=role,
                output=output_dict,
            )
            _merge_output(result, record.to_output())
        elif role == ROLE_COVERAGE:
            upstream = state.get("output")
            upstream_dict = upstream if isinstance(upstream, dict) else {}
            report = await runtime.record_coverage(
                session,
                pipeline_id=pipeline_id,
                run_id=run_id,
                upstream_output=upstream_dict,
                own_output=output_dict,
            )
            _merge_output(result, {"coverage": report.to_dict()})


def wrap_continuous_improvement_node(
    base_fn: NodeFn,
    node_def: dict[str, Any],
    *,
    role: str,
    session_factory: Any,
) -> NodeFn:
    """Wrap an agent node function with the continuous-improvement record step."""
    node_id = str(node_def.get("id") or "?")

    async def _wrapped(state: dict[str, Any]) -> dict[str, Any]:
        result = await base_fn(state)
        try:
            await _persist(role, state, result, session_factory)
        except Exception:
            _log.exception(
                "pipeline.continuous_improvement_record_failed",
                extra={"node_id": node_id, "role": role},
            )
        return result

    _wrapped.__name__ = getattr(base_fn, "__name__", f"continuous_improvement_{node_id}")
    _wrapped.__doc__ = getattr(base_fn, "__doc__", None)
    return _wrapped
