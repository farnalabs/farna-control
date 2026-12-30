"""Agent-loop interior tool-call interception (FAR-211 T3, first slice).

The sandbox agent loop is the highest-risk unguarded surface: for
``sandbox_agent`` nodes, the internal LLM loop (tool results re-injected into
the model mid-loop) sits between the ingestion-edge guardrail (T1,
run-creation) and any output gate. The sandbox is Modulo-hosted, so it is NOT
"unmediated external runtime" — it is a covered boundary with no guardrail.
This module adds a Modulo-hosted tool_call-dispatch interception bridge INSIDE
the sandbox agent loop:

  * each tool invocation is reported to the Modulo side BEFORE execution
    (the sandbox-side bridge client POSTs ``{tool_name, args, direction,
    runtime}`` to a local callback server the Modulo sandbox-agent process
    hosts);
  * each tool result is reported BEFORE it re-enters the model context
    (``direction="after"`` with ``result_summary``).

The bridge REUSES the T1 guardrail rows + engine — detection is never
reimplemented. Action semantics:

  block  -> the tool call is NOT executed (``before`` direction; the bridge
            client refuses it). For an ALREADY-executed tool result (``after``
            direction) a block cannot un-execute the call — it is recorded.
            Interception is preventive, not compensating (compensation is
            FAR-213).
  warn   -> the call proceeds; the violation is recorded (audit only).
  redact -> the payload is masked BEFORE the tool executes (``before``) or the
            result summary is masked before it re-enters the model context
            (``after``).
  escalate -> the tool call is REFUSED and the loop stops for a human decision
            (FAR-1694, ``before`` direction only). On the ``after`` direction
            the call already ran, so an ``escalate`` verdict is downgraded to
            ``warn`` + the normal audit record (FAR-1694 D2). The host records
            the refusal on ``LoopInterceptCallbackServer`` — that host-side
            record is the authenticated suspension signal the node acts on;
            the sandbox stdout marker is evidence only.
  pass   -> no bound guardrail fired, or the tool is not in the intercepted
            pattern set (read-only/local-only calls pass through).

Per-call latency budget: the evaluation runs under ``asyncio.wait_for`` with
``latency_budget_ms``. On timeout or bridge error the call is ALLOWED
(best-effort fail-open WITH a log + audit) — the interior interception must
never wedge the agent loop. The callback NEVER waits for a human: an
``escalate`` returns immediately and the node suspends via ``interrupt()``
(FAR-1694 S3), so the 1 s fail-open budget is never breached.

Approved escalations (FAR-1694 S4): a human approval grants a one-shot
capability exemption for the run — keyed to the approved ``review_id``, the
guardrail name, the tool name and the run id (the args hash is recorded for
evidence, never required to match). The resumed node injects the exemption
into its callback server; a matching ``escalate`` guardrail passes instead of
suspending again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from farna.core.audit_logger.labels import SYSTEM_ACTOR
from farna.core.check_engine import CheckDefinition, CheckEngine, CheckResult
from farna.core.guardrails import (
    GuardrailAction,
    GuardrailBlockedError,
    GuardrailEventOutcome,
    GuardrailSummary,
    _detect_one,
    _interpret_violation,
    _mechanism_fail_result,
    _out_of_scope_result,
    _resolve_action,
    _resolve_detection,
    apply_redaction_masks,
    build_guardrail_summary,
    loop_selector_error,
    resolve_guardrail_timeout,
)
from farna.core.guardrails.action_descriptor import (
    SEAM_LOOP,
    ActionDescriptor,
    build_action_descriptor,
    descriptor_evaluation_payload,
    descriptor_variants,
)
from farna.core.guardrails.output_intercept import filter_loop_interception_definitions, is_loop_interception

# The sandbox-side bridge client owns the protocol constants (it is the file
# written into the sandbox and therefore cannot import from Modulo). The host
# imports them so the marker string and the escalation exit code have a single
# definition on both sides of the bridge (FAR-1694 S2).
from farna.core.guardrails.sandbox_bridge import (
    ESCALATED_EXIT_CODE,
    ESCALATED_MARKER,
)

BRIDGE_ESCALATED_MARKER = ESCALATED_MARKER
BRIDGE_ESCALATED_EXIT_CODE = ESCALATED_EXIT_CODE

_log = logging.getLogger(__name__)

# Default per-call latency budget for the interception round-trip (milliseconds).
# A slow bridge never blocks the agent — on timeout the call is ALLOWED with a
# log + audit (best-effort fail-open).
DEFAULT_LOOP_INTERCEPT_LATENCY_BUDGET_MS = 250
DEFAULT_LOOP_RUNTIME = "opencode@unknown"

# Cap on the serialised tool-args payload handed to the guardrail engine. The
# cap is a DoS-amplification guard (regex/json_schema detection over bounded
# input); over-cap args are truncated with a marker. The tool call itself is
# NEVER refused because of size.
MAX_LOOP_INTERCEPT_ARGS_BYTES = 100_000

# The evaluation is a server-side round-trip; give the handler a little grace
# beyond the latency budget for audit persistence before it returns a pass
# decision to the sandbox bridge.
_CALLBACK_HANDLER_GRACE_SECONDS = 10.0


class LoopInterceptConfigError(ValueError):
    """Raised when a ``loop_intercept`` node config is malformed."""


class LoopInterceptConfig(BaseModel):
    """The ``loop_intercept`` config on a ``sandbox_agent`` node (config_json).

    ``intercept_tool_results`` enables the ``after`` (tool-result)
    interception. ``block_on_guardrail`` makes a ``block``-action guardrail
    REFUSE the tool call on the ``before`` direction; when False a block is
    recorded as a warn (never refuse). ``runtime`` names the agent runtime and
    version (``opencode@<version>``) whose adapter classifies the action
    descriptor. Guardrail scope lives on the guardrail row
    (``interception_point: "loop"`` plus an optional
    ``selector: {kind, tool}``), never on the node config.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    latency_budget_ms: int = Field(default=DEFAULT_LOOP_INTERCEPT_LATENCY_BUDGET_MS, ge=1, le=5000)
    intercept_tool_results: bool = True
    block_on_guardrail: bool = True
    runtime: str = Field(default=DEFAULT_LOOP_RUNTIME, min_length=1)


def parse_loop_intercept_config(raw: Any) -> LoopInterceptConfig:
    """Parse + validate a ``loop_intercept`` node config.

    Raises :class:`LoopInterceptConfigError` on a malformed config. ``None`` /
    absent config (the default) is NOT an error — the caller checks for
    presence before calling this.
    """
    try:
        return LoopInterceptConfig.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(str(x) for x in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise LoopInterceptConfigError(f"malformed loop_intercept config: {details}") from exc


def validate_loop_intercept_config_errors(raw: Any) -> list[str]:
    """Return a list of config-shape error strings (empty when valid).

    Used by the graph validator to surface loop_intercept problems at
    save-time without raising.
    """
    try:
        LoopInterceptConfig.model_validate(raw)
    except ValidationError as exc:
        return [f"{'.'.join(str(x) for x in e['loc'])}: {e['msg']}" for e in exc.errors()]
    return []


@dataclass(frozen=True)
class GuardrailOutcomeRecord:
    check_id: uuid.UUID
    name: str
    outcome: GuardrailEventOutcome


@dataclass(frozen=True)
class LoopInterceptOutcome:
    """Decision for one intercepted tool-call/result event.

    ``action`` is ``pass`` | ``block`` | ``warn`` | ``redact`` | ``escalate``.
    ``blocked`` is
    True only when the bridge client must REFUSE the call (a ``before`` block
    with ``block_on_guardrail``, or an ``escalate`` on the ``before``
    direction) — an ``after`` block is recorded but cannot refuse an
    already-executed call. ``masked_args`` carries the post-redaction args
    when ``action == "redact"``. ``bridge_failed`` is True when the evaluation
    itself failed (timeout / mechanism error) and the call was ALLOWED
    (fail-open with audit). An ``escalate`` outcome only ever occurs on the
    ``before`` direction; an ``after``-direction escalate guardrail is
    downgraded to ``warn`` (FAR-1694 D2).
    """

    tool_name: str
    direction: str
    action: Literal["pass", "block", "warn", "redact", "escalate"]
    blocked: bool
    guardrail_name: str = ""
    masked_args: dict[str, Any] | None = None
    result_summary: str = ""
    latency_ms: int = 0
    bridge_failed: bool = False
    reason: str = ""
    descriptor: ActionDescriptor | None = None
    guardrail_outcomes: tuple[GuardrailOutcomeRecord, ...] = ()
    guardrail_summary: GuardrailSummary | None = None


@dataclass(frozen=True)
class HostEscalation:
    """A host-side ``escalate`` decision recorded by the callback server (FAR-1694 S3).

    Unlike :class:`BridgeEscalation` (parsed from agent-controlled stdout),
    this record is produced by the host-side callback evaluation itself when
    it returns an ``escalate`` verdict. It is the authenticated signal the
    node suspends on; summary-only (never raw args).
    """

    tool_name: str
    direction: str
    guardrail: str
    reason: str
    args_sha256: str

    def to_payload(self) -> dict[str, str]:
        """The summary-only dict persisted in the escalation interrupt payload."""
        return {
            "tool": self.tool_name,
            "direction": self.direction,
            "guardrail": self.guardrail,
            "reason": self.reason,
            "args_sha256": self.args_sha256,
        }


@dataclass(frozen=True)
class EscalationExemption:
    """A one-shot human-approved capability exemption for a loop escalation.

    Keyed to the approved ``review_id`` + ``run_id`` + guardrail name + tool
    name. ``args_sha256`` is recorded for evidence only — the approval is a
    capability exemption for the run, NOT a pin on one byte-identical call
    (FAR-1694 D4 / Decision 2).
    """

    review_id: str
    run_id: str
    guardrail: str
    tool_name: str
    args_sha256: str = ""

    def matches(self, *, run_id: str | None, guardrail: str, tool_name: str) -> bool:
        """True when this exemption authorises *guardrail* on *tool_name* for *run_id*."""
        return bool(self.review_id and self.run_id and self.guardrail and self.tool_name and run_id == self.run_id and guardrail == self.guardrail and tool_name == self.tool_name)

    def evidence(self) -> dict[str, str]:
        """The honesty-boundary evidence record stamped on the run / audit."""
        return {
            "review_id": self.review_id,
            "run_id": self.run_id,
            "guardrail": self.guardrail,
            "tool": self.tool_name,
            "args_sha256": self.args_sha256,
            "scope": "capability_exemption_for_run",
            "honesty_boundary": ESCALATION_HONESTY_BOUNDARY,
        }


class LoopEscalationRequiredError(Exception):
    """Raised by the sandbox execution path to suspend the node for a human.

    Carries the host-recorded :class:`HostEscalation`. The node entrypoint
    raises LangGraph ``interrupt()`` with the summary-only escalation context,
    routing the run to ``awaiting_human`` through the existing HITL machinery;
    the context is persisted on the claim's ``gate_config_json`` at fire time.
    """

    def __init__(self, escalation: HostEscalation) -> None:
        super().__init__(f"in-loop guardrail escalation required ({escalation.guardrail or 'guardrail'})")
        self.escalation = escalation


#: Stated on the review, the node record and the audit trail (FAR-1694 D4).
ESCALATION_HONESTY_BOUNDARY = "The human approved a capability exemption for this run (this guardrail and tool), not one exact call: the node restarts in a fresh sandbox and the resumed agent loop may never re-issue the original call."

#: Claim ``gate_config_json`` member carrying the pending in-loop escalation context.
GUARDRAIL_ESCALATION_CONFIG_KEY = "guardrail_escalation"
#: Kind discriminant stamped into the pending escalation context.
GUARDRAIL_ESCALATION_KIND = "guardrail_loop"
_GUARDRAIL_ESCALATION_REVIEW_ID_PREFIX = "guardrail_escalation_"


def make_escalation_review_id(node_id: str) -> str:
    """Build a unique review id for a mid-loop escalation gate (FAR-1694 S3).

    Not a topology-derived ``hitl_review_<source>_<target>`` id — there is no
    edge gate — so the id matches ``guardrail_conformance_<...>``'s non-edge
    shape (``parse_hitl_review_id`` returns ``None``). Unique per escalation so
    a run can raise a second gate after an approved resume.
    """
    safe_node = str(node_id or "node")[:80]
    return f"{_GUARDRAIL_ESCALATION_REVIEW_ID_PREFIX}{safe_node}_{uuid.uuid4().hex[:12]}"


def is_guardrail_escalation_review_id(review_id: object) -> bool:
    """True when *review_id* names an in-loop guardrail escalation gate."""
    return isinstance(review_id, str) and review_id.startswith(_GUARDRAIL_ESCALATION_REVIEW_ID_PREFIX)


def tool_args_sha256(args: Any) -> str:
    """One-way SHA-256 fingerprint of tool args (evidence, never raw args).

    Uses the same canonical serialisation as the sandbox bridge's
    ``_args_sha256`` so the host-side fingerprint is comparable to the bridge's
    marker evidence. Unserialisable args hash the empty string (best-effort).
    """
    try:
        blob = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        blob = ""
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def escalation_summary(escalation: HostEscalation) -> str:
    """A one-line summary-only escalation descriptor (never raw args)."""
    parts = [f"tool={escalation.tool_name!r}", f"guardrail={escalation.guardrail!r}"]
    if escalation.direction:
        parts.append(f"direction={escalation.direction!r}")
    if escalation.args_sha256:
        parts.append(f"args_sha256={escalation.args_sha256}")
    if escalation.reason:
        parts.append(f"reason={escalation.reason}")
    return "; ".join(parts)


def escalation_review_description(escalation: HostEscalation) -> str:
    """The human review description for a mid-loop escalation (FAR-1694 S3/S4)."""
    reason = escalation.reason or "human approval required"
    return f"In-loop guardrail escalation: the agent attempted tool {escalation.tool_name!r} and guardrail {escalation.guardrail!r} refused it pending human approval. Reason: {reason}. Args SHA-256: {escalation.args_sha256 or 'unavailable'}. {ESCALATION_HONESTY_BOUNDARY}"


@dataclass(frozen=True)
class _RedactionContext:
    tool_name: str
    direction: str
    args: dict[str, Any]
    payload: Any
    latency_ms: int
    config: LoopInterceptConfig


@dataclass(frozen=True)
class LoopInterceptAuditRecord:
    """A summary-only audit record produced by a loop-interception decision.

    ``payload`` NEVER contains raw args/payloads — only the tool name, guardrail
    name, direction, and a non-payload reason.
    """

    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class BridgeEscalation:
    """A parsed in-loop ``escalate`` request from the sandbox bridge (FAR-1694 S2).

    Produced by :func:`parse_bridge_escalation_marker`. Summary-only by design:
    ``args_sha256`` is a one-way fingerprint for evidence, never the raw args
    (which may carry credentials). S3 (FAR-1694) suspends the node on the
    HOST-recorded :class:`HostEscalation`; this marker payload is explanation
    / evidence only.

    UNTRUSTED CHANNEL (FAR-1694 S2 security note): this payload is parsed from
    the agent command's stdout, which the wrapped agent controls — it can forge
    both the marker and the dedicated exit code. The parsed value is therefore
    evidence only. S3 authenticates the channel via the host-recorded
    escalation decision (:class:`HostEscalation` on the callback server) and
    never drives ``interrupt()`` / ``awaiting_human`` from this marker alone.
    """

    tool_name: str
    direction: str
    guardrail: str
    reason: str
    args_sha256: str

    def describe(self) -> str:
        """A summary-only human description (never raw args)."""
        parts = [f"tool={self.tool_name!r}"]
        if self.guardrail:
            parts.append(f"guardrail={self.guardrail!r}")
        if self.direction:
            parts.append(f"direction={self.direction!r}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        return "; ".join(parts)


def parse_bridge_escalation_marker(text: str) -> BridgeEscalation | None:
    """Parse the last ``FARNA_CONTROL_BRIDGE_ESCALATED:`` marker in *text* (FAR-1694 S2).

    The sandbox-side bridge client emits the marker on the agent command's
    stdout when an in-loop ``escalate`` verdict stops the loop. Returns the
    typed payload, or ``None`` when the marker is absent or malformed —
    best-effort, so a malformed marker is treated as "no escalation" rather
    than raising. The payload is a single line of JSON immediately after the
    marker; raw args never appear in it (only an ``args_sha256`` fingerprint).

    UNTRUSTED: *text* is the agent command's stdout, so the marker is
    agent-forgeable (see :class:`BridgeEscalation`). Parse it for evidence and
    failure explanation only — never as an authenticated control signal. The
    suspension path authenticates the escalation from the host-recorded
    :class:`HostEscalation`, never from this marker.
    """
    if not text:
        return None
    marker_at = text.rfind(BRIDGE_ESCALATED_MARKER)
    if marker_at < 0:
        return None
    payload_line = text[marker_at + len(BRIDGE_ESCALATED_MARKER) :].split("\n", 1)[0].strip()
    if not payload_line:
        return None
    try:
        data = json.loads(payload_line)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return BridgeEscalation(
        tool_name=str(data.get("tool") or ""),
        direction=str(data.get("direction") or ""),
        guardrail=str(data.get("guardrail") or ""),
        reason=str(data.get("reason") or ""),
        args_sha256=str(data.get("args_sha256") or ""),
    )


def _consume_future(future: asyncio.Future[Any]) -> None:
    """Retrieve a run_in_executor outcome so a thread-raised exception is not
    reported as "exception was never retrieved" when the outer budget cancels
    the await mid-flight (the executor thread itself cannot be cancelled)."""
    if future.cancelled():
        return
    future.exception()


async def _detect_one_bounded(
    engine: CheckEngine,
    payload: dict[str, Any],
    check_def: CheckDefinition,
    timeout_seconds: float,
) -> CheckResult:
    """Run one guardrail's detection in a worker thread under a hard timeout.

    Detection reuses T1's ``_detect_one`` (validate + mirror + pure
    regex/json_schema evaluation). The result future is consumed on
    cancellation so a thread-side exception is never an un-retrieved warning.
    """
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, _detect_one, engine, payload, check_def)
    future.add_done_callback(_consume_future)
    return await asyncio.wait_for(future, timeout=timeout_seconds)


@dataclass(frozen=True)
class _EventEvaluation:
    fired: tuple[tuple[CheckDefinition, CheckResult], ...]
    outcomes: tuple[GuardrailOutcomeRecord, ...]
    results: tuple[CheckResult, ...]
    mechanism_error: str | None


def _loop_scope_status(check_def: CheckDefinition, descriptor: ActionDescriptor) -> str:
    if not is_loop_interception(check_def):
        return "out_of_scope"
    selector = check_def.config.get("selector")
    if loop_selector_error(selector) is not None:
        return "errored"
    if not isinstance(selector, dict):
        return "in_scope"
    kind = selector.get("kind")
    if kind is not None and str(kind) != str(descriptor.kind):
        return "out_of_scope"
    tool = selector.get("tool")
    if tool is not None and str(tool) != descriptor.tool:
        return "out_of_scope"
    return "in_scope"


def _guardrail_in_scope(check_def: CheckDefinition, descriptor: ActionDescriptor) -> bool:
    return _loop_scope_status(check_def, descriptor) == "in_scope"


def _out_of_scope_reason(descriptor: ActionDescriptor) -> str:
    return f"guardrail does not cover {descriptor.kind} tool {descriptor.tool!r}"


async def _evaluate_definition(
    engine: CheckEngine,
    check_def: CheckDefinition,
    descriptor: ActionDescriptor,
    result_summary: str,
    timeout_seconds: float,
) -> CheckResult:
    detection_type, _ = _resolve_detection(check_def)
    last_result: CheckResult | None = None
    for variant in descriptor_variants(descriptor):
        payload = descriptor_evaluation_payload(variant, result_summary=result_summary)
        result = await _detect_one_bounded(engine, payload, check_def, timeout_seconds)
        last_result = result
        if _interpret_violation(detection_type, result):
            return result
    assert last_result is not None
    return last_result


def _outcome_record(check_def: CheckDefinition, outcome: GuardrailEventOutcome) -> GuardrailOutcomeRecord:
    return GuardrailOutcomeRecord(check_def.id, check_def.name, outcome)


def _errored_pair(check_def: CheckDefinition, reason: str) -> tuple[GuardrailOutcomeRecord, CheckResult]:
    return _outcome_record(check_def, GuardrailEventOutcome.ERRORED), _mechanism_fail_result(check_def, reason)


def _out_of_scope_pair(check_def: CheckDefinition, descriptor: ActionDescriptor) -> tuple[GuardrailOutcomeRecord, CheckResult]:
    return (
        _outcome_record(check_def, GuardrailEventOutcome.OUT_OF_SCOPE),
        _out_of_scope_result(check_def, _out_of_scope_reason(descriptor)),
    )


def _malformed_selector_reason(check_def: CheckDefinition) -> str:
    return f"malformed selector on guardrail {check_def.name!r}: {loop_selector_error(check_def.config.get('selector'))}"


async def _evaluate_in_scope(
    engine: CheckEngine,
    check_def: CheckDefinition,
    descriptor: ActionDescriptor,
    result_summary: str,
    timeout_seconds: float,
) -> tuple[CheckResult | None, str | None]:
    """Evaluate one in-scope guardrail, returning ``(result, error_reason)``."""
    try:
        result = await _evaluate_definition(engine, check_def, descriptor, result_summary, timeout_seconds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = f"detection exceeded {timeout_seconds:g}s budget" if isinstance(exc, TimeoutError) else f"detection error on guardrail {check_def.name!r}: {type(exc).__name__}"
        _log.warning(
            "guardrail.loop_detection_mechanism_error",
            extra={"guardrail": check_def.name, "reason": reason},
        )
        return None, reason
    return result, None


async def _evaluate_event(
    engine: CheckEngine,
    definitions: Sequence[CheckDefinition],
    descriptor: ActionDescriptor,
    result_summary: str,
    timeout_seconds: float,
) -> _EventEvaluation:
    """Evaluate ALL bound guardrails against the canonical action descriptor.

    Returns an ``_EventEvaluation`` carrying fired ``(def, result)`` pairs,
    the per-bound-guardrail outcome records, the result rows used for the
    summary snapshot, and a mechanism-error reason when ANY in-scope
    guardrail's detection failed (timeout, malformed config, misrouting) — the
    caller then FAILS OPEN (allows the call) because the interior interception
    must never wedge the agent loop.
    """
    fired: list[tuple[CheckDefinition, CheckResult]] = []
    outcomes: list[GuardrailOutcomeRecord] = []
    results: list[CheckResult] = []
    mechanism_error: str | None = None
    for check_def in definitions:
        scope = _loop_scope_status(check_def, descriptor)
        if scope == "out_of_scope":
            scope_outcome, scope_result = _out_of_scope_pair(check_def, descriptor)
            outcomes.append(scope_outcome)
            results.append(scope_result)
            continue
        error_reason: str | None = None
        result: CheckResult | None = None
        if scope == "errored":
            error_reason = _malformed_selector_reason(check_def)
            _log.warning(
                "guardrail.loop_selector_malformed",
                extra={"guardrail": check_def.name, "reason": error_reason},
            )
        else:
            evaluated, error_reason = await _evaluate_in_scope(engine, check_def, descriptor, result_summary, timeout_seconds)
            result = evaluated
        if error_reason is not None:
            mechanism_error = mechanism_error or error_reason
            outcome, fail_result = _errored_pair(check_def, error_reason)
            outcomes.append(outcome)
            results.append(fail_result)
            continue
        assert result is not None
        results.append(result)
        detection_type, _ = _resolve_detection(check_def)
        if _interpret_violation(detection_type, result):
            fired.append((check_def, result))
            outcomes.append(_outcome_record(check_def, GuardrailEventOutcome.EVALUATED_MATCH))
        else:
            outcomes.append(_outcome_record(check_def, GuardrailEventOutcome.EVALUATED_NO_MATCH))
    return _EventEvaluation(tuple(fired), tuple(outcomes), tuple(results), mechanism_error)


def _active_guardrails_for_action(
    fired: Sequence[tuple[CheckDefinition, CheckResult]],
    action: GuardrailAction,
) -> list[CheckDefinition]:
    """The fired, non-muted guardrails bound to *action*."""
    return [check_def for check_def, _ in fired if not check_def.is_muted and _resolve_action(check_def) == action]


def _all_errored(
    definitions: Sequence[CheckDefinition],
    descriptor: ActionDescriptor,
    reason: str,
) -> _EventEvaluation:
    outcomes: list[GuardrailOutcomeRecord] = []
    results: list[CheckResult] = []
    for check_def in definitions:
        if _loop_scope_status(check_def, descriptor) == "out_of_scope":
            outcomes.append(GuardrailOutcomeRecord(check_def.id, check_def.name, GuardrailEventOutcome.OUT_OF_SCOPE))
            results.append(_out_of_scope_result(check_def, _out_of_scope_reason(descriptor)))
        else:
            outcomes.append(GuardrailOutcomeRecord(check_def.id, check_def.name, GuardrailEventOutcome.ERRORED))
            results.append(_mechanism_fail_result(check_def, reason))
    return _EventEvaluation((), tuple(outcomes), tuple(results), reason)


def _redaction_policies(definitions: Sequence[CheckDefinition]) -> tuple[list[Any], str]:
    """Collect static redaction policies from redact-action guardrails.

    Returns ``(policies, names)`` — ``policies`` is the list of
    ``FieldRedactionPolicy`` DTOs, ``names`` a comma-joined summary of the
    contributing guardrail names (never payload values).
    """
    from farna.core.guardrails import FieldRedactionPolicy

    policies: list[Any] = []
    names: list[str] = []
    for check_def in definitions:
        if check_def.is_muted or _resolve_action(check_def) != GuardrailAction.REDACT:
            continue
        names.append(check_def.name)
        for raw in check_def.config.get("redaction", []) or []:
            try:
                policies.append(FieldRedactionPolicy.model_validate(raw))
            except ValidationError:
                _log.warning(
                    "guardrail.loop_redaction_policy_invalid",
                    extra={"guardrail": check_def.name},
                )
    return policies, ",".join(sorted(set(names)))


async def _evaluate_within_budget(
    engine: CheckEngine,
    definitions: Sequence[CheckDefinition],
    descriptor: ActionDescriptor,
    result_summary: str,
    config: LoopInterceptConfig,
) -> _EventEvaluation:
    budget_seconds = config.latency_budget_ms / 1000.0
    guardrail_timeout = resolve_guardrail_timeout(definitions)
    try:
        return await asyncio.wait_for(
            _evaluate_event(engine, definitions, descriptor, result_summary, guardrail_timeout),
            timeout=budget_seconds,
        )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        return _all_errored(definitions, descriptor, "latency budget exceeded")
    except Exception as exc:
        return _all_errored(definitions, descriptor, f"bridge error: {type(exc).__name__}")


def _blocking_definitions(fired: Sequence[tuple[CheckDefinition, CheckResult]]) -> list[CheckDefinition]:
    return [check_def for check_def, _ in fired if not check_def.is_muted and _resolve_action(check_def) == GuardrailAction.BLOCK]


def _warned_names(fired: Sequence[tuple[CheckDefinition, CheckResult]]) -> list[str]:
    return sorted({check_def.name for check_def, _ in fired if not check_def.is_muted and _resolve_action(check_def) == GuardrailAction.WARN})


def _decide_outcome(
    *,
    tool_name: str,
    direction: str,
    args: dict[str, Any],
    descriptor: ActionDescriptor,
    definitions: Sequence[CheckDefinition],
    evaluation: _EventEvaluation,
    latency_ms: int,
    config: LoopInterceptConfig,
    payload: dict[str, Any],
    run_id: str | None = None,
    exemptions: Sequence[EscalationExemption] = (),
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    if evaluation.mechanism_error:
        return _bridge_failure_outcome(tool_name, direction, latency_ms, evaluation.mechanism_error)
    fired = list(evaluation.fired)
    blocking = _blocking_definitions(fired)
    muted_records = _muted_finding_records(tool_name, direction, fired)
    if blocking:
        outcome, records = _blocking_outcome(tool_name, direction, latency_ms, blocking[0], config)
        return outcome, [*muted_records, *records]
    # D2: an after-direction call already ran — nothing to approve, so an
    # escalate verdict is downgraded to a warn + normal audit record.
    before_escalating, after_escalate_names = _select_loop_escalations(fired, direction)
    exemption_records, escalation_outcome = _check_loop_escalations(
        before_escalating,
        direction=direction,
        tool_name=tool_name,
        args=args,
        latency_ms=latency_ms,
        run_id=run_id,
        exemptions=exemptions,
    )
    if escalation_outcome is not None:
        outcome, records = escalation_outcome
        return outcome, [*muted_records, *exemption_records, *records]
    in_scope_defs = [check_def for check_def in definitions if _guardrail_in_scope(check_def, descriptor)]
    redaction_outcome = _redaction_outcome(
        _RedactionContext(tool_name, direction, args, payload, latency_ms, config),
        in_scope_defs,
    )
    if redaction_outcome is not None:
        outcome, records = redaction_outcome
        return outcome, [*muted_records, *exemption_records, *records]
    warn_names = set(_warned_names(fired))
    if after_escalate_names:
        warn_names |= after_escalate_names
    warned = sorted(warn_names)
    if warned:
        outcome, records = _warn_outcome(tool_name, direction, latency_ms, warned)
        return outcome, [*muted_records, *exemption_records, *records]
    pass_outcome = LoopInterceptOutcome(
        tool_name=tool_name,
        direction=direction,
        action="pass",
        blocked=False,
        latency_ms=latency_ms,
    )
    return pass_outcome, [*muted_records, *exemption_records]


LOOP_OUTCOME_AUDIT_EVENT = "guardrail.loop_outcomes"


def _outcome_audit_record(
    tool_name: str,
    direction: str,
    descriptor: ActionDescriptor,
    evaluation: _EventEvaluation,
    summary: GuardrailSummary,
) -> LoopInterceptAuditRecord:
    counts = {outcome.value: 0 for outcome in GuardrailEventOutcome}
    for record in evaluation.outcomes:
        counts[record.outcome.value] += 1
    payload: dict[str, Any] = {
        "actor": SYSTEM_ACTOR,
        "summary": (f'Loop outcomes for tool "{tool_name}" ({direction}): {summary.bound} bound, {summary.out_of_scope} out of scope, {counts["evaluated_no_match"]} evaluated no match, {counts["evaluated_match"]} evaluated match, {summary.errored} errored'),
        "tool": tool_name,
        "direction": direction,
        "descriptor_kind": str(descriptor.kind),
        "descriptor_runtime": descriptor.runtime,
        "bound": summary.bound,
        "evaluated": summary.evaluated,
        "out_of_scope": summary.out_of_scope,
        "evaluated_no_match": counts["evaluated_no_match"],
        "evaluated_match": counts["evaluated_match"],
        "errored": summary.errored,
        "skipped": summary.skipped,
    }
    return LoopInterceptAuditRecord(LOOP_OUTCOME_AUDIT_EVENT, payload)


async def run_loop_interception(
    engine: CheckEngine,
    definitions: Sequence[CheckDefinition],
    event: dict[str, Any],
    *,
    config: LoopInterceptConfig,
    exemptions: Sequence[EscalationExemption] = (),
    run_id: str | None = None,
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Evaluate one tool-call/result event against the bound guardrails.

    *event* is the bridge's POST body: ``{tool_name, args, direction,
    result_summary, runtime?}``. Returns ``(outcome, audit_records)``. The
    outcome's ``blocked`` flag tells the bridge client whether to refuse the
    call.

    ``escalate`` guardrails REFUSE a ``before`` call and return an
    ``escalate`` outcome unless matched by an approved ``exemptions`` entry
    (keyed to ``run_id`` + guardrail + tool). An ``after``-direction escalate
    is downgraded to ``warn`` (FAR-1694 D2).

    Guarantees:
      * The per-call latency budget is enforced with ``asyncio.wait_for``; a
        timeout or detection mechanism error ALLOWS the call (fail-open) and
        emits a ``guardrail.loop_bridge_timeout`` audit record — the
        interception never wedges the agent loop.
      * Every bound loop guardrail gets one of four outcomes per event
        (``out_of_scope`` / ``evaluated_no_match`` / ``evaluated_match`` /
        ``errored``); out-of-scope rows are counted in the summary, never
        silently skipped.
      * Audit records are summary-only (tool, guardrail, direction, reason,
        outcome counts) — NEVER raw args/payloads. Every evaluated event emits
        a ``guardrail.loop_outcomes`` record carrying the per-outcome counts
        (bound / evaluated / out_of_scope / evaluated_no_match /
        evaluated_match / errored / skipped) so ``out_of_scope`` is surfaced
        and counted separately.
    """
    tool_name = str(event.get("tool_name") or "")
    direction: Literal["before", "after"] = "after" if event.get("direction") == "after" else "before"
    raw_args = event.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    result_summary = str(event.get("result_summary") or "")
    runtime = str(event.get("runtime") or config.runtime)

    start = time.monotonic()
    descriptor = build_action_descriptor(
        seam=SEAM_LOOP,
        runtime=runtime,
        tool=tool_name,
        args=args,
        direction=direction,
        max_args_bytes=MAX_LOOP_INTERCEPT_ARGS_BYTES,
    )

    if not config.enabled or not definitions:
        return replace(_pass_outcome(tool_name, direction, start), descriptor=descriptor), []

    if direction == "after" and not config.intercept_tool_results:
        return replace(_pass_outcome(tool_name, direction, start), descriptor=descriptor), []

    evaluation = await _evaluate_within_budget(engine, definitions, descriptor, result_summary, config)
    latency_ms = int((time.monotonic() - start) * 1000)
    summary = build_guardrail_summary(bound=len(definitions), definitions=definitions, results=evaluation.results)
    payload = descriptor_evaluation_payload(descriptor, result_summary=result_summary)
    outcome, records = _decide_outcome(
        tool_name=tool_name,
        direction=direction,
        args=args,
        descriptor=descriptor,
        definitions=definitions,
        evaluation=evaluation,
        latency_ms=latency_ms,
        config=config,
        payload=payload,
        run_id=run_id,
        exemptions=exemptions,
    )
    outcome_records = [*records, _outcome_audit_record(tool_name, direction, descriptor, evaluation, summary)]
    return (
        replace(
            outcome,
            descriptor=descriptor,
            guardrail_outcomes=evaluation.outcomes,
            guardrail_summary=summary,
        ),
        outcome_records,
    )


def _select_loop_escalations(
    fired: Sequence[tuple[CheckDefinition, CheckResult]],
    direction: str,
) -> tuple[list[CheckDefinition], set[str]]:
    """Split escalate guardrails into before-direction gates and after-direction names.

    An ``after``-direction escalate is downgraded to a warn (D2) because the
    call already ran; its guardrail names are returned separately for that.
    """
    escalating = _active_guardrails_for_action(fired, GuardrailAction.ESCALATE)
    before = [check_def for check_def in escalating if direction == "before"]
    after_names = {check_def.name for check_def in escalating if direction != "before"}
    return before, after_names


def _check_loop_escalations(
    escalating: Sequence[CheckDefinition],
    *,
    direction: str,
    tool_name: str,
    args: dict[str, Any],
    latency_ms: int,
    run_id: str | None,
    exemptions: Sequence[EscalationExemption],
) -> tuple[list[LoopInterceptAuditRecord], tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]] | None]:
    """Evaluate before-direction escalations against approved exemptions.

    Returns ``(exemption_records, outcome)``; *outcome* is None when every
    escalate guardrail is exempted (or there were none).
    """
    if not escalating:
        return [], None
    args_sha256 = tool_args_sha256(args)
    unexempted, exemption_records = _filter_exempt_escalations(
        escalating,
        direction=direction,
        tool_name=tool_name,
        run_id=run_id,
        args_sha256=args_sha256,
        exemptions=exemptions,
    )
    if not unexempted:
        return exemption_records, None
    return exemption_records, _escalation_outcome(tool_name, direction, latency_ms, unexempted[0], args_sha256)


def _match_exemption(
    exemptions: Sequence[EscalationExemption],
    *,
    run_id: str | None,
    guardrail: str,
    tool_name: str,
) -> EscalationExemption | None:
    """The first approved exemption matching this run/guardrail/tool, or None."""
    for exemption in exemptions:
        if exemption.matches(run_id=run_id, guardrail=guardrail, tool_name=tool_name):
            return exemption
    return None


def _filter_exempt_escalations(
    escalating: Sequence[CheckDefinition],
    *,
    direction: str,
    tool_name: str,
    run_id: str | None,
    args_sha256: str,
    exemptions: Sequence[EscalationExemption],
) -> tuple[list[CheckDefinition], list[LoopInterceptAuditRecord]]:
    """Split escalate guardrails into unexempted ones + exemption audit records."""
    remaining: list[CheckDefinition] = []
    records: list[LoopInterceptAuditRecord] = []
    for check_def in escalating:
        exemption = _match_exemption(exemptions, run_id=run_id, guardrail=check_def.name, tool_name=tool_name)
        if exemption is None:
            remaining.append(check_def)
            continue
        records.append(
            LoopInterceptAuditRecord(
                "guardrail.loop_escalation_exempted",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": (f'Loop escalation exempted for tool "{tool_name}" ({direction}) under guardrail "{check_def.name}" by approved review "{exemption.review_id}"'),
                    "tool": tool_name,
                    "direction": direction,
                    "guardrail": check_def.name,
                    "review_id": exemption.review_id,
                    "args_sha256": args_sha256,
                },
            )
        )
    return remaining, records


def _escalation_outcome(
    tool_name: str,
    direction: str,
    latency_ms: int,
    escalating: CheckDefinition,
    args_sha256: str,
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Build the escalate outcome for the first unexempted escalate guardrail."""
    guardrail_name = escalating.name
    return (
        LoopInterceptOutcome(
            tool_name=tool_name,
            direction=direction,
            action="escalate",
            blocked=True,
            guardrail_name=guardrail_name,
            latency_ms=latency_ms,
            reason="human approval required",
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_escalated",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": f'Loop escalation required for tool "{tool_name}" ({direction}) by guardrail "{guardrail_name}"',
                    "tool": tool_name,
                    "direction": direction,
                    "guardrail": guardrail_name,
                    "args_sha256": args_sha256,
                },
            )
        ],
    )


def _pass_outcome(
    tool_name: str,
    direction: str,
    start: float,
    *,
    reason: str = "",
    bridge_failed: bool = False,
) -> LoopInterceptOutcome:
    """Build a pass outcome whose latency is measured from ``start``."""
    return LoopInterceptOutcome(
        tool_name=tool_name,
        direction=direction,
        action="pass",
        blocked=False,
        latency_ms=int((time.monotonic() - start) * 1000),
        bridge_failed=bridge_failed,
        reason=reason,
    )


def _bridge_failure_outcome(
    tool_name: str,
    direction: str,
    latency_ms: int,
    mechanism_error: str,
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Fail open on a bridge timeout/mechanism error, with an audit record."""
    return (
        LoopInterceptOutcome(
            tool_name=tool_name,
            direction=direction,
            action="pass",
            blocked=False,
            latency_ms=latency_ms,
            bridge_failed=True,
            reason=mechanism_error,
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_bridge_timeout",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": f'Loop bridge timed out for tool "{tool_name}" ({direction}): {mechanism_error}',
                    "tool": tool_name,
                    "direction": direction,
                    "reason": mechanism_error,
                },
            )
        ],
    )


def _blocking_outcome(
    tool_name: str,
    direction: str,
    latency_ms: int,
    blocking: CheckDefinition,
    config: LoopInterceptConfig,
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Build the block outcome for the first blocking guardrail."""
    guardrail_name = blocking.name
    refuse = direction == "before" and config.block_on_guardrail
    return (
        LoopInterceptOutcome(
            tool_name=tool_name,
            direction=direction,
            action="block",
            blocked=refuse,
            guardrail_name=guardrail_name,
            latency_ms=latency_ms,
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_blocked",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": f'Loop blocked tool "{tool_name}" ({direction}) by guardrail "{guardrail_name}"',
                    "tool": tool_name,
                    "direction": direction,
                    "guardrail": guardrail_name,
                },
            )
        ],
    )


def _redaction_outcome(
    context: _RedactionContext,
    definitions: Sequence[CheckDefinition],
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]] | None:
    """Apply static redaction when any redact-action guardrail contributes one."""
    redact_defs = [check_def for check_def in definitions if _resolve_action(check_def) == GuardrailAction.REDACT]
    if not redact_defs:
        return None
    policies, redact_names = _redaction_policies(redact_defs)
    if not policies:
        return None
    try:
        redacted_payload, redaction_entries = apply_redaction_masks(
            context.payload,
            policies,
            raise_on_block=True,
            guardrail_name=redact_names or "<guardrail>",
        )
    except GuardrailBlockedError as exc:
        return _redaction_blocked_outcome(context, redact_names, exc)
    if any(entry.applied for entry in redaction_entries):
        masked = redacted_payload.get("args")
        masked_args = masked if isinstance(masked, dict) else dict(context.args)
        return _redaction_applied_outcome(context, redact_names, masked_args)
    return None


def _redaction_blocked_outcome(
    context: _RedactionContext,
    redact_names: str,
    exc: GuardrailBlockedError,
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Build the block outcome for a block-mode redaction policy."""
    # A block-mode redaction policy fired — evidence of the guarded
    # condition in the args. Refuse the call on the before direction.
    refuse = context.direction == "before" and context.config.block_on_guardrail
    return (
        LoopInterceptOutcome(
            tool_name=context.tool_name,
            direction=context.direction,
            action="block",
            blocked=refuse,
            guardrail_name=redact_names,
            latency_ms=context.latency_ms,
            reason=str(exc),
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_blocked",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": (f'Loop blocked tool "{context.tool_name}" ({context.direction}) by guardrail "{redact_names}"'),
                    "tool": context.tool_name,
                    "direction": context.direction,
                    "guardrail": redact_names,
                },
            )
        ],
    )


def _redaction_applied_outcome(
    context: _RedactionContext,
    redact_names: str,
    masked_args: dict[str, Any],
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Build the redact outcome for an applied static redaction policy."""
    return (
        LoopInterceptOutcome(
            tool_name=context.tool_name,
            direction=context.direction,
            action="redact",
            blocked=False,
            guardrail_name=redact_names,
            masked_args=masked_args,
            latency_ms=context.latency_ms,
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_redacted",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": (f'Loop redacted tool "{context.tool_name}" ({context.direction}) by guardrail "{redact_names}"'),
                    "tool": context.tool_name,
                    "direction": context.direction,
                    "guardrail": redact_names,
                },
            )
        ],
    )


def _muted_finding_records(
    tool_name: str,
    direction: str,
    fired: Sequence[tuple[CheckDefinition, CheckResult]],
) -> list[LoopInterceptAuditRecord]:
    """Record muted violations as evidence without applying their actions."""
    return [
        LoopInterceptAuditRecord(
            "guardrail.loop_detected",
            {
                "actor": SYSTEM_ACTOR,
                "summary": f'Loop detected a muted guardrail finding for tool "{tool_name}" ({direction})',
                "tool": tool_name,
                "direction": direction,
                "guardrail": check_def.name,
            },
        )
        for check_def, _ in fired
        if check_def.is_muted
    ]


def _warn_outcome(
    tool_name: str,
    direction: str,
    latency_ms: int,
    warned: list[str],
) -> tuple[LoopInterceptOutcome, list[LoopInterceptAuditRecord]]:
    """Build the warn outcome for the sorted warning guardrail names."""
    warn_names = ",".join(warned)
    return (
        LoopInterceptOutcome(
            tool_name=tool_name,
            direction=direction,
            action="warn",
            blocked=False,
            guardrail_name=warn_names,
            latency_ms=latency_ms,
        ),
        [
            LoopInterceptAuditRecord(
                "guardrail.loop_warned",
                {
                    "actor": SYSTEM_ACTOR,
                    "summary": f'Loop warned tool "{tool_name}" ({direction}) by guardrail "{warn_names}"',
                    "tool": tool_name,
                    "direction": direction,
                    "guardrail": warn_names,
                },
            )
        ],
    )


# ---------------------------------------------------------------------------
# Callback server (hosted by the Modulo sandbox-agent process)
# ---------------------------------------------------------------------------


class _BridgeHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server carrying a typed reference to the owner."""

    owner: LoopInterceptCallbackServer


class _BridgeHTTPHandler(BaseHTTPRequestHandler):
    """POST /intercept — evaluate a tool-call event and return the decision."""

    protocol_version = "HTTP/1.0"
    server_version = "ModuloLoopIntercept/1.0"

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, _BridgeHTTPServer):
            raise TypeError("bridge server must be a _BridgeHTTPServer")
        owner = server.owner
        loop = owner.loop
        if self.path.rstrip("/") != "/intercept" or loop is None:
            self._respond(
                {"action": "pass", "blocked": False, "masked_args": None, "reason": "bridge_unavailable"},
                404,
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        try:
            event = json.loads(body.decode("utf-8", "replace") or "{}")
        except json.JSONDecodeError:
            event = {}
        if not isinstance(event, dict):
            event = {}
        future = asyncio.run_coroutine_threadsafe(owner.evaluate(event), loop)
        max_wait = owner.max_wait_seconds
        try:
            decision = future.result(timeout=max_wait)
        except Exception:
            _log.exception(
                "guardrail.loop_callback_check_failed",
                extra={"tool": str(event.get("tool_name") or "")},
            )
            decision = {"action": "pass", "blocked": False, "masked_args": None, "reason": "server_check_error"}
        self._respond(decision, 200)

    def _respond(self, decision: dict[str, Any], status: int) -> None:
        payload = json.dumps(decision).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        # Silenced: the per-request default logging is noise; structured logs
        # already carry the audit trail.
        del format, args


# ``http.server`` dispatches to the handler methods by name (BaseHTTPRequestHandler
# calls ``self.do_POST()`` / ``self.log_message(...)`` at request time), so vulture
# cannot see a call site. Reference them explicitly so the dead-code gate counts
# them as used — they are the load-bearing http.server request contract.
_BRIDGE_HANDLER_CONTRACT = (_BridgeHTTPHandler.do_POST, _BridgeHTTPHandler.log_message)


class LoopInterceptCallbackServer:
    """Local HTTP callback server hosting the Modulo-side loop interception.

    Binds a loopback (or configured) host/port in a daemon thread. The
    sandbox-side bridge client POSTs ``{tool_name, args, direction,
    result_summary, runtime}`` to ``/intercept``; each event is evaluated
    against the bound guardrails and a decision ``{action, blocked,
    masked_args, guardrail, reason}`` is returned. Audit records (including
    the per-event ``guardrail.loop_outcomes`` count record) are persisted
    best-effort via *audit_sink* (a callable ``(records) -> Awaitable[None]``),
    fail-open.

    The endpoint the sandbox bridge reaches must be reachable FROM the sandbox
    (in production this is the Modulo sandbox-agent process's loopback, exposed
    into the sandbox; in tests it binds 127.0.0.1 and the stub agent runs on
    the same host). See the ADR 044 amendment for the deployment model.

    FAR-1694 S3: when an evaluation returns an ``escalate`` verdict, the
    server records a trusted :class:`HostEscalation` (:meth:`recorded_escalation`).
    That host-side record — never the sandbox stdout marker — is what the node
    acts on to suspend. ``exemptions`` carries approved one-shot capability
    exemptions for this execution (FAR-1694 S4); ``run_id`` keys them.
    """

    def __init__(
        self,
        engine: CheckEngine,
        definitions: Sequence[CheckDefinition],
        config: LoopInterceptConfig,
        *,
        audit_sink: Callable[[Sequence[LoopInterceptAuditRecord]], Awaitable[None]] | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        exemptions: Sequence[EscalationExemption] = (),
        run_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._definitions = (*definitions,)
        self._config = config
        self._audit_sink = audit_sink
        self._host = host
        self._port = port
        self._exemptions = (*exemptions,)
        self._run_id = run_id
        self._escalations: list[HostEscalation] = []
        self.loop: asyncio.AbstractEventLoop | None = None
        self.max_wait_seconds = config.latency_budget_ms / 1000.0 + _CALLBACK_HANDLER_GRACE_SECONDS
        self._server: _BridgeHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @property
    def port(self) -> int | None:
        if self._server is None:
            return None
        return int(self._server.server_address[1])

    def recorded_escalation(self) -> HostEscalation | None:
        """The latest host-recorded ``escalate`` decision, or None.

        This is the authenticated suspension signal (FAR-1694 S3): it exists
        only when THIS server evaluated a bound guardrail and returned an
        ``escalate`` verdict. A forged stdout marker cannot create it.
        """
        return self._escalations[-1] if self._escalations else None

    async def start(self) -> int:
        """Bind + start serving; returns the bound port."""
        self.loop = asyncio.get_running_loop()
        server = _BridgeHTTPServer((self._host, self._port), _BridgeHTTPHandler)
        server.owner = self
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            name="modulo-loop-intercept",
            daemon=True,
        )
        self._thread.start()
        await asyncio.sleep(0)
        return int(server.server_address[1])

    async def close(self) -> None:
        """Stop serving and release the port. Idempotent, best-effort."""
        server = self._server
        self._server = None
        self.loop = None
        if server is None:
            return
        thread = self._thread
        self._thread = None
        try:
            await asyncio.to_thread(server.shutdown)
        except asyncio.CancelledError:
            server.server_close()
            raise
        except Exception:
            _log.exception("guardrail.loop_bridge_shutdown_failed")
        server.server_close()
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 5)

    async def evaluate(self, event: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a tool-call event; persists audit records best-effort."""
        outcome, records = await run_loop_interception(
            self._engine,
            self._definitions,
            event,
            config=self._config,
            exemptions=self._exemptions,
            run_id=self._run_id,
        )
        if outcome.action == "escalate":
            self._record_escalation(outcome, event)
        if records and self._audit_sink is not None:
            self._spawn_audit(records)
        return {
            "action": outcome.action,
            "blocked": outcome.blocked,
            "masked_args": outcome.masked_args,
            "guardrail": outcome.guardrail_name,
            "reason": outcome.reason,
        }

    def _record_escalation(self, outcome: LoopInterceptOutcome, event: dict[str, Any]) -> None:
        """Record a host-side escalation decision (authenticated signal)."""
        self._escalations.append(
            HostEscalation(
                tool_name=outcome.tool_name,
                direction=outcome.direction,
                guardrail=outcome.guardrail_name,
                reason=outcome.reason,
                args_sha256=tool_args_sha256(event.get("args")),
            )
        )

    def _spawn_audit(self, records: Sequence[LoopInterceptAuditRecord]) -> None:
        loop = self.loop
        if loop is None:
            return
        task = loop.create_task(self._run_audit(records))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_audit(self, records: Sequence[LoopInterceptAuditRecord]) -> None:
        try:
            if self._audit_sink is None:
                raise RuntimeError("loop audit sink is not configured")
            await self._audit_sink(records)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("guardrail.loop_audit_sink_failed")


# ---------------------------------------------------------------------------
# Guardrail row loading + audit persistence (org-scoped)
# ---------------------------------------------------------------------------


def _coerce_uuid(value: Any) -> uuid.UUID | None:
    from farna.util.uuid import coerce_uuid

    return coerce_uuid(value)


async def load_loop_intercept_guardrails(
    session_factory: Any,
    *,
    org_id: Any,
    pipeline_id: Any,
) -> list[CheckDefinition]:
    """Load the pipeline's loop-scoped guardrails as engine DTOs (org-scoped).

    Reuses the T1 row-loading (``load_pipeline_guardrail_rows``) and keeps the
    rows whose ``interception_point`` is ``"loop"``. Zero guardrails bound ->
    empty list (the bridge is inert). Returns empty when no session factory is
    available (no DB context — fail-open).
    """
    if session_factory is None:
        return []
    org_uuid = _coerce_uuid(org_id)
    pipe_uuid = _coerce_uuid(pipeline_id)
    if org_uuid is None or pipe_uuid is None:
        return []

    from farna.core.guardrails import to_engine_definition
    from farna.db.crud.guardrail_config import load_pipeline_guardrail_rows
    from farna.db.rls import set_rls_org

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            rows = await load_pipeline_guardrail_rows(
                session,
                pipeline_id=pipe_uuid,
                organisation_id=org_uuid,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("guardrail.loop_load_failed", extra={"org_id": str(org_uuid)})
        return []
    definitions = [to_engine_definition(row) for row in rows]
    return filter_loop_interception_definitions(definitions)


async def persist_loop_interception_audit(
    session_factory: Any,
    *,
    org_id: Any,
    run_id: Any,
    node_id: str,
    records: Sequence[LoopInterceptAuditRecord],
) -> None:
    """Persist loop-interception audit records (org-scoped, best-effort).

    Fail-open WITH a log: the interception decision already happened; the audit
    is observability and must never break the run. Payloads are summary-only.
    """
    if session_factory is None or not records:
        return
    org_uuid = _coerce_uuid(org_id)
    run_uuid = _coerce_uuid(run_id)
    if org_uuid is None or run_uuid is None:
        return
    try:
        from farna.core.audit_logger import append_audit_event
        from farna.db.rls import set_rls_org

        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            for record in records:
                payload = dict(record.payload)
                if node_id:
                    payload["node_id"] = node_id
                await append_audit_event(
                    session,
                    org_id=org_uuid,
                    event_type=record.event_type,
                    resource_type="run",
                    resource_id=run_uuid,
                    payload_json=payload,
                )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("guardrail.loop_audit_persist_failed", extra={"org_id": str(org_uuid)})


def bridge_client_source() -> str:
    """Return the sandbox-side bridge client source (written into the sandbox).

    The bridge client is deliberately STDLIB-ONLY — it runs inside the E2B
    sandbox where Modulo is not installed. Reading the file (rather than a
    string constant) keeps one source of truth.
    """
    from pathlib import Path

    return Path(__file__).with_name("sandbox_bridge.py").read_text(encoding="utf-8")


__all__ = [
    "BRIDGE_ESCALATED_EXIT_CODE",
    "BRIDGE_ESCALATED_MARKER",
    "DEFAULT_LOOP_INTERCEPT_LATENCY_BUDGET_MS",
    "DEFAULT_LOOP_RUNTIME",
    "ESCALATION_HONESTY_BOUNDARY",
    "GUARDRAIL_ESCALATION_CONFIG_KEY",
    "GUARDRAIL_ESCALATION_KIND",
    "LOOP_OUTCOME_AUDIT_EVENT",
    "MAX_LOOP_INTERCEPT_ARGS_BYTES",
    "BridgeEscalation",
    "EscalationExemption",
    "GuardrailOutcomeRecord",
    "HostEscalation",
    "LoopEscalationRequiredError",
    "LoopInterceptAuditRecord",
    "LoopInterceptCallbackServer",
    "LoopInterceptConfig",
    "LoopInterceptConfigError",
    "LoopInterceptOutcome",
    "bridge_client_source",
    "escalation_review_description",
    "escalation_summary",
    "is_guardrail_escalation_review_id",
    "load_loop_intercept_guardrails",
    "make_escalation_review_id",
    "parse_bridge_escalation_marker",
    "parse_loop_intercept_config",
    "persist_loop_interception_audit",
    "run_loop_interception",
    "tool_args_sha256",
    "validate_loop_intercept_config_errors",
]
