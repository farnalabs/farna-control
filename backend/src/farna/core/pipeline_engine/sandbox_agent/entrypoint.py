"""Sandbox agent entrypoint/orchestration cluster moved from ``node_runner``.

This module holds the sandbox agent entrypoint and orchestration helpers moved
from :mod:`farna.core.pipeline_engine.node_runner` (the sandbox-agent entrypoint
extraction). The move is behaviour-preserving; ``node_runner`` re-exports the
moved names for backward compatibility.

Dependency direction is intentionally one-way: this module imports only core
boundaries and sibling pipeline-engine modules, never ``node_runner``.
"""

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace as _dc_replace
from typing import TYPE_CHECKING, Any, cast

from langgraph.types import interrupt

if TYPE_CHECKING:
    from farna.core.artifacts.streaming import StreamingArtifactWriter
    from farna.core.artifacts.writer import ArtifactWriter
    from farna.core.runtime_provider import (
        RuntimeProvider,
    )

from farna.core.agent_bundle_grants import AgentBundleGrantError
from farna.core.capability_scope import filter_run_context_scope
from farna.core.egress_broker import EgressTokenMintDeniedError
from farna.core.guardrails import GuardrailBlockedError
from farna.core.guardrails.loop_intercept import (
    GUARDRAIL_ESCALATION_CONFIG_KEY,
    GUARDRAIL_ESCALATION_KIND,
    EscalationExemption,
    HostEscalation,
    LoopEscalationRequiredError,
    LoopInterceptConfig,
    escalation_review_description,
    escalation_summary,
    is_guardrail_escalation_review_id,
    make_escalation_review_id,
)
from farna.core.parameter_validation import guard_resolved_parameters
from farna.core.pipeline_engine import escalation_claims
from farna.core.pipeline_engine import node_provider_seams as _provider_seams
from farna.core.pipeline_engine.decorator import cancellable_node
from farna.core.pipeline_engine.error_codes import (
    sanitize_error_text,
)
from farna.core.pipeline_engine.errors import NodeMissingModelBackendError
from farna.core.pipeline_engine.input_truncation import truncate_input
from farna.core.pipeline_engine.node_cost import _compute_sandbox_cost
from farna.core.pipeline_engine.node_inflight import SupersededNodeError
from farna.core.pipeline_engine.node_markers import (
    _extract_pr_url as _extract_pr_url,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _idempotency_gate_skipped_envelope as _idempotency_gate_skipped_envelope,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _marker_delivery_done_for_node as _marker_delivery_done_for_node,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _persist_raw_output_marker as _persist_raw_output_marker,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _read_run_raw_output_markers_for_gate as _read_run_raw_output_markers_for_gate,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_markers import (
    _source_contains_delivery_sentinel as _source_contains_delivery_sentinel,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_provider_seams import (
    _ProviderMediatedHandle as _ProviderMediatedHandle,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _MAX_ARTIFACT_LOG as _MAX_ARTIFACT_LOG,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT as _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _log as _log,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _parse_uuid_opt as _parse_uuid_opt,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    _redact_raw_output as _redact_raw_output,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_runner_common import (
    get_conformance_ctx as get_conformance_ctx,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.node_sandbox_commands import _MAX_ERROR_MSG, _MAX_OTEL_LOG_ATTR, _UNSET, _build_sandbox_node_envelope, _exec_clear_dispatch_marker, _format_sandbox_provider_error, _render_sandbox_prompt_and_command, _SandboxExecContext, _SandboxNodeOutput
from farna.core.pipeline_engine.sandbox_agent.dispatch import _resolve_sandbox_dispatch_route_for_run, _sandbox_prepare_dispatch
from farna.core.pipeline_engine.sandbox_agent.execution import _OUTPUT_READ_TIMEOUT, ScriptModeError, _persist_full_stderr_artifact, _persist_full_stdout_artifact, _sandbox_apply_policy_and_exec, _SandboxApplyPolicyExecRequest, _SandboxDispatchState
from farna.core.pipeline_engine.sandbox_agent.interpretation import _finalize_artifact_writer, _sandbox_finalise_envelope, _sandbox_interpret_result, _SandboxInterpretRequest
from farna.core.pipeline_engine.sandbox_agent.provisioning import SandboxQueueTimeoutError, _sandbox_provision_and_materialise, _SandboxMaterialiseRequest, _SandboxNodeConfig
from farna.core.pipeline_engine.sandbox_errors import (
    SandboxNodeFailedError as SandboxNodeFailedError,  # noqa: PLC0414 - explicit re-export
)
from farna.core.pipeline_engine.sandbox_mode import (
    _validate_sandbox_mode_config,
    sandbox_jinja_environment,
)
from farna.floor_components import require_floor_components
from farna.util.sandbox_render import render_template

_WORK_ITEM_REFS_INPUT_PROP = "work_item_refs"


class SandboxRateLimitedError(SandboxNodeFailedError):
    """E2B rate-limited the sandbox creation (429 / concurrent-sandbox limit).

    Raised for a SINGLE rate-limit event when the retry loop is NOT enabled
    (the legacy path). Subclassing ``SandboxNodeFailedError`` maps it to the
    retryable ``sandbox.no_output_json`` family by default; the executor's
    LEGACY_ALIASES routes ``SandboxRateLimitedError`` to the dedicated
    retryable ``sandbox.rate_limited`` code.
    """

    error_code: str = "sandbox.rate_limited"


_FULL_MODE_DEFAULT_MAX_BYTES = 5_000_000

_ORG_SANDBOX_STDOUT_RETENTION_MAX_BYTES = "sandbox_stdout_retention_max_bytes"

_DECORATOR_GRACE = 5.0

_IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT = 5.0

_CANCEL_DELIVERY_GRACE_SECONDS = 0.5

_CANCEL_DRAIN_FAILED_EVENT = "sandbox_agent.cancel_retention_drain_failed"

SANDBOX_AGENT_FAILED_SUMMARY = "Sandbox agent execution failed"

_ROUTE_HUB_CLOSE_TIMEOUT = 30.0


def _translate_provider_dispatch_error(
    exc: BaseException,
) -> SandboxRateLimitedError | SandboxQueueTimeoutError | None:
    """FAR-1050 R4 T8/T9: map typed provider failures onto the EXISTING taxonomy.

    Additive translation ONLY — no re-parenting (ADR 040): the provider's
    ``RateLimitedError`` / ``ProvisionTimeoutError`` are not made subclasses
    of the sandbox taxonomy and the sandbox classes are not made subclasses of
    the provider family. Instead the dispatch re-raises the pre-existing
    retryable classes, so the executor's classifier publishes exactly the
    codes it always did (``sandbox.rate_limited`` /
    ``sandbox.queue_timeout``) and a rate limit can never surface as
    ``harness.unknown``. Returns ``None`` when nothing translates, so the
    caller only ever ``raise``\\ s a concrete sandbox-taxonomy class (never a
    generic ``BaseException``).
    """
    from farna.core.runtime_provider import ProvisionTimeoutError, RateLimitedError

    if isinstance(exc, RateLimitedError):
        return SandboxRateLimitedError(str(exc)[:_MAX_ERROR_MSG])
    if isinstance(exc, ProvisionTimeoutError):
        return SandboxQueueTimeoutError(str(exc)[:_MAX_ERROR_MSG])
    return None


def _uncancel_current_task() -> None:
    """Clear one pending cancellation on the CURRENT task (fix for FAR-228).

    ``uncancel()`` is a ``Task`` method, never a module-level function —
    ``asyncio.uncancel()`` raises ``AttributeError``. Must be called from
    within the task being uncancelled (the running task is the only one whose
    pending-cancellation count we are permitted to mutate).
    """
    task = asyncio.current_task()
    if task is not None:
        task.uncancel()


class _BoundedFinalDrain:
    """Serialise the post-cancel final drains so a slow drain is never doubled.

    FAR-1914 round-3 M3: the cancel path wraps a SHIELDED
    ``drain_sandbox_log`` in ``wait_for(...)``. When the read is slow the outer
    wait expires while the shielded drain keeps running; the post-cancel grace
    look then started a SECOND drain over the same ``_drain_offset``, so the
    same bytes — and their ``step_finish`` costs — were appended twice (once
    per drain) before the offset advanced. This holder keeps the in-flight task
    and, on the next look, awaits THAT task (bounded) instead of starting a
    second one — so at most one drain is ever in flight. Once it has finished,
    a later look starts a fresh drain (the grace second look still catches
    content flushed after the cancellation).
    """

    def __init__(
        self,
        drain: Callable[[], Awaitable[None]],
        *,
        timeout: float,
        log_context: dict[str, Any] | None = None,
    ) -> None:
        self._drain = drain
        self._timeout = timeout
        self._log_context = log_context or {}
        self._inflight: asyncio.Future[None] | None = None
        #: True only while ``run_once`` is awaiting the task, so a task failure
        #: is logged exactly once (by the awaiter) and a LATE failure (after a
        #: timed-out wait, when nothing is awaiting) is logged by the callback.
        self._awaiting = False

    async def run_once(self) -> None:
        """Run (or join) the bounded final drain once."""
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.ensure_future(self._drain())
            # Retrieve a late failure even when no later look awaits the task:
            # an unretrieved task exception logs a spurious traceback at GC.
            self._inflight.add_done_callback(self._log_late_failure)
        task = self._inflight
        self._awaiting = True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self._timeout)
        # Nested cancellation here is deliberate — idempotency-gate cleanup must
        # not re-raise early or the delivery-done marker is skipped (fix for
        # FAR-228); the original cancellation re-raises.
        except asyncio.CancelledError:  # NOSONAR
            _uncancel_current_task()
        except TimeoutError:
            # Either the drain is still alive (shielded) — it will run to
            # completion in the background and the next look joins it instead
            # of duplicating the read — or it settled with an exception in the
            # same loop iteration the timer fired. ``wait_for`` reports a
            # timeout in BOTH cases (the timer cancels the shield's OUTER
            # future; an INNER task that already completed keeps its
            # exception), so the boundary failure must be surfaced here: the
            # done callback stays silent (``_awaiting`` is still True) and
            # nothing else observes it. A drain that fails AFTER this point is
            # logged by ``_log_late_failure``; one that failed before the
            # timeout propagates through the ``except Exception`` arm above.
            if not self._log_boundary_failure(task):
                _log.warning("sandbox_agent.cancel_retention_drain_timed_out", extra=self._log_context)
        except Exception:
            # The drain itself failed. Logged HERE (the callback stays silent
            # while awaited) so the failure is never swallowed.
            # ``_log.exception`` is exactly ``error(..., exc_info=True)`` inside
            # an ``except`` arm (same ERROR level, same traceback) — Sonar S8572.
            _log.exception(_CANCEL_DRAIN_FAILED_EVENT, extra=self._log_context)
        finally:
            self._awaiting = False

    def _log_boundary_failure(self, task: asyncio.Future[None]) -> bool:
        """Log a drain that failed on the timeout boundary; return whether it did.

        ``wait_for(asyncio.shield(task), ...)`` raises ``TimeoutError`` even
        when the shielded task has ALREADY settled with an exception: the timer
        cancels the shield's outer future, while the inner task completed with
        the error in the same loop iteration. Without this arm the exception and
        its traceback would be reported only as a timeout (the done callback
        stays silent while ``_awaiting`` is True), losing the real failure.
        """
        if not task.done() or task.cancelled():
            return False
        exc = task.exception()
        if exc is None:
            return False
        _log.error(_CANCEL_DRAIN_FAILED_EVENT, extra=self._log_context, exc_info=exc)
        return True

    def _log_late_failure(self, task: asyncio.Future[None]) -> None:
        """Retrieve (and log) an in-flight drain's failure, never silently."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not self._awaiting:
            _log.error(
                _CANCEL_DRAIN_FAILED_EVENT,
                extra=self._log_context,
                exc_info=exc,
            )


_SCHEMA_MODE_CACHE: dict[str, str] = {}

_SCHEMA_MODE_RESOLVE_TIMEOUT = 3.0


async def _resolve_schema_validator_mode(
    state: dict[str, Any],
    *,
    session_factory: Any | None = None,
    node_id: str = "",
) -> str:
    """Resolve schema_validator_mode from the effective-setting store.

    Resolution order: DB effective-setting store → last-known-good cache →
    env var → "lenient". On resolver failure, emits ERROR-level log and a
    distinguishable telemetry marker, then falls through to cache/env/default.

    Returns:
        "lenient" or "strict".
    """
    # Fast path: no session factory → env/default
    if session_factory is None:
        return os.environ.get("FARNA_CONTROL_SCHEMA_VALIDATOR_MODE", "lenient")

    _org_raw = state.get("_org_id")
    _org_uuid = _parse_uuid_opt(_org_raw)
    if _org_uuid is None:
        return os.environ.get("FARNA_CONTROL_SCHEMA_VALIDATOR_MODE", "lenient")

    from farna.db.settings_resolver import resolve_schema_validator_mode

    try:
        async with session_factory() as _sess, _sess.begin():
            mode = await asyncio.wait_for(
                resolve_schema_validator_mode(_sess, _org_uuid),
                timeout=_SCHEMA_MODE_RESOLVE_TIMEOUT,
            )
    except Exception:
        _org_key = str(_org_uuid)
        cached = _SCHEMA_MODE_CACHE.get(_org_key)
        _log.exception(
            "schema_validator_mode.resolve_failed",
            extra={
                "node_id": node_id,
                "org_id": _org_key,
                "last_known_good": cached,
                "fallback": "lenient",
            },
        )
        # Return cached value if available, else env/default
        return cached or os.environ.get("FARNA_CONTROL_SCHEMA_VALIDATOR_MODE", "lenient")
    else:
        # Cache the resolved value as last-known-good
        _SCHEMA_MODE_CACHE[str(_org_uuid)] = mode
        return mode


async def _run_conformance_gate(
    state: dict[str, Any],
    *,
    node_id: str,
    connector_instance_ids: list[uuid.UUID] | None = None,
    agent_id: uuid.UUID | None = None,
    node_def: dict[str, Any] | None = None,
) -> bool:
    """FAR-215 mid-run capability re-check at node start (block -> HITL).

    On a conformance block this raises a LangGraph ``interrupt()`` (after
    stamping the per-node ``_conformance_blocked_node`` marker and writing the
    audit) — the node body must NOT return a special awaiting_human envelope
    afterwards: the interrupt routes the run to ``awaiting_human`` itself, and
    control never returns to the node. Returns False when the node should
    proceed with normal execution (fast path, resume-approve override, warn/
    observe advisory, or present). ``return True`` is retained only as a
    defensive tail for direct callers/tests where ``interrupt`` is mocked; in
    production the interrupt raises first.

    Reads the run-scoped conformance context (session_factory, org_id,
    environment_profile_id, pipeline_id, hoisted claimed guardrails, run-start
    load-failed marker) set by the executor; the node's bound connector
    instance ids and agent id come from the node definition. *node_def*, when
    provided, is forwarded to the live-manifest reader so a ``sandbox_agent``
    node's mechanically-derived sandbox capability surface (egress certification;
    write/git-credential unknown until PR B — FAR-212 PR A) is included in the
    conformance manifest.

    Behaviour:
      - On resume of THIS node's conformance block (``state`` carries the
        ``_conformance_blocked_node`` marker set before the interrupt) the
        human decision is routed — and only when the decision is STAMPED for
        this block (see FAR-541: its ``review_id`` matches the blocked node id or
        the block's guardrail gate id; ``_hitl_decision`` alone is NEVER
        trusted to skip the check): ``approved`` (or ``deliver_manual``) is
        the documented human override -> the markers are cleared and the node
        continues; ``rejected`` -> the node is DENIED and the run FAILS CLOSED
        (raises ``GuardrailBlockedError`` -> terminal ``check_failed``), never a
        fail-open continuation. A foreign/mismatched decision leaves the block
        standing and re-interrupts. ``_hitl_decision`` persists in state for
        the whole run after ANY HITL resume, so a foreign decision must not
        disable this safety gate.
      - No bound guardrail with a conformance claim -> fast path (no DB).
      - ``absent``/``unknown`` on a ``block``-action guardrail -> raise a HITL
        interrupt (the run transitions to ``awaiting_human`` with a
        machine-readable reason), never silent abort, never fail open.
      - ``absent``/``unknown`` on warn/observe -> log + audit warning, continue.
      - ``present`` -> continue.

    An audit event is appended for the block before the interrupt. The audit
    write is best-effort (failure-isolated) and never carries raw payloads.
    """
    ctx = get_conformance_ctx()
    if ctx is None:
        return False
    session_factory, org_id_raw, environment_profile_id, pipeline_id_raw, *rest = ctx
    claimed_guardrails: list[Any] | None = rest[0] if rest else None
    claims_load_failed: bool = bool(rest[1]) if len(rest) > 1 else False
    run_id_raw: Any = rest[2] if len(rest) > 2 else None
    if session_factory is None or not pipeline_id_raw:
        return False
    if state.get("_conformance_blocked_node") == node_id:
        return _handle_conformance_resume(state, node_id)

    org_uuid = _parse_uuid_opt(org_id_raw)
    if org_uuid is None:
        return False
    pipeline_uuid = _parse_uuid_opt(pipeline_id_raw)
    if pipeline_uuid is None:
        return False
    env_profile_uuid = _parse_uuid_opt(environment_profile_id)

    from farna.core.guardrails.conformance import check_node_start

    result = await check_node_start(
        session_factory,
        org_id=org_uuid,
        pipeline_id=pipeline_uuid,
        node_id=node_id,
        connector_instance_ids=list(connector_instance_ids or []),
        environment_profile_id=env_profile_uuid,
        agent_id=agent_id,
        node_def=node_def,
        claimed_guardrails=claimed_guardrails,
        claims_load_failed=claims_load_failed,
        run_id=_parse_uuid_opt(run_id_raw) if run_id_raw is not None else None,
    )
    if result.blocked:
        return await _handle_conformance_block(session_factory, state, node_id, org_uuid, result)
    if result.warned:
        # Advisory (warn/observe) guardrails never block — log + audit only.
        await _append_conformance_audit(
            session_factory,
            org_id=org_uuid,
            run_id=state.get("_run_id"),
            node_id=node_id,
            detail=result.detail,
            state=result.state,
            event_type="guardrail.conformance_warned_midrun",
        )
    return False


def _handle_conformance_resume(state: dict[str, Any], node_id: str) -> bool:
    """Route a human's decision after a conformance block (True: fail closed).

    FAR-541: ``_hitl_decision`` alone is NEVER trusted — the decision must be
    STAMPED for THIS block (its ``review_id`` matches the blocked node id or the
    block's own guardrail gate id, stamped in state as
    ``_conformance_blocked_gate``). ``_hitl_decision`` persists in state for
    the whole run after ANY HITL resume, so a decision made at an earlier gate
    must not clear (or reject on) this safety gate: a mismatched or missing
    stamp leaves the block standing and re-interrupts — the run keeps waiting
    for a decision that resolves THIS block (``conformance.foreign_decision_ignored``
    warning; gate ids only, never payload content). When the re-interrupt's
    resume value replays in the same execution pass (the human has since
    decided), that value is re-checked instead of falling through — see
    :func:`_recheck_after_conformance_interrupt` (see FAR-541 iteration 4, F-6).

    On a STAMPED ``rejected`` the run FAILS CLOSED: the capability the block
    protected is still unavailable, so the node must NOT execute.
    ``GuardrailBlockedError`` is mapped by the executor to terminal
    ``check_failed``/``check_blocked`` (never a resume).

    The override action is restricted to a recognized allowlist (see FAR-541
    iteration 3, fail-closed on garbage):

    * ``approved`` / ``deliver_manual`` — the documented human override (the
      HITL API writers); the markers are cleared (so a later foreign resume
      replay of this node re-runs the real check) and normal execution
      continues.
    * ``skip`` / ``replay`` — the operator break-glass stamped by the
      recover-node route (routes/runs.py): the pre-FAR-541 semantics kept — a
      stamped skip/replay clears the block so the node re-runs.
    * Anything else (a missing action, ``manual_output``, garbage) does NOT
      clear the block — warn + re-interrupt (``conformance.unknown_override_ignored``).
    """
    decision = state.get("_hitl_decision")
    action = decision.get("action") if isinstance(decision, dict) else None
    stamped_gate = decision.get("review_id") if isinstance(decision, dict) else None
    blocked_gate = str(state.get("_conformance_blocked_gate") or "")
    accepted_stamps = {node_id, blocked_gate} - {""}
    if stamped_gate is None or str(stamped_gate) not in accepted_stamps:
        _log.warning(
            "conformance.foreign_decision_ignored",
            extra={"node_id": node_id, "decision_review_id": stamped_gate},
        )
        # Fail closed: the block STANDS — re-interrupt so the run keeps waiting
        # for a decision stamped for THIS block (a foreign decision never
        # clears a guardrail block).
        replay = interrupt(
            {
                "review_id": blocked_gate or node_id,
                "node_id": node_id,
                "conformance_blocked": True,
                "reason": "awaiting a human decision for this conformance block",
            }
        )
        return _recheck_after_conformance_interrupt(state, node_id, replay)
    if action == "rejected":
        from farna.core.guardrails import GuardrailBlockedError

        raise GuardrailBlockedError(
            f"conformance_gate_{node_id}",
            "capability conformance gate was rejected by the human reviewer; the run fails closed",
        )
    if action not in ("approved", "deliver_manual", "skip", "replay"):
        # FAR-541 iteration 3: only recognized override actions clear the
        # block. Anything else (including a ``manual_output`` decision meant
        # for a manual node, or garbage) fails closed — warn + re-interrupt.
        _log.warning(
            "conformance.unknown_override_ignored",
            extra={"node_id": node_id, "decision_review_id": stamped_gate, "action": action},
        )
        replay = interrupt(
            {
                "review_id": blocked_gate or node_id,
                "node_id": node_id,
                "conformance_blocked": True,
                "reason": "awaiting a recognized override decision for this conformance block",
            }
        )
        return _recheck_after_conformance_interrupt(state, node_id, replay)
    state["_conformance_blocked_node"] = None
    state["_conformance_blocked_gate"] = None
    return False


def _recheck_after_conformance_interrupt(state: dict[str, Any], node_id: str, replay: Any) -> bool:
    """Re-check a REPLAYED conformance resume (mirrors the gate node's pattern).

    When ``interrupt()`` RETURNS a value (rather than pausing the graph), the
    graph resumed within this execution pass and the value is the human's
    decision — falling through to ``True`` here would terminalize the run
    (``GuardrailBlockedError``) while the block is still standing, silently
    discarding the decision the human just committed (see FAR-541 iteration 4,
    F-6). Mirror the gate node's recursive re-entry
    (``return await _hitl_review({**state, "_hitl_decision": decision})``): feed
    the replayed value back through :func:`_handle_conformance_resume` — the
    LIVE state dict is updated in place so the marker-clearing mutations land
    on the state the caller observes. A second foreign replay re-interrupts
    (the run keeps waiting) — the recursion advances one human decision per
    pass, exactly like the gate. A non-dict replay is not a decision; keep
    the block standing.
    """
    if isinstance(replay, dict):
        state["_hitl_decision"] = replay
        return _handle_conformance_resume(state, node_id)
    return True


async def _handle_conformance_block(
    session_factory: Callable[..., Any],
    state: dict[str, Any],
    node_id: str,
    org_uuid: uuid.UUID,
    result: Any,
) -> bool:
    """Audit + stamp the per-node block marker, then raise the HITL interrupt."""
    await _append_conformance_audit(
        session_factory,
        org_id=org_uuid,
        run_id=state.get("_run_id"),
        node_id=node_id,
        detail=result.detail,
        state=result.state,
        event_type="guardrail.conformance_blocked_midrun",
    )
    # Stamp the per-node marker so the resume path can tell THIS node's
    # conformance block apart from any other gate's resume decision
    # (``_hitl_decision`` persists in state for the rest of the run).
    # FAR-541: the block's own gate id is stamped alongside so the resume
    # path can verify the decision was made for THIS block (the HITL API
    # stamps the decision with the claim row's gate id — the guardrail gate
    # id the interrupt was created with).
    state["_conformance_blocked_node"] = node_id
    state["_conformance_blocked_gate"] = str(result.review_id)
    interrupt(
        {
            "review_id": result.review_id,
            "reason": result.detail,
            "node_id": node_id,
            "conformance_state": result.state,
            "conformance_blocked": True,
        }
    )
    return True


async def _append_conformance_audit(
    session_factory: Callable[..., Any],
    *,
    org_id: uuid.UUID,
    run_id: Any,
    node_id: str,
    detail: str,
    state: str,
    event_type: str,
) -> None:
    """Best-effort audit event for a mid-run conformance outcome (never raises)."""
    try:
        async with session_factory() as session, session.begin():
            from farna.db.rls import set_rls_execution_context, set_rls_org

            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            from farna.core.audit_logger import append_audit_event
            from farna.core.audit_logger.labels import SYSTEM_ACTOR

            await append_audit_event(
                session,
                org_id=org_id,
                event_type=event_type,
                resource_type="run",
                resource_id=uuid.UUID(str(run_id)) if run_id else None,
                payload_json={
                    "node_id": node_id,
                    "conformance_state": state,
                    "detail": detail[:5000],
                    "actor": SYSTEM_ACTOR,
                    "summary": f'Guardrail conformance {state} on node "{node_id}"',
                },
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "guardrail.conformance_audit_failed",
            extra={"org_id": str(org_id), "node_id": node_id},
        )


# ---------------------------------------------------------------------------
# FAR-1694 S3/S4 — mid-loop guardrail escalation (suspend + resume)
# ---------------------------------------------------------------------------

_GUARDRAIL_ESCALATION_APPROVED_ACTIONS = ("approved", "deliver_manual")
_GUARDRAIL_ESCALATION_DECISION_KEY = "_hitl_decision"


def _escalation_pending_entry(
    node_id: str,
    review_id: str,
    escalation: HostEscalation,
    run_id: Any,
) -> dict[str, Any]:
    """The summary-only escalation context carried in the interrupt payload."""
    return {
        "kind": GUARDRAIL_ESCALATION_KIND,
        "review_id": review_id,
        "run_id": str(run_id) if run_id is not None else "",
        "node_id": node_id,
        "tool": escalation.tool_name,
        "direction": escalation.direction,
        "guardrail": escalation.guardrail,
        "reason": escalation.reason,
        "args_sha256": escalation.args_sha256,
    }


def _escalation_from_pending(pending: dict[str, Any]) -> HostEscalation:
    """Reconstruct the summary-only escalation from its persisted pending entry."""
    return HostEscalation(
        tool_name=str(pending.get("tool") or ""),
        direction=str(pending.get("direction") or "before"),
        guardrail=str(pending.get("guardrail") or ""),
        reason=str(pending.get("reason") or ""),
        args_sha256=str(pending.get("args_sha256") or ""),
    )


def _escalation_interrupt_payload(node_id: str, pending: dict[str, Any]) -> dict[str, Any]:
    """Build the LangGraph interrupt payload for an in-loop escalation gate.

    Uses the fields the executor's interrupt machinery already routes into the
    HITL briefing: ``description`` and ``subject`` (reviewer-facing text,
    summary-only) plus the full structured ``escalation`` pending summary,
    which the executor stamps onto the claim's ``gate_config_json`` at fire
    time.
    """
    escalation = _escalation_from_pending(pending)
    return {
        "review_id": str(pending.get("review_id") or ""),
        "node_id": node_id,
        "escalation": dict(pending),
        "description": escalation_review_description(escalation),
        "subject": escalation_summary(escalation),
    }


async def _persist_escalation_audit(
    session_factory: Callable[..., Any] | None,
    *,
    org_id: Any,
    run_id: Any,
    node_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """Best-effort audit append through the shared loop-interception sink."""
    from farna.core.guardrails.loop_intercept import LoopInterceptAuditRecord, persist_loop_interception_audit

    await persist_loop_interception_audit(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        records=[LoopInterceptAuditRecord(event_type, payload)],
    )


async def _suspend_for_escalation(
    state: dict[str, Any],
    node_id: str,
    escalation: HostEscalation,
    *,
    session_factory: Callable[..., Any] | None,
    org_id: Any,
    run_id: Any,
) -> None:
    """Audit the escalation and raise LangGraph interrupt().

    ``state`` is intentionally not mutated: LangGraph discards in-place state
    mutations made before ``interrupt()``. The pending context rides in the
    interrupt payload's ``escalation`` member, which the executor stamps onto
    the claim's ``gate_config_json`` at fire time.
    """
    from farna.core.audit_logger.labels import SYSTEM_ACTOR

    review_id = make_escalation_review_id(node_id)
    pending = _escalation_pending_entry(node_id, review_id, escalation, run_id)
    await _persist_escalation_audit(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        event_type="guardrail.loop_escalation_suspended",
        payload={
            "actor": SYSTEM_ACTOR,
            "summary": f'In-loop escalation suspended node "{node_id}" for human decision ({escalation_summary(escalation)})',
            "review_id": review_id,
            **escalation.to_payload(),
        },
    )
    interrupt(_escalation_interrupt_payload(node_id, pending))


def _escalation_context_missing_error(node_id: str, review_id: str) -> GuardrailBlockedError:
    """The fail-closed error for missing/malformed durable escalation context."""
    _log.error(
        "guardrail.escalation_context_missing",
        extra={"node_id": node_id, "review_id": review_id},
    )
    return GuardrailBlockedError(
        "in_loop_escalation",
        "escalation claim context is missing or malformed; failing closed",
    )


def _pending_escalation_fields_valid(pending: dict[str, Any]) -> bool:
    """True when the pending escalation carries every required summary field."""
    for key in ("tool", "direction", "guardrail", "reason", "args_sha256"):
        if not isinstance(pending.get(key), str):
            return False
    return bool(pending.get("tool")) and bool(pending.get("guardrail"))


def _pending_escalation_for_node(
    gate_config: dict[str, Any] | None,
    *,
    review_id: str,
    node_id: str,
) -> dict[str, Any] | None:
    """Validate the claim-stamped pending context for *review_id*.

    Returns None when the pending context belongs to a different node (stale
    decision on a downstream node); raises ``GuardrailBlockedError`` when the
    context is missing or malformed.
    """
    pending = gate_config.get(GUARDRAIL_ESCALATION_CONFIG_KEY) if isinstance(gate_config, dict) else None
    if not isinstance(pending, dict):
        raise _escalation_context_missing_error(node_id, review_id)
    pending_review = pending.get("review_id")
    pending_node = pending.get("node_id")
    if not isinstance(pending_review, str) or pending_review != review_id:
        raise _escalation_context_missing_error(node_id, review_id)
    if not isinstance(pending_node, str) or not pending_node:
        raise _escalation_context_missing_error(node_id, review_id)
    if pending_node != node_id:
        _log.warning(
            "guardrail.escalation_foreign_node_ignored",
            extra={"node_id": node_id, "pending_node_id": pending_node},
        )
        return None
    if not _pending_escalation_fields_valid(pending):
        raise _escalation_context_missing_error(node_id, review_id)
    return pending


def _escalation_rejected_error(pending: dict[str, Any]) -> GuardrailBlockedError:
    """The fail-closed error for a rejected in-loop escalation decision."""
    guardrail = str(pending.get("guardrail") or "in_loop_guardrail")
    tool = str(pending.get("tool") or "")
    return GuardrailBlockedError(
        guardrail,
        f"in-loop escalation for tool {tool!r} by guardrail {guardrail!r} was rejected by the human reviewer; the run fails closed",
    )


async def _grant_escalation_exemption(
    node_id: str,
    pending: dict[str, Any],
    review_id: str,
    *,
    session_factory: Callable[..., Any] | None,
    org_id: Any,
    run_id: Any,
) -> EscalationExemption:
    """Audit the granted exemption and return it (never mutates caller state)."""
    approved_run_id = str(run_id) if run_id is not None else str(pending.get("run_id") or "")
    exemption = EscalationExemption(
        review_id=review_id,
        run_id=approved_run_id,
        guardrail=str(pending.get("guardrail") or ""),
        tool_name=str(pending.get("tool") or ""),
        args_sha256=str(pending.get("args_sha256") or ""),
    )
    from farna.core.audit_logger.labels import SYSTEM_ACTOR

    await _persist_escalation_audit(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        event_type="guardrail.loop_escalation_exemption_granted",
        payload={
            "actor": SYSTEM_ACTOR,
            "summary": f'Approved in-loop escalation exemption granted for node "{node_id}" ({escalation_summary(_escalation_from_pending(pending))})',
            **exemption.evidence(),
        },
    )
    return exemption


async def _resolve_escalation_resume(
    state: dict[str, Any],
    node_id: str,
    *,
    session_factory: Callable[..., Any] | None = None,
    org_id: Any = None,
    run_id: Any = None,
) -> EscalationExemption | None:
    """Resolve an in-loop guardrail escalation decision on resume.

    The resume decision identifies the escalation review; the pending context
    is read from the durable claim's ``gate_config_json`` (never graph-state
    markers, which LangGraph discards before ``interrupt()``). Returns None
    when the decision is absent or belongs to an ordinary gate (normal first
    execution), or when the pending context belongs to a different node.
    Approval returns the one-shot capability exemption; rejection fails closed
    (``GuardrailBlockedError``); a missing or malformed claim context fails
    closed; a foreign or unknown decision re-interrupts until a decision for
    this escalation arrives.
    """
    decision = state.get(_GUARDRAIL_ESCALATION_DECISION_KEY)
    if not isinstance(decision, dict):
        return None
    review_id = decision.get("review_id")
    if not is_guardrail_escalation_review_id(review_id):
        return None
    review_key = cast("str", review_id)
    effective_run_id = run_id if run_id is not None else state.get("_run_id")
    effective_org_id = org_id if org_id is not None else state.get("_org_id")
    gate_config = await escalation_claims.load_escalation_gate_config(
        session_factory,
        run_id=effective_run_id,
        org_id=effective_org_id,
        review_id=review_key,
    )
    pending = _pending_escalation_for_node(gate_config, review_id=review_key, node_id=node_id)
    if pending is None:
        return None
    payload = _escalation_interrupt_payload(node_id, pending)
    current: dict[str, Any] = decision
    while True:
        action = current.get("action")
        stamped_review_id = current.get("review_id")
        if stamped_review_id != review_key:
            _log.warning(
                "guardrail.escalation_foreign_decision_ignored",
                extra={"node_id": node_id, "decision_review_id": stamped_review_id},
            )
        elif action in _GUARDRAIL_ESCALATION_APPROVED_ACTIONS:
            return await _grant_escalation_exemption(
                node_id,
                pending,
                review_key,
                session_factory=session_factory,
                org_id=effective_org_id,
                run_id=effective_run_id,
            )
        elif action == "rejected":
            raise _escalation_rejected_error(pending)
        else:
            _log.warning(
                "guardrail.escalation_unknown_decision_ignored",
                extra={"node_id": node_id, "action": action},
            )
        replay = interrupt(payload)
        if not isinstance(replay, dict):
            raise GuardrailBlockedError("in_loop_escalation", "escalation resume value was not a decision; failing closed")
        current = replay


def _clear_consumed_escalation_decision(result: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Clear a consumed guardrail escalation approval from a returned state update.

    The decision is cleared only when it is an approved guardrail escalation
    decision, so downstream nodes and loops cannot reuse the approval for a
    second exemption. Ordinary gate decisions and rejections pass through.
    """
    decision = state.get(_GUARDRAIL_ESCALATION_DECISION_KEY)
    if not isinstance(decision, dict):
        return result
    if not is_guardrail_escalation_review_id(decision.get("review_id")):
        return result
    if decision.get("action") not in _GUARDRAIL_ESCALATION_APPROVED_ACTIONS:
        return result
    return {**result, _GUARDRAIL_ESCALATION_DECISION_KEY: None}


def _resolve_node_run_overrides(
    run_context: dict[str, Any],
    agent_id: uuid.UUID | None,
    *,
    model_backend_id_str: str | None,
    prompt_template: str,
) -> tuple[str | None, str]:
    """Apply the run's frozen variant overrides on top of the snapshot-embedded node_def.

    FAR-332/342: ``_run_overrides`` (seeded by the executor from the run's
    frozen variant config) may override the model backend id and the per-agent
    prompt version. The override is namespaced under the reserved TOP-LEVEL
    ``_run_overrides`` key — never read from ``run_context["input"]``. Returns
    ``(model_backend_id_str, prompt_template)`` unchanged when no override
    applies.
    """
    _run_overrides = run_context.get("_run_overrides")
    if isinstance(_run_overrides, dict):
        if _run_overrides.get("model_backend_id"):
            model_backend_id_str = str(_run_overrides["model_backend_id"])
        prompt_templates = _run_overrides.get("prompt_templates")
        if isinstance(prompt_templates, dict) and agent_id is not None:
            per_agent_prompt = prompt_templates.get(str(agent_id))
            if isinstance(per_agent_prompt, str) and per_agent_prompt:
                prompt_template = per_agent_prompt
    return model_backend_id_str, prompt_template


def _render_agent_prompt(
    *,
    state: dict[str, Any],
    run_context: dict[str, Any],
    raw_input: Any,
    prompt_template: str,
    node_def: dict[str, Any],
    work_item_refs: list[dict[str, Any]] | None = None,
) -> tuple[str, str | None]:
    """Render the node's prompt template (with FAR-332/342 overrides applied inbound).

    Injects the state, run_context, input, and any resolved parameters into a
    sandboxed Jinja environment, then appends the LLM-routing prompt when the
    node is an ``llm`` routing node. When *work_item_refs* is not ``None`` (the
    node declared the ``work_item_refs`` input property — FAR-794 slice 2b),
    the run's create-time refs are additionally exposed to the template as a
    ``work_item_refs`` top-level variable (read-only data; the template CAN
    bind ``{{ work_item_refs }}`` but nothing here lets a caller-governed
    ``run_context["input"]`` write a run_context key with that name).
    Returns ``(rendered_prompt, routing_mode)``.
    """
    # Validate the node's RESOLVED parameter dict before it reaches the template.
    # This is the last determinate point before the prompt is rendered: the
    # validator's verdict is enforced here (never coerced) instead of an advisory
    # check on demand, so a wrong-typed or missing required value fails the node
    # with a typed error rather than dying in Jinja or silently skipping.
    guard_resolved_parameters(node_def)
    env = sandbox_jinja_environment()
    # FAR-418 / FAR-436: context_scope — the agent's run_context VIEW (the keys
    # fed to the prompt template) is allowlist-gated to the node's need-to-know
    # set. Internal control keys are always preserved by filter_run_context_scope
    # (_CONTEXT_ALWAYS_KEPT). Absent scope = legacy (full run_context view).
    _node_cap = node_def.get("capability_scope") or {}
    scoped_run_context = filter_run_context_scope(run_context, _node_cap.get("context_scope"))
    template_vars: dict[str, Any] = {
        "state": state,
        "run_context": scoped_run_context,
        "input": raw_input,
    }
    if work_item_refs is not None:
        template_vars[_WORK_ITEM_REFS_INPUT_PROP] = [dict(entry) for entry in work_item_refs]
    resolved = node_def.get("_resolved_parameters")
    if isinstance(resolved, dict):
        template_vars["parameter"] = resolved
    rendered_prompt = render_template(env, prompt_template, context=template_vars, label="Prompt template")

    routing_mode: str | None = node_def.get("routing_mode")
    if routing_mode == "llm":
        routing_prompt: str = node_def.get("routing_prompt", "")
        if routing_prompt:
            rendered_prompt = rendered_prompt + "\n\n" + routing_prompt
    return rendered_prompt, routing_mode


def _registry_gated_stub(
    state: dict[str, Any],
    *,
    node_id: str,
    agent_id: uuid.UUID | None,
) -> dict[str, Any] | None:
    """FAR-764 registry-execution gate (ADR 032 D2): the block stub.

    registry-sourced agents that have not been granted by the operator are
    restricted to read-only / no-tool scope. The gated agent set is seeded
    into state by the executor at run start. A gated node returns a stub
    artifact instead of invoking the model - the agent cannot execute until
    the operator grants access. Returns ``None`` when no gate applies.
    """
    gated = state.get("_registry_gated_agents") or set()
    # Compare the canonicalised UUID form, not the raw snapshot string - a
    # non-canonical rendering (uppercase / brace / no-dash) of the same agent
    # id would otherwise slip past the gate and fail it open.
    if agent_id is not None and str(agent_id) in gated:
        return {
            "artifacts": [
                {
                    "node_id": node_id,
                    "status": "blocked",
                    "reason": "registry_sourced_not_granted",
                }
            ]
        }
    return None


def _missing_backend_stub(*, node_id: str, agent_id: uuid.UUID | None) -> dict[str, Any]:
    """FAR-1115: no ``model_backend_id`` - raise (agent node) or stub (plain).

    An agent node (model-backed by intent) whose agent resolves to no
    model_backend_id is a misconfiguration - not a legitimate stub. Surface a
    clear, actionable error naming both the node and the agent so the
    operator can fix the config immediately. Connector-binding / manual nodes
    without agent_id keep the original stub behavior (byte-identical).
    """
    if agent_id is not None:
        raise NodeMissingModelBackendError(node_id=node_id, agent_id=str(agent_id))
    return {"artifacts": [{"node_id": node_id, "status": "executed"}]}


async def _dispatch_node(
    node_def: dict[str, Any],
    state: dict[str, Any],
    *,
    node_id: str,
    agent_id: uuid.UUID | None,
    max_input_length: int | None,
) -> tuple[dict[str, Any] | None, str, str, Any]:
    """Node-start gates and stub dispatch (see FAR-215 / FAR-764 / FAR-1115).

    Runs the mid-run conformance gate, the registry-execution gate and the
    missing-model-backend branch, resolving the FAR-332/342 run overrides on
    the way.  Returns ``(stub, model_backend_id_str, prompt_template,
    raw_input)``:

    - *stub* is not ``None`` -> return it from the node without invoking the
      model (registry-gate block, or the connector/manual stub for a node
      with no backend); the other elements are placeholders.
    - *stub* is ``None`` -> the agent path proceeds with the resolved backend
      id, prompt template, and the PRE-truncation ``raw_input`` (the same
      value the original inline body captured before truncating).

    Raises :class:`NodeMissingModelBackendError` when an agent node's agent
    resolves to no model backend (see FAR-1115) - a misconfiguration, never a
    silent stub.
    """
    # FAR-215: mid-run capability re-check at node start. If a bound
    # block-action guardrail's conformance claim is absent/unknown against
    # the live manifest, the node is blocked and routed to HITL - the gate
    # raises a LangGraph interrupt, so control never reaches the node body.
    await _run_conformance_gate(state, node_id=node_id, agent_id=agent_id)

    # FAR-764: registry execution gate (ADR 032 D2) - one-line stub branch.
    gated_stub = _registry_gated_stub(state, node_id=node_id, agent_id=agent_id)
    if gated_stub is not None:
        return gated_stub, "", "", ""

    run_context: dict[str, Any] = state.get("run_context") or {}
    raw_input = run_context.get("input", {})

    # Truncate input if max_input_length is configured for this agent.
    # ORDER IS LOAD-BEARING: the truncation happens BEFORE the stub branch
    # below, so even a node that never reaches the model leaves the
    # truncated input in state (pinned by
    # test_node_runner_truncates_input_in_state).
    if max_input_length is not None and isinstance(raw_input, str):
        run_context["input"] = truncate_input(raw_input, max_input_length)

    # Get agent data from node_def (embedded at snapshot creation).
    prompt_template = node_def.get("prompt_template") or ""
    model_backend_id_str = node_def.get("model_backend_id")

    # FAR-332: a model_backend_id run_context override (fired by the variant
    # comparison / A/B test views) takes precedence over the snapshot-embedded
    # node_def backend, so every variant can run on a different model backend.
    # The override is namespaced under the reserved TOP-LEVEL ``_run_overrides``
    # key, seeded by the executor from the run's frozen variant config - never
    # read from ``run_context["input"]``, where a bare top-level
    # ``model_backend_id`` (or a crafted ``_run_overrides``) in user-supplied
    # input is DATA and could silently reroute model routing.
    #
    # FAR-342: a prompt_templates override (resolved from the variant's
    # prompt_version picker at run creation) likewise takes precedence over
    # the snapshot-embedded node_def prompt, so every variant renders with
    # its own prompt version. The override is a PER-AGENT map, so each node
    # reads ONLY the template for its own agent - one agent's template never
    # clobbers another's in a multi-agent snapshot. When the node's agent is
    # absent from the map, fall back to the node_def prompt. Because the
    # executor only ever seeds this from ``variant_config_snapshot``, a NORMAL
    # run that carries ``_run_overrides`` as caller input never reaches this
    # boundary (injection surface closed by FAR-342).
    model_backend_id_str, prompt_template = _resolve_node_run_overrides(
        run_context,
        agent_id,
        model_backend_id_str=model_backend_id_str,
        prompt_template=prompt_template,
    )

    # If no model_backend_id, fall back to stub behavior
    # (connector_binding nodes, manual nodes routed through wrong path, etc.).
    # FAR-1115 lives in ``_missing_backend_stub``: raise for a misconfigured
    # agent node, byte-identical stub otherwise.
    if not model_backend_id_str:
        return _missing_backend_stub(node_id=node_id, agent_id=agent_id), "", "", ""
    return None, model_backend_id_str, prompt_template, raw_input


def _script_enforcement_requires_remote(
    *,
    sandbox_mode: str,
    egress_policy: str | None,
    resource_limits: dict[str, Any] | None,
    read_only: bool,
    git_credentials: str | None,
) -> bool:
    """Script mode that REQUIRES enforcement needs a REMOTE E2B provider."""
    return bool(sandbox_mode == "script" and (egress_policy in ("deny_all", "selected") or resource_limits or read_only or git_credentials in ("scoped", "none")))


def _resolved_e2b_key_for_enforcement() -> str | None:
    """Resolved remote E2B credential (see FAR-1159, FAR-1171).

    Serves BOTH the script-enforcement refusal AND the E2B
    ``AsyncSandbox.create`` credential: resolves ``FARNA_CONTROL_E2B_API_KEY``
    through the runtime-config bridge (override wins over env — the same
    bridge the provider-registration gate uses, so the paths cannot
    disagree) and layers the legacy ``E2B_API_KEY`` env fallback exactly as
    before. ``None`` => fail closed.
    """
    from farna.core.runtime_config.key_bridge import get_e2b_api_key

    return get_e2b_api_key() or os.environ.get("E2B_API_KEY")


def _run_identity_strs(state: dict[str, Any]) -> tuple[str, str, str]:
    """Derive the run/pipeline/org identity strings from internal state keys.

    An explicit ``None`` state value renders as ``""`` — the same result a
    missing key produces — never the literal string ``"None"`` (gh-1802).
    """
    _run_id = state.get("_run_id")
    _pipeline_id = state.get("_pipeline_id")
    _org_id = state.get("_org_id")
    return (
        str(_run_id) if _run_id is not None else "",
        str(_pipeline_id) if _pipeline_id is not None else "",
        str(_org_id) if _org_id is not None else "",
    )


async def _resolve_sandbox_git_content_config(config: _SandboxNodeConfig) -> _SandboxNodeConfig:
    """FAR-220: replace whole-field git content refs with their pinned content.

    Runs at the agent_command rendering point BEFORE dispatch, so every
    provider path (Bundled Runner, legacy E2B) receives resolved fields:

    * a non-ref field passes through untouched (zero cost for inline content);
    * a pinned ``git+<repo>@<sha>#<path>`` ref is fetched at that exact commit
      and the file content replaces the ref (the fetched content then flows
      through the normal Jinja render for llm mode / verbatim for script mode);
    * an UNPINNED ref or a fetch failure raises a typed
      :class:`GitContentRefError` / :class:`GitContentFetchError` — fail
      closed: the node errors with an observed message instead of dispatching
      the raw ref string to the agent;
    * a command that is NOT itself a ref but CONTAINS a ``git+`` token raises
      :class:`GitContentRefError` (M1 fail-closed) — the joined string of a
      mixed ``agent_commands`` list would otherwise dispatch the raw ref
      literal to the shell. Defence in depth for save-gate bypasses (e.g. MCP
      ``update_pipeline_graph``). A prompt that merely MENTIONS ``git+``
      mid-string is legitimate inline text and is not affected: only the
      command field (the string executed by the shell) carries this check.

    The resolved pin (repo/sha/path) is logged by the resolver for audit; the
    pinned SHA itself is already resident in the run snapshot (graph-save
    validation rejects unpinned refs, and ``farna-control apply`` pins before write).
    """
    from farna.core.pipeline_engine.git_content import (
        GIT_CONTENT_PREFIX,
        GitContentRefError,
        is_git_content_ref,
        resolve_git_content_field,
    )

    prompt = config.agent_prompt_template
    command = config.agent_command
    # M1 fail-closed: a raw git+ token anywhere in the command that is not a
    # whole-field ref means a mixed/embedded ref would reach the shell as a
    # literal. Raise BEFORE any fetch so the error names the field without a
    # network round-trip.
    if GIT_CONTENT_PREFIX in command and not is_git_content_ref(command):
        msg = f"agent_command of sandbox_agent node {config.node_id!r} carries a {GIT_CONTENT_PREFIX} git content token but is not a whole-field git content ref — git content refs must be the whole field, not one command of several (got {command.strip()[:160]!r})"
        raise GitContentRefError(msg)
    if not (is_git_content_ref(prompt) or is_git_content_ref(command)):
        return config
    resolved_prompt = await resolve_git_content_field(
        prompt,
        node_id=config.node_id,
        field="agent_prompt",
    )
    resolved_command = await resolve_git_content_field(
        command,
        node_id=config.node_id,
        field="agent_command",
    )
    # ``dataclasses.replace`` already returns the concrete dataclass as far as
    # mypy is concerned, but SonarCloud's analyser only sees the stdlib's
    # ``_DataclassInstance`` return type (S5886/S5890). Cast for the analyser
    # and tell mypy the cast is deliberate.
    return cast(  # type: ignore[redundant-cast]
        _SandboxNodeConfig,
        _dc_replace(config, agent_prompt_template=resolved_prompt, agent_command=resolved_command),
    )


async def _retain_cancellation_evidence(  # NOSONAR S3776 - one cancellation-evidence step; the deliberate nested CancelledError handlers + uncancel calls are a single documented contract
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    delivery_sentinel: str | None,
    stdout_cap: int,
    drained_chunks: list[str],
    _resolved_provider: str,
) -> None:
    """FAR-228 / FAR-704: retain delivery + triage evidence before a cancellation
    re-raises.

    Extracted verbatim from ``_sandbox_agent_impl``'s ``except
    asyncio.CancelledError`` arm (see FAR-310 hardening wave 4): that arm was the
    largest ``except`` body in the file. It reads the per-dispatch state from
    ``_state`` — the same fields the arm refreshed from it — so a phase that
    raised part-way through still contributes exactly what its former locals
    held.

    INVARIANT: this helper NEVER swallows the dispatch's cancellation. The two
    nested ``except asyncio.CancelledError`` handlers below are deliberate and
    call ``_uncancel_current_task()`` so the evidence writes complete; the
    caller re-raises the original cancellation immediately after this returns.
    Nothing here raises on a best-effort failure (each write is guarded).
    """
    sandbox = _state.sandbox
    _drain_fn = _state.drain_fn
    _sandbox_id = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    stall_reason = _state.stall_reason
    attempt_key = _state.attempt_key
    _stdout_cap = stdout_cap
    # FAR-228 (THE INCIDENT FIX): before re-raising, retain delivery
    # evidence. Run 9559's attempt 1 was cancelled AFTER the email was
    # sent but no marker was retained, so attempt 2 re-sent it. The
    # cancellation may land between the last 5s drain tick and the
    # process exit, so do ONE guarded final drain, then best-effort
    # persist a delivery_done marker when the sentinel is a full-line
    # match in the drained tail.
    if _drain_fn is not None and sandbox is not None:
        # FAR-1914 round-3 M3: ONE sequencer for both looks. A slow
        # shielded drain must never be re-started by the grace look (that
        # duplicated bytes and their step_finish costs on the same
        # _drain_offset); the second look joins the in-flight task instead.
        _final_drain = _BoundedFinalDrain(
            _drain_fn,
            timeout=_IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT,
            log_context={"node_id": node_id, "run_id": run_id},
        )

        await _final_drain.run_once()
        # FAR-1914 B2: one bounded second look. A delivered-then-killed run
        # can flush its `gh pr create` line just after the cancellation
        # lands; without this grace the marker is built from a tail that
        # predates the delivery and the run reads as a bare failure.
        if _CANCEL_DELIVERY_GRACE_SECONDS > 0:
            try:
                await asyncio.sleep(_CANCEL_DELIVERY_GRACE_SECONDS)
            except asyncio.CancelledError:  # NOSONAR
                _uncancel_current_task()
            # Join the in-flight drain (or start a fresh look once it has
            # completed) — never a second concurrent drain.
            await _final_drain.run_once()
    # FAR-704: retain cancellation TRIAGE evidence whenever a sandbox
    # existed. The absolute node-deadline watchdog (pipeline_execution)
    # cancels this dispatch before output.json is ever read, so no node
    # envelope reaches run_node_outputs — without this marker the run
    # detail carries nodes:[] and Mode 2 (healthy agent killed at E2B
    # endAt) vs Mode 3 (provider op-timeout) cannot be told apart
    # post-hoc. The marker is the dedicated attempt_key-keyed retention
    # store (see FAR-188); it NEVER rides outputs_json / node_telemetry_json
    # (the Agent Return Contract columns). The FAR-228 delivery_done
    # stamp rides the SAME marker when the sentinel was drained (the
    # marker merge is monotone — a later retry never unsets it).
    if sandbox is not None:
        _drained_tail = "".join(drained_chunks)
        # The E2B kill reason only lives in the sandbox logs, and the
        # logs endpoint only serves live sandboxes — fetch the tail
        # BEFORE the finally-block kill, while the sandbox may still be
        # alive (see FAR-97/FAR-197 observability, mirrored here). Guarded +
        # bounded + cancel-safe: a nested cancel or any error degrades
        # to an empty tail, never blocks the marker write or the
        # original cancellation's re-raise.
        _cancel_log_tail = ""
        try:
            _cancel_log_tail = await asyncio.wait_for(
                asyncio.shield(
                    _provider_seams._read_log_tail_via_provider(
                        _sandbox_id,
                        max_bytes=6000,
                        provider_type=_resolved_provider,
                        borrowed_provider=_dispatch_provider,
                    )
                ),
                timeout=_IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT,
            )
        # Nested cancellation is deliberate — the triage marker must
        # still be written; the caller re-raises the original
        # cancellation after this helper returns.
        except asyncio.CancelledError:  # NOSONAR
            _uncancel_current_task()
        except Exception:
            _log.exception(
                "sandbox_agent.cancel_log_tail_fetch_failed",
                extra={"node_id": node_id, "run_id": run_id},
            )
        _cancel_sentinel_hit = bool(delivery_sentinel and _source_contains_delivery_sentinel(_drained_tail, delivery_sentinel))
        _cancel_pr_url = _extract_pr_url(_drained_tail)
        # FAR-1914 B2 / C1: the PR url is EVIDENCE, never a gate. Only the
        # configured full-line sentinel may set ``delivery_done`` — the
        # idempotency gate suppresses a retry on that field alone, so
        # arming it from ANY url in the tail (a ``gh pr list --json url``
        # payload, a quoted url) could turn a false positive into a MISSED
        # delivery. The url is retained on the marker's existing
        # non-gating ``pr_url`` field for human/analytics evidence.
        _cancel_no_output_reason = stall_reason or "Sandbox attempt cancelled before a terminal node envelope was produced (node-deadline watchdog, run cancel, or worker shutdown)"
        if _cancel_sentinel_hit:
            _cancel_summary = "Sandbox agent cancelled after delivery sentinel observed — delivery_done retained (idempotency gate)"
        elif _cancel_pr_url:
            _cancel_summary = "Sandbox agent cancelled after a PR url was observed — pr_url retained as non-gating evidence"
        else:
            _cancel_summary = "Sandbox agent cancelled — triage evidence retained (FAR-704)"
        _cancel_marker: dict[str, Any] = {
            "_modulo_marker": True,
            "status": "failed",
            "summary": _cancel_summary,
            "raw_output": _redact_raw_output(_drained_tail)[:_stdout_cap],
            "parse_error": "",
            "pr_url": _cancel_pr_url,
            "exit_code": -1,
            "stdout_length": len(_drained_tail),
            "stderr_length": 0,
            "attempt_key": attempt_key,
            "node_id": node_id,
            # FAR-704 triage surface: the run detail API projects markers
            # carrying this flag into RunResponse.deadline_triage.
            "deadline_triage": True,
            "no_output_reason": sanitize_error_text(_cancel_no_output_reason),
            "sandbox_log_tail": sanitize_error_text(_redact_raw_output(_cancel_log_tail)),
        }
        if _cancel_sentinel_hit:
            _cancel_marker["delivery_done"] = True
        try:
            await _sandbox_cancel_retention_persist(
                session_factory=session_factory,
                run_id=run_id,
                org_id=org_id,
                node_id=node_id,
                # FAR-2082: the kill's evidence is stored under its OWN key,
                # never the node's normal attempt key — a kill that produced
                # nothing must not look like work by row existence, and it
                # must not overwrite the attempt's real marker. The marker
                # payload keeps the real attempt_key/node_id (evidence
                # attribution); only the ROW identity moves.
                attempt_key=_cancel_triage_attempt_key(run_id, node_id, attempt_key),
                marker=_cancel_marker,
            )
        # Nested cancellation here is deliberate — idempotency-gate cleanup
        # must not re-raise early or the delivery-done marker is skipped
        # (fix for FAR-228); the caller re-raises the original cancellation.
        except asyncio.CancelledError:  # NOSONAR
            _uncancel_current_task()
        except Exception:
            _log.exception(
                "sandbox_agent.cancel_retention_persist_failed",
                extra={"node_id": node_id, "run_id": run_id},
            )


async def _sandbox_agent_impl(  # NOSONAR S3776 - sandbox root dispatch; delegates to extracted helpers — FAR-310
    state: dict[str, Any],
    *,
    config: _SandboxNodeConfig,
) -> dict[str, Any]:
    # FLOOR-04: policy decision point, policy enforcement point and egress
    # mediator absence fails closed FIRST — before route resolution selects a
    # provider or builds a hub, and before any sandbox is created — so a
    # refused dispatch leaks no route provider/hub and no job starts.
    require_floor_components()

    # FAR-220: resolve git-sourced content refs BEFORE the config is
    # destructured / dispatched (covers both the Bundled Runner early-return
    # path and the legacy E2B render path below).
    config = await _resolve_sandbox_git_content_config(config)
    # Destructure the immutable config back to the local names the dispatch
    # body uses, so the body is unchanged from the pre-dataclass form. Only the
    # SIGNATURE narrows to a single config object — the running body behaves
    # identically.
    node_id = config.node_id
    node_def = config.node_def
    sandbox_mode = config.sandbox_mode
    agent_command = config.agent_command
    agent_prompt_template = config.agent_prompt_template
    template_id = config.template_id
    egress_policy = config.egress_policy
    egress_allowlist = config.egress_allowlist
    resource_limits = config.resource_limits
    read_only = config.read_only
    git_credentials = config.git_credentials
    wallclock_budget_seconds = config.wallclock_budget_seconds
    output_schema_json = config.output_schema_json
    sandbox_timeout = config.sandbox_timeout
    stall_timeout_override = config.stall_timeout_override
    context_files = config.context_files
    enable_heartbeat = config.enable_heartbeat
    watch_log_path = config.watch_log_path
    stdout_percentage_delta = config.stdout_percentage_delta
    watch_globs = config.watch_globs
    stdout_retention_mode = config.stdout_retention_mode
    stdout_max_bytes = config.stdout_max_bytes
    delivery_sentinel = config.delivery_sentinel
    single_pr_per_run = config.single_pr_per_run
    loop_intercept_config = config.loop_intercept_config
    session_factory = config.session_factory
    workspace_inputs = config.workspace_inputs
    schema_id = config.schema_id
    schema_version = config.schema_version

    # FAR-899: resolve schema_validator_mode from the effective-setting store
    # (org.settings_json → system_config → env var → "lenient") instead of
    # reading the env var directly.  FIX E: single helper replaces 3
    # copy-pasted blocks.
    schema_validator_mode = await _resolve_schema_validator_mode(
        state,
        session_factory=config.session_factory,
        node_id=node_id,
    )

    # FAR-582: the sandbox watchdog + artifact writer are created during
    # provisioning (after the sandbox is created). Bind them up-front so the
    # terminal/exception paths that finalize artifacts can never hit
    # UnboundLocalError when provisioning fails before they are assigned.
    _artifact_writer: "ArtifactWriter | None" = None  # noqa: UP037 — quotes needed: no `from __future__ import annotations`
    # FAR-844: streaming artifact writer for incremental stdout capture during
    # drain. Pre-bound so terminal/exception paths can safely check it.
    _streaming_writer_instance: "StreamingArtifactWriter | None" = None  # noqa: UP037

    # FAR-792: effective stdout/stderr retention cap for this node. "tail"
    # (legacy default) keeps the 512KB bound; "full" honours stdout_max_bytes
    # (or the 5MB default). FAR-811: the org-level ceiling
    # (system_config.sandbox_stdout_retention_max_bytes) hard-clamps the node's
    # cap so no node can request an unbounded cap. The same cap drives the
    # stored artifact slices, the retention markers and the watchdog drain
    # window.
    _stdout_cap = await _resolve_effective_stdout_cap(
        session_factory=config.session_factory,
        node_id=node_id,
        stdout_retention_mode=stdout_retention_mode,
        stdout_max_bytes=stdout_max_bytes,
    )

    from opentelemetry import trace as _otel_trace

    # FAR-310: the loop-interception, runner-binding and runtime-provider
    # names are now imported (lazily, unchanged) inside the phase coroutines
    # that use them, so a dispatch that never reaches a phase does not import
    # them either. ``_otel_trace`` stays here — the failure handler below
    # records the sandbox.agent.output span event.

    # FAR-1694 S4: resolve an in-loop escalation decision BEFORE any sandbox
    # work, reading its pending context from the durable claim. Approval yields
    # a one-shot capability exemption injected into this execution's
    # loop-intercept server; rejection and missing/malformed claim context fail
    # closed.
    _escalation_exemption = await _resolve_escalation_resume(
        state,
        node_id,
        session_factory=session_factory,
        org_id=state.get("_org_id"),
        run_id=state.get("_run_id"),
    )

    # FAR-215: mid-run capability re-check at node start (block -> HITL).
    # The gate raises a LangGraph interrupt on block; control only reaches
    # the sandbox body when the node may proceed. node_def is forwarded so
    # the sandbox capability surface (egress certification; write/git-credential
    # unknown until PR B — FAR-212 PR A) is mechanically derived into the
    # conformance manifest.
    agent_id = _parse_uuid_opt(node_def.get("agent_id"))
    await _run_conformance_gate(state, node_id=node_id, agent_id=agent_id, node_def=node_def)

    # D8 (see FAR-594): the provider tier attribution for the dispatch marker.
    # Default = the legacy E2B route ("e2b" or the historical "none" default);
    # a bound profile's declared provider_type overwrites it below (see FAR-1051),
    # so a Kubernetes dispatch is attributed to "kubernetes" instead of being
    # silently counted as E2B. The attribution is unconditional rather than a
    # conditional fallback, so a future provider branch that forgets to set
    # the variable would produce a type error, not a silent default (see FAR-995).
    # Import is local to match this file's lazy-import convention for
    # runner_capacity.
    from farna.core.runner_capacity import RUNNER_PROVIDER_E2B

    _resolved_provider: str = RUNNER_PROVIDER_E2B

    # FAR-1085: the profile's canonical network policy is only available when a
    # dispatch route was resolved (i.e. a DB-backed dispatch). Session-factory-
    # less invocations take the legacy E2B path with no bound profile, so the
    # policy stays unset and the canonical resolver falls through to the tier
    # default.
    _profile_net_policy: str | None = None

    # D4 dispatch adapter (see FAR-590): branch on the PIPELINE-LEVEL bound
    # profile's provider_type (the validated, same-org-enforced
    # PipelineSnapshot.environment_profile_id — consumed at dispatch).
    #  - runner_docker -> the Bundled Runner path (hub-resolved Docker
    #    provider, hardened workspace, streaming exec) — both sandbox modes.
    #  - local -> the provider-mediated path via the OS-sandboxed local
    #    route (requires an explicit config_json.sandbox.engine setting and a
    #    discovered MXC executor; fails closed with a typed config error
    #    otherwise — never a bare host-process fallback).
    #  - legacy-inert local_docker -> dispatch-unbound: the typed config error
    #    propagates (operator re-binds deliberately; the old
    #    conformance-context-only binding never silently activates).
    #  - e2b -> the legacy E2B path below, with a LOUD dispatch-time timeout
    #    validation (GraphValidator parity, no silent clamp).
    #  - kubernetes (see FAR-1051) -> the provider-mediated path below with the
    #    hub-resolved Kubernetes provider; an unregistered provider raises the
    #    typed ProviderNotConfiguredError naming FARNA_CONTROL_KUBERNETES_ENABLED
    #    (no silent fallback to E2B or local).
    #  - none -> the historical E2B default route, unchanged.
    #  FAR-1598: BEFORE any of those branches, a bound TEAM-PRIVATE profile
    #  is re-validated against the pipeline's effective owner team with the
    #  shared FAR-1558 predicate — a drifted/forged cross-team binding raises
    #  the typed dispatch-unbound error (named environment_profile_team_mismatch)
    #  and selects NO provider, never a silent fallback.
    #
    # FAR-1051: the route below may carry a HUB-RESOLVED provider
    # (kubernetes, or the OS-sandboxed local provider). Pre-bound at function
    # scope — BEFORE route resolution assigns them — so the provisioning site
    # and the finally-block teardown reference them directly on every path
    # (see FAR-1315 pre-bind pattern). The runner_docker route returns above, and
    # the e2b/none routes carry no provider, so only a hub-resolved
    # (kubernetes or local) route populates them.
    # Disposal: the dispatch's finally acloses the hub. On the pre-try
    # early-return paths (template / idempotency skips) the route's provider
    # has NOT been used yet — its API client is built lazily on first use —
    # so nothing external is left open there.
    _route_provider: RuntimeProvider | None = None
    _pending_workspace_selection: Any | None = None
    _route_hub: Any = None
    # FAR-1051 review: a kubernetes-bound profile's declared image_ref is the
    # authoritative pod image, exactly as the bundled-runner mapper
    # (runner_dispatch._workspace_spec_for_dispatch) treats it. Pre-bound so the
    # legacy / non-kubernetes paths keep using the node's E2B template_id.
    _route_image_ref: str | None = None
    if session_factory is not None:
        from farna.core.bundled_runner.runner_dispatch import validate_e2b_dispatch_timeout
        from farna.settings import get_settings

        # FAR-1598: the ctx -> route seam (profile id AND pipeline id both
        # read from the executor-frozen conformance ctx) — the backstop inside
        # route resolution refuses a drifted team-mismatched binding here,
        # before any provider is selected.
        _route = await _resolve_sandbox_dispatch_route_for_run(state, session_factory)
        if _route.profile is not None:
            _profile_net_policy = getattr(_route.profile, "network_policy", None)

        profile_cap = int(_route.profile.max_node_seconds) if _route.profile is not None and getattr(_route.profile, "max_node_seconds", None) is not None else None
        transport_cap = int(get_settings().saq_run_timeout)
        effective_cap = min(profile_cap, transport_cap) if profile_cap is not None else transport_cap
        validate_e2b_dispatch_timeout(
            sandbox_timeout,
            max_timeout_seconds=effective_cap if _route.profile is not None else None,
        )

        if _route.provider_type == "runner_docker":
            from farna.core.bundled_runner.runner_dispatch import run_bundled_runner_node

            # FAR-899: thread the resolved mode into the Bundled Runner path so
            # its output-schema gate honours the operator toggle (the config is
            # frozen, so replace rather than mutate).
            return await run_bundled_runner_node(
                state,
                _dc_replace(config, schema_validator_mode=schema_validator_mode),
                _route,
            )
        if _route.profile is not None:
            # FAR-1051: the bound profile's declared provider type drives BOTH
            # the marker attribution and the create / isolation / file-IO
            # provider resolution below. Only "e2b", "kubernetes" and the
            # OS-sandboxed "local" route can reach this point ("runner_docker"
            # returned above; the legacy-inert "local_docker" raises in route
            # resolution), so the value doubles as the egress tier name (all
            # three are registered in _TIER_ENFORCEMENT).
            _resolved_provider = str(_route.provider_type)
            # FAR-1051: the route resolved — and fail-loud VALIDATED — the
            # profile's provider through its hub (kubernetes). Reuse THAT
            # instance as this dispatch's provider: one client for the whole
            # dispatch instead of a second hub build at provisioning time
            # (the e2b route carries no provider, so this stays None there).
            # The route hub is aclosed in the finally below.
            _route_provider = _route.provider
            _route_hub = _route.hub
            _pending_workspace_selection = getattr(_route, "pending_workspace_selection", None)
            # FAR-1051 review: a kubernetes route carries the bound profile's
            # declared image_ref (None on every other route), so one profile
            # resolves the SAME pod image on both dispatch arms. Read
            # branchlessly here; the template_id fallback lives at the spec
            # build below.
            _route_image_ref = _route.image_ref_override

    # FAR-1784: enforce the air-gap substrate boundary at the sandbox dispatch
    # path. The legacy E2B route (``_resolved_provider`` is the E2B default —
    # selected for the historical "none" default route, i.e. a sandbox node with
    # NO bound profile, and for the session-factory-less direct-dispatch path;
    # defensively an explicit "e2b" too) dispatches to the vendor-hosted E2B
    # sandbox API, which is outside the perimeter. Refuse it HERE — after route
    # resolution and before any provider or sandbox is created — while air-gap
    # mode is on, so catalogue/listing filtering is not the only control. The
    # toggle is read at dispatch time (not import time). A bound profile that
    # declares e2b is already refused inside ``resolve_sandbox_dispatch_route``;
    # a capable substrate (runner_docker / kubernetes) never reaches this raise.
    if _provider_seams._is_legacy_e2b_route(_resolved_provider):
        from farna.core.air_gap import is_air_gap_mode_enabled
        from farna.core.bundled_runner.runner_dispatch import AirGapSubstrateRefusedError

        if is_air_gap_mode_enabled():
            raise AirGapSubstrateRefusedError(_resolved_provider)

    run_context: dict[str, Any] = state.get("run_context") or {}
    raw_input: Any = run_context.get("input", {})

    run_id, pipeline_id, org_id = _run_identity_strs(state)

    _rendered = _render_sandbox_prompt_and_command(
        state=state,
        node_def=node_def,
        sandbox_mode=sandbox_mode,
        agent_command=agent_command,
        agent_prompt_template=agent_prompt_template,
        run_context=run_context,
        raw_input=raw_input,
        run_id=run_id,
        node_id=node_id,
    )
    if isinstance(_rendered, dict):
        return _rendered
    rendered_prompt, rendered_agent_command = _rendered

    start_time = time.monotonic()
    sandbox: _ProviderMediatedHandle | None = None
    # The per-dispatch RuntimeProvider + its hub-less handle; resolved once,
    # before create, and disposed in the finally block.
    _dispatch_provider: RuntimeProvider | None = None
    # The executor's CAPTURED claim token (seeded into LangGraph state as
    # ``_claim_lease`` at execute/resume start). Used to fence the DB-atomic
    # dispatch marker so a superseded original cannot set a marker / create a
    # sandbox for a run a successor owns.
    claim_lease: str | None = state.get("_claim_lease")
    dispatch_marker_set = False
    # FAR-296 Phase 2 fencing lease: True once the script-mode fencing lease
    # is persisted IMMEDIATELY BEFORE ``sandbox.commands.run`` — i.e. the
    # script PROCESS has started (execution claimed). Gates the stage-split:
    # a fault with ``_script_lease_claimed`` True is POST-CLAIM (terminal,
    # never retryable); before it the fault is PRE-CLAIM (retryable).
    _script_lease_claimed = False
    # FAR-296 Phase 3b-3: platform-side resource-cap killer state lives on
    # the per-run _SandboxWatchdog instance (never LangGraph state):
    # ``_budget_check_ticks`` counts watchdog.tick invocations to pace the
    # get_metrics() poll; ``_budget_killed`` flips True the instant the killer
    # kills the sandbox so the post-watchdog classification raises
    # ScriptBudgetKilledError (never a generic side-effect-unknown / failed
    # misclassification).
    # Per-node, per-claim-attempt idempotency key (dist/cleanup-idempotency D5):
    # ``run:{run_id}:node:{node_id}:{claim_count}``. Derived from the run row's
    # claim_count inside the fenced acquire, carried by the dispatch marker, and
    # surfaced on the node output/telemetry so a re-run of the same node under a
    # DIFFERENT claim is distinguishable (a successor resumes from the previous
    # claim's checkpoint and re-executes the wedged node with a new attempt key).
    attempt_key: str | None = None

    _stdout_len = 0
    _stderr_len = 0
    _sandbox_id: str | None = None
    agent_stdout: str = ""
    agent_stderr: str = ""
    output_json: Any = None
    # FAR-1315: the captured streams and the agent-reported pr_url are bound
    # inside the try; pre-bind at function scope (same pattern as the vars
    # above) so the finally-block settle REFERENCES them directly instead of
    # probing ``locals()`` by string name — an unbound value is simply "" /
    # None, which contributes no spend evidence.
    agent_stdout_raw: str = ""
    agent_stderr_raw: str = ""
    pr_url: str = ""
    # FAR-228: the cancellation-retention handler below runs whenever a
    # CancelledError escapes — including during provisioning, BEFORE the
    # inner drain closure is ever defined. Pre-bind at function scope so
    # the handler's guard (`_drain_fn is not None`) short-circuits safely
    # instead of raising UnboundLocalError that replaces the cancellation.
    _drain_fn: Any = None
    _drained_chunks: list[str] = []
    # FAR-704: the idle-watchdog stall reason (published on ``_state`` by the
    # exec phase) is read by ``_retain_cancellation_evidence`` — the extracted
    # cancellation handler — so a stall kill's no_output_reason carries it.
    # No local pre-bind is needed here any more: the helper reads it from
    # ``_state``, whose ``stall_reason`` field defaults to None.
    # FAR-211: the local loop-interception callback server, started when the
    # node's loop_intercept config is enabled AND the pipeline has bound
    # guardrails. Pre-bound at function scope so the finally-block teardown
    # short-circuits safely (None) when the bridge was never started. The
    # concrete type is imported lazily by the exec phase, hence ``Any``.
    _bridge_server: Any = None
    # FAR-1315 (MAJOR 2b): the one-PR guard's INSTALL STATUS as reported by
    # apply_isolation. Pre-bound at function scope so the finally-block
    # settle references it directly (None there means "no live install
    # known"), which keeps a receipt probe from being read as a
    # definitive "confirmed no create".
    _gh_guard_install_status: str | None = None

    # FAR-228 guard A (early skipped-return / fallback): when THIS node has
    # ALREADY delivered (a prior attempt's marker for this node carries
    # delivery_done=True), return the SKIPPED ENVELOPE without provisioning a
    # sandbox. The marker lookup is per-node (run_id + node_id in the
    # attempt_key), so this is safe on multi-node graphs: a sibling node's
    # marker never matches. Nodes without a delivery_sentinel pay ZERO here
    # (no settings read, no DB read). Fail-open in every direction: a settings
    # read error, a DB read error, or a non-matching marker all proceed to
    # provision normally. The run then completes COMPLETE via the normal
    # path (_stream_graph publishes run_completed); the phantom
    # node_attempt_count increment is accepted by design.
    if delivery_sentinel:
        _gate_enabled = True
        try:
            from farna.settings import get_settings

            _gate_enabled = getattr(get_settings(), "idempotency_gate_enabled", True)
        except Exception:
            _log.warning(
                "sandbox_agent.idempotency_gate_killswitch_check_failed",
                extra={"node_id": node_id, "run_id": run_id},
                exc_info=True,
            )
        if _gate_enabled:
            _markers = await _read_run_raw_output_markers_for_gate(
                session_factory,
                run_id=run_id,
                org_id_raw=org_id,
                claim_lease=claim_lease,
                node_id=node_id,
            )
            if _marker_delivery_done_for_node(_markers, run_id, node_id):
                _log.info(
                    "sandbox_agent.idempotency_gate.skipped",
                    extra={"node_id": node_id, "run_id": run_id},
                )
                return _idempotency_gate_skipped_envelope(node_id)

    # The five dispatch-seam helpers used to be defined here as nested async
    # functions closing over these locals. They are hoisted to module level and
    # take this frozen context instead. ``attempt_key`` is not known yet — the
    # fenced acquire below produces it — so the context is rebuilt with
    # ``_dc_replace`` immediately after that acquire, which reproduces the old
    # closure's late binding for the two store helpers.

    # FAR-310 hardening wave 2: the dispatch phases below run as separate
    # coroutines and share this mutable state instead of closing over locals.
    # ``_exec_ctx`` is not known yet — the fenced acquire inside phase A
    # produces it (with ``attempt_key``), which reproduces the former closure's
    # late binding for the two store helpers.
    _state = _SandboxDispatchState(
        exec_ctx=_SandboxExecContext(
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            claim_lease=claim_lease,
            sandbox_timeout=sandbox_timeout,
            provider=_resolved_provider,
        ),
        escalation_exemption=_escalation_exemption,
    )

    try:
        await _sandbox_prepare_dispatch(
            _state,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            agent_id=agent_id,
            session_factory=session_factory,
            workspace_inputs=workspace_inputs,
            resource_limits=resource_limits,
            egress_policy=egress_policy,
            egress_allowlist=egress_allowlist,
            _profile_net_policy=_profile_net_policy,
            _resolved_provider=_resolved_provider,
            sandbox_mode=sandbox_mode,
        )
        _materialised = await _sandbox_provision_and_materialise(
            _state,
            _SandboxMaterialiseRequest(
                node_id=node_id,
                run_id=run_id,
                org_id=org_id,
                session_factory=session_factory,
                config=config,
                node_def=node_def,
                sandbox_mode=sandbox_mode,
                template_id=template_id,
                sandbox_timeout=sandbox_timeout,
                resource_limits=resource_limits,
                context_files=context_files,
                raw_input=raw_input,
                rendered_prompt=rendered_prompt,
                rendered_agent_command=rendered_agent_command,
                _route_provider=_route_provider,
                _route_image_ref=_route_image_ref,
                _resolved_provider=_resolved_provider,
                _pending_workspace_selection=_pending_workspace_selection,
            ),
        )
        _exec_outcome = await _sandbox_apply_policy_and_exec(
            _state,
            _materialised,
            _SandboxApplyPolicyExecRequest(
                node_id=node_id,
                run_id=run_id,
                org_id=org_id,
                pipeline_id=pipeline_id,
                session_factory=session_factory,
                state=state,
                node_def=node_def,
                sandbox_mode=sandbox_mode,
                rendered_agent_command=rendered_agent_command,
                sandbox_timeout=sandbox_timeout,
                start_time=start_time,
                stdout_cap=_stdout_cap,
                stdout_retention_mode=stdout_retention_mode,
                resource_limits=resource_limits,
                read_only=read_only,
                git_credentials=git_credentials,
                single_pr_per_run=single_pr_per_run,
                delivery_sentinel=delivery_sentinel,
                enable_heartbeat=enable_heartbeat,
                watch_log_path=watch_log_path,
                stdout_percentage_delta=stdout_percentage_delta,
                watch_globs=watch_globs,
                wallclock_budget_seconds=wallclock_budget_seconds,
                stall_timeout_override=stall_timeout_override,
                loop_intercept_config=loop_intercept_config,
                drained_chunks=_drained_chunks,
                _resolved_provider=_resolved_provider,
                escalation_exemption=_escalation_exemption,
            ),
        )
        _interpreted = await _sandbox_interpret_result(
            _state,
            _SandboxInterpretRequest(
                cmd_result=_exec_outcome.cmd_result,
                watchdog=_exec_outcome.watchdog,
                node_id=node_id,
                run_id=run_id,
                org_id=org_id,
                session_factory=session_factory,
                sandbox_mode=sandbox_mode,
                sandbox_timeout=sandbox_timeout,
                delivery_sentinel=delivery_sentinel,
                output_schema_json=output_schema_json,
                schema_id=schema_id,
                schema_version=schema_version,
                schema_validator_mode=schema_validator_mode,
                start_time=start_time,
                stdout_cap=_stdout_cap,
                drained_chunks=_drained_chunks,
                _resolved_provider=_resolved_provider,
            ),
        )
        return await _sandbox_finalise_envelope(
            _state,
            _interpreted,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            sandbox_mode=sandbox_mode,
            delivery_sentinel=delivery_sentinel,
            stdout_cap=_stdout_cap,
            _resolved_provider=_resolved_provider,
        )

    except asyncio.CancelledError:
        # FAR-310 (hardening wave 4): the arm's body — one bounded final drain
        # plus the FAR-704 triage marker write — is now
        # ``_retain_cancellation_evidence``. It reads the per-dispatch state
        # from ``_state`` itself, so it observes exactly what the former local
        # refresh left behind; the original cancellation re-raises here, after
        # the evidence is retained and unconditionally.
        await _retain_cancellation_evidence(
            _state,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            delivery_sentinel=delivery_sentinel,
            stdout_cap=_stdout_cap,
            drained_chunks=_drained_chunks,
            _resolved_provider=_resolved_provider,
        )
        raise
    except (SupersededNodeError, EgressTokenMintDeniedError, SandboxNodeFailedError, ScriptModeError):
        # A6: the retryable/superseded node-failure classes propagate to the
        # executor — they must NOT be swallowed into a failed-node output
        # dict (a superseded dispatch must never look like a completed/failed
        # node, and a retryable infra failure must reach the retry path).
        # FAR-296 Phase 2: the TERMINAL ScriptModeError subclasses (post-claim
        # script-mode faults) also propagate so the executor maps them to the
        # never-retryable ``script.*`` codes — never to a silent failed-node
        # output dict that would let the run land 'complete'.
        # KEYS-04: the typed fail-closed broker token-mint denial propagates so
        # the executor maps it to ``egress.broker_token_denied`` — never hides
        # it in a synthetic failed-node envelope (which would surface as
        # ``sandbox.agent_failed``) or misclassifies it as retryable.
        raise
    except AgentBundleGrantError:
        # FAR-3522: bundle/bootstrap failures are typed fail-closed errors;
        # propagate so the executor records their canonical run error code.
        raise
    except LoopEscalationRequiredError as _escalation_required:
        # FAR-1694 S3: the callback server recorded an in-loop escalate
        # verdict. Audit and raise LangGraph interrupt() with the pending
        # context in the payload so the executor stamps it onto the claim in
        # awaiting_human. The finally below still tears down the sandbox/bridge
        # before the interrupt propagates.
        await _suspend_for_escalation(
            state,
            node_id,
            _escalation_required.escalation,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
        )
        # Unreachable in production (interrupt raises); re-raise so a mocked
        # interrupt can never silently fall through to a None node result.
        raise
    except Exception as _exc:
        # FAR-310: refresh this arm's locals from ``_state`` (see the
        # CancelledError arm) so a phase that failed part-way through still
        # contributes its captured evidence to the failure envelope below.
        sandbox = _state.sandbox
        _sandbox_id = _state.sandbox_id
        _dispatch_provider = _state.dispatch_provider
        agent_stdout = _state.agent_stdout
        agent_stderr = _state.agent_stderr
        agent_stdout_raw = _state.agent_stdout_raw
        agent_stderr_raw = _state.agent_stderr_raw
        output_json = _state.output_json
        _stdout_len = _state.stdout_len
        _stderr_len = _state.stderr_len
        _cost_estimate_usd = _state.cost_estimate_usd
        _artifact_writer = _state.artifact_writer
        _streaming_writer_instance = _state.streaming_writer_instance
        attempt_key = _state.attempt_key
        _translated = _translate_provider_dispatch_error(_exc)
        if _translated is not None:
            raise _translated from _exc
        elapsed = time.monotonic() - start_time
        _exc_type = type(_exc).__name__
        # FAR-1050 R4/T9: the dispatch never holds an SDK exception —
        # provider failures arrive as typed ``RuntimeProviderError``
        # members (or a provider-wrapped RuntimeError), so the SDK
        # isinstance probe stays off and the message is the provider's own.
        _exc_msg = _format_sandbox_provider_error(_exc)
        _log.exception(
            "sandbox_agent.execution_failed",
            extra={
                "node_id": node_id,
                "elapsed_ms": int(elapsed * 1000),
                "exc_type": _exc_type,
                "exc_msg": _exc_msg,
            },
        )
        _span = _otel_trace.get_current_span()
        if _span.is_recording():
            _span.add_event(
                "sandbox.agent.output",
                {
                    "stdout": agent_stdout[:_MAX_OTEL_LOG_ATTR],
                    "stderr": agent_stderr[:_MAX_OTEL_LOG_ATTR],
                    "stdout_length": _stdout_len,
                    "stderr_length": _stderr_len,
                    "attempt_key": attempt_key or "",
                },
            )
        _exc_stdout = agent_stdout
        _exc_stderr = agent_stderr
        _exc_output_json = output_json
        # Best-effort sandbox trace on the generic-exception path too — the
        # sandbox may already be dead, in which case the helper returns "".
        # FAR-2977: this is a DIAGNOSTIC fetch, not an enforcement seam — it
        # must degrade an air-gap refusal to "" rather than raise while another
        # exception is being handled (which would mask the original dispatch
        # failure with the refusal). ``_read_diagnostic_log_tail_via_provider``
        # guarantees that; the original exception's error_type/message below
        # are therefore preserved.
        _exc_log_tail = await _provider_seams._read_diagnostic_log_tail_via_provider(_sandbox_id, max_bytes=6000, provider_type=_resolved_provider, borrowed_provider=_dispatch_provider)
        _cost_estimate_usd = _compute_sandbox_cost(elapsed, _exc_output_json)
        # FAR-582: finalize artifacts before returning on exception path.
        await _finalize_artifact_writer(
            _artifact_writer,
            session_factory=session_factory,
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
        )
        # FAR-811: emit the same stdout_artifact pointer on the exception path.
        # The exception may fire before the drain populates agent_stdout_raw,
        # so the pointer is only written when pre-exception stdout was captured
        # AND exceeded the cap. ``agent_stdout_raw`` is pre-bound at function
        # scope (empty string when the drain never ran) and ``_stdout_len`` is
        # pre-bound to 0, so the length check short-circuits on its own.
        _exc_stdout_artifact: dict[str, Any] | None = None
        if _stdout_len > _stdout_cap:
            # FAR-844: prefer the streaming writer's pointer.
            if _streaming_writer_instance is not None and not _streaming_writer_instance.finalized:
                try:
                    _ptr = _streaming_writer_instance.finalize()
                    if _ptr is not None:
                        _exc_stdout_artifact = {
                            "rel_path": _ptr.get("rel_path"),
                            "size_bytes": _ptr.get("size_bytes"),
                            "sha256": _ptr.get("sha256"),
                            "stream": "stdout",
                            "compression": _ptr.get("compression"),
                            "truncated": _streaming_writer_instance.truncated,
                            "redacted": True,
                        }
                except Exception:
                    _log.warning(
                        "sandbox_agent.streaming_writer_finalize_failed",
                        extra={"node_id": node_id, "run_id": run_id},
                    )
            if _exc_stdout_artifact is None:
                _exc_stdout_artifact = _persist_full_stdout_artifact(
                    org_id=org_id,
                    run_id=run_id,
                    node_id=node_id,
                    attempt_key=attempt_key,
                    node_cap=_stdout_cap,
                    redacted_stdout=_redact_raw_output(agent_stdout_raw),
                )
        # FAR-879: stderr parity on the exception path — mirror the stdout
        # artifact logic above. ``agent_stderr_raw`` is pre-bound at function
        # scope and ``_stderr_len`` starts at 0, so the length check alone
        # short-circuits when the drain never ran.
        _exc_stderr_artifact: dict[str, Any] | None = None
        if _stderr_len > _stdout_cap:
            _exc_stderr_artifact = _persist_full_stderr_artifact(
                org_id=org_id,
                run_id=run_id,
                node_id=node_id,
                attempt_key=attempt_key,
                node_cap=_stdout_cap,
                redacted_stderr=_redact_raw_output(agent_stderr_raw),
            )
        return _build_sandbox_node_envelope(
            node_id=node_id,
            output=_SandboxNodeOutput(
                status="failed",
                summary=SANDBOX_AGENT_FAILED_SUMMARY,
                exit_code=-1,
                wall_clock_time_ms=int(elapsed * 1000),
                cost_estimate_usd=_cost_estimate_usd,
                cost_source=_exc_output_json,
                agent_stdout=_exc_stdout,
                agent_stderr=_exc_stderr,
                stdout_length=_stdout_len,
                stderr_length=_stderr_len,
                stdout_truncated=_stdout_len > _stdout_cap,
                stdout_artifact=_exc_stdout_artifact if _exc_stdout_artifact is not None else _UNSET,
                stderr_artifact=_exc_stderr_artifact if _exc_stderr_artifact is not None else _UNSET,
                attempt_key=attempt_key,
                error_type=_exc_type,
                error_message=_exc_msg,
                sandbox_id=_sandbox_id,
                sandbox_log_tail=_exc_log_tail,
                modulo_synthetic_failure=True,
            ),
            # FAR-511: stop hiding error_type/error_message. The node-failure
            # envelope now carries the provider error (e.g. the e2b 400 detail)
            # instead of masking it as a bare "Sandbox agent execution failed".
            exclude_from_output=frozenset(),
            provider=_resolved_provider,
            via_provider=True,
            sandbox_mode=sandbox_mode,
        )
    finally:
        # FAR-310: refresh this finally's locals from ``_state`` so teardown
        # observes every value a phase assigned, whichever path got here.
        sandbox = _state.sandbox
        _sandbox_id = _state.sandbox_id
        _dispatch_provider = _state.dispatch_provider
        dispatch_marker_set = _state.dispatch_marker_set
        _exec_ctx = _state.exec_ctx
        agent_stdout = _state.agent_stdout
        agent_stderr = _state.agent_stderr
        agent_stdout_raw = _state.agent_stdout_raw
        agent_stderr_raw = _state.agent_stderr_raw
        pr_url = _state.pr_url
        output_json = _state.output_json
        _gh_guard_install_status = _state.gh_guard_install_status
        _bridge_server = _state.bridge_server
        _streaming_writer_instance = _state.streaming_writer_instance
        # FAR-1315: settle this node's run-scoped one-PR guard slot. Runs ONLY
        # for flagged nodes (the flag is bound before the try), is exception-
        # safe (never masks teardown), and reads the captured streams /
        # ``pr_url`` / install status from the function-scope pre-binds above
        # DIRECTLY (no ``locals()`` string lookups — see
        # tests/architecture/test_no_locals_lookup.py); an unbound value is
        # simply "" / None and contributes no spend evidence.
        #
        # SPEND EVIDENCE (robust to a truncated drain window, unforgeable by
        # reading the shim): first HARVEST the shim's success RECEIPT from the
        # still-alive sandbox (this runs BEFORE the finally's workspace kill
        # below; a stall path already killed it -> the exec fails -> None),
        # plus a CORROBORATED delivered ``pr_url``; the captured streams
        # (sentinel) only count as a fallback when the receipt is UNKNOWN.
        # A definitive receipt=False (LIVE install + probe ran) ignores both
        # pr_url and the sentinel and RELEASES this node's hold so a later
        # flagged node can still claim; an unbound stream, an unavailable
        # harvest, or an ABSENT/FAILED install simply contributes the weaker
        # evidence (see ``settle_run_pr_guard``).
        #
        # CANCELLATION (re-gate MAJOR 1): the harvest is the first await in
        # this finally, and ``asyncio.CancelledError`` is a BaseException the
        # ``except Exception`` below would not catch — a cancel landing here
        # used to unwind the finally BEFORE the sandbox kill / provider close
        # / marker clear below (leaked sandbox, stale dispatch marker). The
        # bounded harvest therefore catches it, treats the receipt as
        # unknown, and the teardown runs UNCONDITIONALLY; the cancellation is
        # re-raised only once teardown is guaranteed (end of this finally).
        _gh_settle_cancelled: asyncio.CancelledError | None = None
        if single_pr_per_run:
            try:
                from farna.core.pipeline_engine.sandbox_policy import (
                    harvest_gh_pr_claim_bounded,
                    settle_run_pr_guard,
                )

                _claim_receipt: bool | None = None
                if _dispatch_provider is not None and _sandbox_id:

                    async def _claim_receipt_exec(command: list[str]) -> Any:
                        return await _provider_seams._require_dispatch_provider(_dispatch_provider).exec_command(
                            _sandbox_id or "",
                            command,
                            cmd_timeout=15,
                        )

                    try:
                        # Bounded AND cancellation-safe: the probe task is
                        # always awaited-or-cancelled (never left running
                        # against a container this finally is about to kill),
                        # and a cancellation is recorded rather than allowed to
                        # unwind past the teardown below.
                        _claim_receipt = await harvest_gh_pr_claim_bounded(
                            _claim_receipt_exec,
                            run_scope=run_id,
                        )
                    # Cancellation is RECORDED, not re-raised here: the dispatch
                    # re-raises it only after the sandbox kill / provider close /
                    # marker clear below run (see FAR-1315 re-gate MAJOR 1).
                    except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                        _claim_receipt = None
                        _gh_settle_cancelled = _cancel_exc
                    except Exception:
                        _claim_receipt = None
                _output_json = output_json
                settle_run_pr_guard(
                    run_id,
                    node_id,
                    agent_stdout_raw,
                    agent_stderr_raw,
                    "".join(_drained_chunks) if _drained_chunks else None,
                    agent_stdout,
                    agent_stderr,
                    pr_url=pr_url or (_output_json.get("pr_url") if isinstance(_output_json, dict) else None),
                    claim_receipt=_claim_receipt,
                    # FAR-1315 (MAJOR 2b): only a LIVE install makes a
                    # definitive receipt=False mean "confirmed no create".
                    guard_install_status=_gh_guard_install_status,
                )
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                # Defence in depth: settle itself is synchronous, but never
                # let a cancellation skip the teardown below either.
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.debug("sandbox_agent.gh_guard_settle_failed", exc_info=True)
        # FAR-211: stop the loop-interception callback server. Best-effort
        # (shielded + bounded) — a teardown failure must not mask the
        # sandbox kill or the marker clear below.
        if _bridge_server is not None:
            try:
                await asyncio.wait_for(
                    asyncio.shield(_bridge_server.close()),
                    timeout=_OUTPUT_READ_TIMEOUT,
                )
            # Same cancellation discipline as the receipt harvest above: a
            # cancel landing here is RECORDED (first one wins) and the
            # remaining teardown still runs; it is re-raised at the end.
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.exception(
                    "sandbox_agent.loop_intercept_teardown_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        # FAR-844: clean up the streaming writer if it was never finalized
        # (e.g. on exception or cancellation). Best-effort removal of the
        # orphaned raw .tmp file.
        if _streaming_writer_instance is not None and not _streaming_writer_instance.finalized:
            try:
                _streaming_writer_instance.cleanup()
            except Exception:
                _log.debug(
                    "sandbox_agent.streaming_writer_cleanup_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        if sandbox is not None:
            try:
                # FAR-1050 R6: ``sandbox`` is only ever created as a
                # ``_ProviderMediatedHandle`` (the direct E2B path was retired),
                # so the dispatch provider and its by-ref id are always present
                # here; the former ``sandbox.kill`` fallback branch was
                # unreachable dead code and is gone. Teardown-of-record is the
                # ABC by-ref primitive — idempotent, and it works from the
                # persisted ``runs.sandbox_id`` alone (ADR 040's stated
                # reclamation use), so the sandbox dies even if the in-process
                # handle map is gone. The budget/stall kills above use
                # ``destroy_workspace`` on the live handle.
                await asyncio.wait_for(
                    asyncio.shield(
                        _provider_seams._require_dispatch_provider(_dispatch_provider).destroy_workspace_by_ref(sandbox.sandbox_id),
                    ),
                    timeout=_OUTPUT_READ_TIMEOUT,
                )
            # As above: record a cancellation (first one wins) rather than
            # unwinding — the provider close and the marker clear still follow.
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.exception(
                    "sandbox_agent.kill_failed",
                    extra={"node_id": node_id},
                )
        if _dispatch_provider is not None:
            # FAR-1050 R4: dispose the per-dispatch provider exactly as the
            # Docker route disposes its per-dispatch hub — bounded,
            # best-effort, and after the kill so ``close()`` normally finds an
            # empty workspace map (no second API round trip).
            try:
                await asyncio.wait_for(_dispatch_provider.close(), timeout=_OUTPUT_READ_TIMEOUT)
            # A cancel here must not skip the route-hub close / marker clear.
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.exception(
                    "sandbox_agent.dispatch_provider_close_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        if _route_hub is not None:
            # FAR-1051: dispose the ROUTE's hub (its registrations beyond the
            # provider used above hold no client until used, so this is the
            # ADR 029 bookkeeping pass — and a second, idempotent close() of
            # the provider itself, which only tears down state it still
            # tracks). Bounded + best-effort, same contract as above.
            try:
                await asyncio.wait_for(_route_hub.aclose(), timeout=_ROUTE_HUB_CLOSE_TIMEOUT)
            # A cancel here must not skip the marker clear below.
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.exception(
                    "sandbox_agent.route_hub_aclose_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        # Fenced dispatch-marker clear (3.11): runs in a finally REGARDLESS
        # of whether ``sandbox`` was assigned (covers the cancel-during-create
        # leak). Only clears when the claim token still matches — a
        # superseded original must not clear the successor's marker.
        if dispatch_marker_set:
            try:
                await _exec_clear_dispatch_marker(_exec_ctx)
            except asyncio.CancelledError as _cancel_exc:  # NOSONAR S7497
                if _gh_settle_cancelled is None:
                    _gh_settle_cancelled = _cancel_exc
            except Exception:
                _log.exception(
                    "sandbox_agent.dispatch_marker_clear_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        # FAR-1315 (re-gate MAJOR 1): every teardown step above has now run —
        # deliver the FIRST cancellation that landed during the receipt harvest
        # or any teardown step, so the caller still sees a cancelled task rather
        # than a swallowed one.
        if _gh_settle_cancelled is not None:
            raise _gh_settle_cancelled


_CANCEL_TRIAGE_ATTEMPT_KEY_PREFIX = "cancel-triage:"

_CANCEL_TRIAGE_SUFFIX_FALLBACK = "fallback"


def _cancel_triage_attempt_key(run_id: str, node_id: str, attempt_key: str | None) -> str:
    """The dedicated retention-store key for a cancellation-triage marker.

    See the block comment above: unparseable by the marker grammar (so the row
    lands on the ``__unknown__`` bookkeeping sentinel) and unique per
    ``(node, attempt)`` so two cancelled nodes never share a key.

    FAR-2084: the attempt suffix is read through the ONE shared parser
    (``run_node_outputs.marker_attempt_suffix``), never an inline ``rsplit``, so
    every attempt-identity shape the writer produces (numeric claim count, the
    fail-open hex / ``claim-unknown`` suffixes, ``fallback``, the ``agent`` /
    ``connector`` slots) carries through unchanged. A caller key that is not
    attempt-scoped at all (empty or missing the ``:node:`` segment) is NOT this
    attempt's identity and falls back to the same deterministic suffix the
    raw-output retention writer uses.
    """
    from farna.db.crud.run_node_outputs import marker_attempt_suffix

    suffix = marker_attempt_suffix(attempt_key) if attempt_key else None
    if not suffix:
        suffix = _CANCEL_TRIAGE_SUFFIX_FALLBACK
    return f"{_CANCEL_TRIAGE_ATTEMPT_KEY_PREFIX}{run_id}:{node_id}:{suffix}"


async def _sandbox_cancel_retention_persist(
    *,
    session_factory: Callable[..., Any] | None,
    run_id: str,
    org_id: str,
    node_id: str,
    attempt_key: str | None,
    marker: dict[str, Any],
) -> None:
    """Best-effort persist of a cancellation-retention marker (see FAR-228).

    Runs inside a caught ``asyncio.CancelledError``. Shield + uncancel: awaiting
    a DB write inside a caught CancelledError must not be re-cancelled or
    mis-attributed to the persist's own timeout bookkeeping. Bounded and
    fail-open — the caller's re-raise must not be delayed.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    # nosemgrep: create-task-without-guard — this helper is an `async def`, so a
    # running event loop always exists; the rule's own `async def` exclusion
    # applies. CI's --baseline-commit mode flags it only because this helper is
    # new on this branch.
    _persist_task = asyncio.create_task(  # nosemgrep: create-task-without-guard
        _persist_raw_output_marker(
            session_factory,
            run_id=run_id,
            org_id_raw=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
            marker=marker,
        )
    )
    await asyncio.wait_for(
        asyncio.shield(_persist_task),
        timeout=_IDEMPOTENCY_GATE_CANCEL_PERSIST_TIMEOUT,
    )
    _uncancel_current_task()


def _coerce_stdout_percentage_delta(raw: Any) -> float | None:
    """Coerce a node's ``stdout_percentage_delta`` to a (0, 1] fraction or None."""
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if 0.0 < value <= 1.0 else None


_STDOUT_RETENTION_MODES = ("tail", "full")


def _coerce_stdout_retention_mode(raw: Any) -> str:
    """Coerce a node's ``stdout_retention_mode`` to ``"tail"`` | ``"full"``.

    Anything other than the two recognised modes falls back to the legacy
    ``"tail"`` behaviour (512KB cap) so a smuggled value can never silently
    raise the retention cap (see FAR-792).
    """
    return raw if raw in _STDOUT_RETENTION_MODES else "tail"


def _coerce_stdout_max_bytes(raw: Any) -> int | None:
    """Coerce a node's ``stdout_max_bytes`` to a positive int or None.

    Non-positive, non-integral, non-finite and boolean values are rejected
    (None) so only a genuine positive byte count can raise the retention cap.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not value.is_integer() or value <= 0 or value == float("inf"):
        return None
    return int(value)


def _coerce_org_stdout_ceiling(raw: Any) -> int | None:
    """Coerce the org-level stdout retention ceiling (see FAR-811) to a positive int or None.

    Stricter than ``_coerce_stdout_max_bytes``: only genuine scalar DB values
    (int/float/str) are accepted. Non-scalar values - including the
    bare ``MagicMock`` results unit-test ``_FakeSession`` fakes return for
    un-routed queries - reject to ``None``, so a mock artifact can never clamp
    real nodes to a bogus 1-byte ceiling. ``bool``, non-positive, non-integral
    and non-finite values are rejected too (a ceiling can only ever be a
    positive whole byte count).
    """
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not value.is_integer() or value <= 0 or value == float("inf"):
        return None
    return int(value)


def _resolve_stdout_cap(
    stdout_retention_mode: str,
    stdout_max_bytes: int | None,
    org_ceiling: int | None = None,
) -> int:
    """Resolve the effective stdout/stderr retention cap for a run (see FAR-792).

    ``"tail"`` keeps the legacy bounded 512KB artifact cap
    (``_MAX_ARTIFACT_LOG``). ``"full"`` retains up to ``stdout_max_bytes`` when
    set, defaulting to ``_FULL_MODE_DEFAULT_MAX_BYTES`` when absent.

    ``org_ceiling`` (see FAR-811) is the org-level hard ceiling from
    ``system_config.sandbox_stdout_retention_max_bytes``; the resolved cap is
    clamped to it when set, so a node can never request an unbounded cap.
    """
    if stdout_retention_mode != "full":
        resolved = _MAX_ARTIFACT_LOG
    elif stdout_max_bytes is not None:
        resolved = stdout_max_bytes
    else:
        resolved = _FULL_MODE_DEFAULT_MAX_BYTES
    if org_ceiling is not None:
        resolved = min(resolved, org_ceiling)
    return resolved


async def _resolve_effective_stdout_cap(
    *,
    session_factory: Callable[..., Any] | None,
    node_id: str,
    stdout_retention_mode: str,
    stdout_max_bytes: int | None,
) -> int:
    """Resolve the node's retention cap, logging when the org ceiling clamps it."""
    org_stdout_ceiling = await _read_org_stdout_retention_ceiling(session_factory)
    unclamped = _resolve_stdout_cap(stdout_retention_mode, stdout_max_bytes)
    effective = _resolve_stdout_cap(stdout_retention_mode, stdout_max_bytes, org_ceiling=org_stdout_ceiling)
    if org_stdout_ceiling is not None and effective < unclamped:
        _log.warning(
            "sandbox_agent.stdout_cap_clamped_by_org_ceiling",
            extra={
                "node_id": node_id,
                "cap_without_ceiling": unclamped,
                "org_ceiling": org_stdout_ceiling,
                "effective_cap": effective,
            },
        )
    return effective


async def _read_org_stdout_retention_ceiling(
    session_factory: Callable[..., Any] | None,
) -> int | None:
    """Read the org-level sandbox stdout retention ceiling (see FAR-811).

    Returns the integer ceiling stored under ``system_config`` key
    ``sandbox_stdout_retention_max_bytes``, or ``None`` when unset.  A missing
    ``session_factory`` or a failed read is a fail-open no-op (``None``) — the
    node's own cap still applies and a transient system_config hiccup must never
    block sandbox dispatch.
    """
    if session_factory is None:
        return None
    from farna.core.cost_controller.system_config import read_system_config

    try:
        async with session_factory() as session, session.begin():
            raw = await asyncio.wait_for(
                read_system_config(session, _ORG_SANDBOX_STDOUT_RETENTION_MAX_BYTES),
                timeout=_RAW_OUTPUT_MARKER_PERSIST_TIMEOUT,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.org_stdout_ceiling_read_failed",
            extra={"key": _ORG_SANDBOX_STDOUT_RETENTION_MAX_BYTES},
        )
        return None
    return _coerce_org_stdout_ceiling(raw)


def _filter_watch_globs(raw: Any) -> list[str]:
    """Filter a node's ``watch_globs`` to non-empty string entries."""
    if not isinstance(raw, (list, tuple)):
        return []
    return [g for g in raw if isinstance(g, str) and g]


def _resolve_stdout_retention(
    node_def: dict[str, Any],
    pipeline_stdout_retention_config: dict[str, Any] | None,
) -> tuple[str, int | None]:
    """Resolve ``(stdout_retention_mode, stdout_max_bytes)`` (see FAR-792 / FAR-811).

    Precedence: an explicit node mode wins on BOTH fields; a node that set only
    ``stdout_max_bytes`` keeps its explicit max_bytes while the mode inherits
    the pipeline default (or legacy ``"tail"``); with neither set the node
    inherits both pipeline-default fields, else the legacy ``"tail"`` default.
    """
    node_raw_mode = node_def.get("stdout_retention_mode")
    node_raw_max_bytes = node_def.get("stdout_max_bytes")
    if node_raw_mode is not None:
        return _coerce_stdout_retention_mode(node_raw_mode), _coerce_stdout_max_bytes(node_raw_max_bytes)
    if node_raw_max_bytes is not None:
        inherited_mode = _coerce_stdout_retention_mode(pipeline_stdout_retention_config.get("mode")) if pipeline_stdout_retention_config is not None else "tail"
        return inherited_mode, _coerce_stdout_max_bytes(node_raw_max_bytes)
    if pipeline_stdout_retention_config is not None:
        return (
            _coerce_stdout_retention_mode(pipeline_stdout_retention_config.get("mode")),
            _coerce_stdout_max_bytes(pipeline_stdout_retention_config.get("max_bytes")),
        )
    return "tail", None


def _parse_loop_intercept_config(node_def: dict[str, Any], node_id: str) -> LoopInterceptConfig | None:
    """Parse the node's ``loop_intercept`` config, or ``None`` when absent.

    A malformed config is a programming error (graph validation already
    rejects it at save-time) — fail the node construction with a named error,
    never silently disable a declared control.
    """
    from farna.core.guardrails.loop_intercept import (
        LoopInterceptConfigError,
        parse_loop_intercept_config,
    )

    loop_intercept_raw = node_def.get("loop_intercept")
    if not loop_intercept_raw:
        return None
    try:
        return parse_loop_intercept_config(loop_intercept_raw)
    except LoopInterceptConfigError as exc:
        raise ValueError(f"sandbox_agent node '{node_id}' has malformed loop_intercept config: {exc}") from exc


def _build_sandbox_node_config(
    node_def: dict[str, Any],
    *,
    session_factory: Callable[..., Any] | None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
) -> _SandboxNodeConfig:
    """Read + validate a sandbox_agent node's config from ``node_def``.

    The single source for the ``node_def`` -> ``_SandboxNodeConfig`` mapping
    used by ``make_sandbox_agent_fn``. All the defensive reads (validated
    scopes, float coercion, glob-list filtering) live here so the factory stays
    a thin wrapper around the immutable config.
    """
    node_id: str = str(node_def["id"])
    sandbox_mode, agent_command, _sandbox_mode_config = _validate_sandbox_mode_config(node_def)
    agent_prompt_template: str = str(_sandbox_mode_config.get("agent_prompt") or "")  # nosemgrep: agent-prompt-empty-default - false positive: llm mode validates a non-empty agent_prompt (sandbox_mode.py); script mode never renders it
    template_id: str = node_def.get("template_id", "opencode")
    # FAR-296 Phase 3: egress control + resource-limit config surface. The
    # shared validators (sandbox_mode) have already rejected any unknown
    # egress_policy / resource_limits keys at save-time AND here at run-time.
    egress_policy: str | None = node_def.get("egress_policy")
    egress_allowlist: list[dict[str, Any]] | None = node_def.get("egress_allowlist")
    resource_limits: dict[str, Any] | None = node_def.get("resource_limits")
    # FAR-212 PR B: read-only-workspace + git-credential scope surface. The
    # shared validators (sandbox_mode) have already rejected any invalid
    # read_only / git_credentials keys at save-time (Pydantic, GraphValidator,
    # MCP) AND here at run-time; the values are read defensively so a smuggled
    # raw-import value can never trigger a policy step that does not match what
    # the capability derivation certified (read_only is only enforced when it is
    # the genuine boolean True; git_credentials only when it is a recognised
    # scope).
    read_only: bool = node_def.get("read_only") is True
    git_credentials: str | None = node_def.get("git_credentials")
    git_credentials = git_credentials if git_credentials in ("scoped", "unscoped", "none") else None
    # FAR-296 Phase 4a: wall-clock spend budget (seconds). When set, the sandbox
    # is killed once the wall-clock elapsed time exceeds this budget — a tighter
    # spend bound than the node timeout. Validated (positive int) at save-time
    # and here; a None value disables the wall-clock killer.
    wallclock_budget_seconds: int | None = node_def.get("wallclock_budget_seconds")
    # FAR-296 Phase 3: script mode that REQUIRES enforcement (egress denial,
    # resource limits, read-only workspace, or git-credential scope) requires a
    # REMOTE E2B provider (the E2B API key) because local providers have no
    # egress/resource/enforcement point — deny_all / selected (allowlist) /
    # resource_limits / read_only / git-credential scoping would silently no-op.
    # Fail closed ONLY when enforcement is actually requested; a plain script-mode
    # node with no enforcement config runs fine on any provider (there is nothing
    # to enforce). This keeps the refusal scoped to exactly the security concern
    # it guards.
    if _script_enforcement_requires_remote(
        sandbox_mode=sandbox_mode,
        egress_policy=egress_policy,
        resource_limits=resource_limits,
        read_only=read_only,
        git_credentials=git_credentials,
    ) and not (_resolved_e2b_key_for_enforcement()):
        raise ValueError(
            f"sandbox_agent node '{node_id}' mode='script' requests egress/resource/"
            "sandbox-policy enforcement (egress_policy='deny_all'/'selected', resource_limits, "
            "read_only, or git_credentials scoped/none) which requires a "
            "remote E2B provider (set FARNA_CONTROL_E2B_API_KEY or E2B_API_KEY) — local "
            "providers have no egress, resource-limit, or sandbox-policy enforcement point for script mode"
        )
    output_schema_json: dict[str, Any] | None = node_def.get("output_schema_json")
    input_schema_json: dict[str, Any] | None = node_def.get("input_schema_json")
    sandbox_timeout: int = node_def.get("timeout_seconds", 1200)
    stall_timeout_override: Any = node_def.get("stall_timeout_seconds")
    context_files: dict[str, str] = node_def.get("context_files") or {}

    # FAR-306: opt-in stall detectors layered on the default heartbeat. Each
    # detector is a separate liveness channel; the idle watchdog fires only when
    # ALL *enabled* channels are silent for stall_timeout_seconds. Defaults keep
    # the heartbeat ON and every opt-in detector OFF. FAR-1088: probe-success
    # liveness moved off `heartbeat` onto its own `connection` channel (which
    # counts only until the run's first real output), so output silence is a
    # genuine stall signal again.
    enable_heartbeat: bool = node_def.get("enable_heartbeat", True) is not False
    watch_log_path: str | None = node_def.get("watch_log_path")
    watch_log_path = watch_log_path if isinstance(watch_log_path, str) and watch_log_path else None
    stdout_percentage_delta: float | None = _coerce_stdout_percentage_delta(node_def.get("stdout_percentage_delta"))
    watch_globs: list[str] = _filter_watch_globs(node_def.get("watch_globs"))
    # FAR-792: per-node stdout/stderr retention. ``stdout_retention_mode`` is
    # "tail" (legacy 512KB cap) by default; "full" raises the cap to
    # ``stdout_max_bytes`` (or the 5MB default). Coercers fall back silently to
    # the safe legacy defaults on any malformed value.
    # FAR-811: pipeline-level default (node > pipeline > org ceiling).  When the
    # node did NOT explicitly set stdout_retention_mode (raw key absent from
    # node_def), the pipeline default's mode/max_bytes are inherited.  Node-
    # explicit settings always win — including a node that sets ONLY
    # stdout_max_bytes without stdout_retention_mode: its explicit max_bytes must
    # win, while the mode is inherited from the pipeline default (or the legacy
    # "tail" default when there is no pipeline default).
    stdout_retention_mode, stdout_max_bytes = _resolve_stdout_retention(node_def, pipeline_stdout_retention_config)
    # FAR-228: the opt-in delivery sentinel (full-line marker in sandbox output
    # that proves the side effect — e.g. an email — was sent). The idempotency
    # gate keys its marker lookup per node (run_id + node_id), so any graph
    # shape can carry a sentinel node.
    delivery_sentinel: str | None = node_def.get("delivery_sentinel")
    delivery_sentinel = delivery_sentinel if isinstance(delivery_sentinel, str) and delivery_sentinel else None

    # FAR-1273: the explicit one-PR-per-run guard flag. Strict ``is True`` so a
    # malformed import value (e.g. the string "true") never arms an
    # enforcement-adjacent guard — the Pydantic model already validates the
    # type on the write path; this is the run-time belt-and-braces.
    single_pr_per_run: bool = node_def.get("single_pr_per_run") is True

    # FAR-211: agent-loop interior tool-call interception (ADR 044 amendment).
    # When the node carries a ``loop_intercept`` config, a Modulo-hosted bridge
    # runs INSIDE the sandbox alongside the agent: tool calls are reported to
    # the Modulo side BEFORE execution and tool results BEFORE they re-enter
    # the model context, evaluated against the SAME bound guardrails as the T1
    # ingestion edge. A malformed config is a programming error (graph
    # validation already rejects it at save-time) — fail the node construction,
    # never silently disable a declared control.
    loop_intercept_config: LoopInterceptConfig | None = _parse_loop_intercept_config(node_def, node_id)

    # FIX E: schema_validator_mode — env-var seed removed; the async caller
    # (_sandbox_agent_impl) resolves the authoritative value via
    # _resolve_schema_validator_mode() so a DB-stored runtime value always wins.
    # Default "lenient" is set in the _SandboxNodeConfig dataclass.

    # Schema identifier and version for logging/repair
    _schema_id = node_def.get("output_schema_id", "unknown")
    _schema_version = node_def.get("output_schema_version", 0)

    return _SandboxNodeConfig(
        node_id=node_id,
        node_def=node_def,
        sandbox_mode=sandbox_mode,
        agent_command=agent_command,
        agent_prompt_template=agent_prompt_template,
        template_id=template_id,
        egress_policy=egress_policy,
        egress_allowlist=egress_allowlist,
        resource_limits=resource_limits,
        read_only=read_only,
        git_credentials=git_credentials,
        wallclock_budget_seconds=wallclock_budget_seconds,
        output_schema_json=output_schema_json,
        input_schema_json=input_schema_json,
        sandbox_timeout=sandbox_timeout,
        stall_timeout_override=stall_timeout_override,
        context_files=context_files,
        enable_heartbeat=enable_heartbeat,
        watch_log_path=watch_log_path,
        stdout_percentage_delta=stdout_percentage_delta,
        watch_globs=watch_globs,
        stdout_retention_mode=stdout_retention_mode,
        stdout_max_bytes=stdout_max_bytes,
        pipeline_stdout_retention_config=pipeline_stdout_retention_config,
        delivery_sentinel=delivery_sentinel,
        single_pr_per_run=single_pr_per_run,
        loop_intercept_config=loop_intercept_config,
        session_factory=session_factory,
        workspace_inputs=node_def.get("workspace_inputs") or [],
        schema_id=_schema_id,
        schema_version=_schema_version,
    )


def make_sandbox_agent_fn(
    node_def: dict[str, Any],
    *,
    timeout: float | None = None,
    session_factory: Callable[..., Any] | None = None,
    pipeline_stdout_retention_config: dict[str, Any] | None = None,
) -> Any:
    """Return a decorated async node function that dispatches work to an external
    agent runtime in an E2B sandbox.

    The node_def must have:
      - mode: "llm" | "script" —  (default "llm"). llm mode dispatches an LLM
        agent; script mode runs a verbatim script.
      - agent_prompt: str —  REQUIRED in llm mode: Jinja2 template rendered
        against state (never required in script mode).
      - template_id: str —  E2B sandbox template ID (default "opencode")
      - agent_command: str —  REQUIRED in llm mode: command to run inside the
        sandbox (no default — a sandbox agent cannot run without an explicit
        command). Belongs to llm mode; mutually exclusive with script_command.
      - script_command: str —  REQUIRED in script mode: command to run VERBATIM
        inside the sandbox (no Jinja render). Mutually exclusive with
        agent_command / agent_commands.
      - output_schema_json: dict | None —  optional output schema validation
      - timeout_seconds: int —  max wall-clock time (default 1200)
      - stall_timeout_seconds: float —  max seconds of agent output silence
        before the idle watchdog treats the command as stalled (default 600;
        FAR-1088 — the connection-liveness fallback only extends a node that
        has produced no output at all, see _StallDetector)
      - context_files: dict[str, str] —  optional files to write into the sandbox
        keyed by path
      - loop_intercept: dict | None —  optional agent-loop interior tool-call
        interception config (see FAR-211 / ADR 044 amendment). When enabled AND the
        pipeline has bound guardrails, a Modulo-hosted bridge runs inside the
        sandbox: tool calls are evaluated against the SAME bound guardrails as
        the T1 ingestion edge before execution and before results re-enter the
        model context, under a per-call latency budget (fail-open with audit,
        never wedges the loop). Best-effort: a bridge setup failure disables it
        for that node but never blocks the dispatch.

    The node creates an E2B sandbox. In llm mode it writes the rendered prompt +
    context files and runs the external agent; in script mode it writes the full
    run input to /home/user/input.json (no 10KB truncation) and runs the script
    verbatim. Structured output is read from /home/user/output.json and the
    sandbox is torn down. Wall-clock time and exit code are captured natively —
    even on failure. Script mode does NOT run the LLM envelope field extraction
    (summary/changed_files/pr_url/status/outcome) — the raw parsed output is the
    node output.

    env_vars values may reference secrets with ``{{ secrets.KEY }}``. These are
    resolved at run time from the org vault (when a ``session_factory`` is
    provided), so secret rotation takes effect on the next run and secrets
    never enter the compiled graph. There is NO process-environment fallback
    (anti-exfiltration). An unresolved reference is OMITTED from the sandbox
    envs with a warning (see FAR-480) — never resolved to an empty string, which
    would clobber the system-injected default (e.g. the host GITHUB_TOKEN) and
    silently break the sandbox credential.
    """
    config = _build_sandbox_node_config(
        node_def,
        session_factory=session_factory,
        pipeline_stdout_retention_config=pipeline_stdout_retention_config,
    )
    node_id = config.node_id
    sandbox_timeout = config.sandbox_timeout

    @cancellable_node(
        timeout=(timeout or sandbox_timeout) + _OUTPUT_READ_TIMEOUT + _DECORATOR_GRACE,
        role="sandbox_agent",
    )
    async def _sandbox_agent(state: dict[str, Any]) -> dict[str, Any]:
        # FAR-764: registry execution gate — registry-sourced sandbox agents
        # that have not been granted are blocked from executing.
        agent_id_raw = node_def.get("agent_id")
        gated = state.get("_registry_gated_agents") or set()
        # Compare the canonicalised UUID form, not the raw snapshot string — a
        # non-canonical rendering (uppercase / brace / no-dash) of the same agent
        # id would otherwise slip past the gate and fail it open.
        agent_id = _parse_uuid_opt(agent_id_raw)
        if agent_id is not None and str(agent_id) in gated:
            return {
                "artifacts": [
                    {
                        "node_id": node_id,
                        "status": "blocked",
                        "reason": "registry_sourced_not_granted",
                    }
                ]
            }
        result = await _sandbox_agent_impl(state, config=config)
        return _clear_consumed_escalation_decision(result, state)

    _sandbox_agent.__name__ = f"sandbox_agent_{node_id}"
    return _sandbox_agent
