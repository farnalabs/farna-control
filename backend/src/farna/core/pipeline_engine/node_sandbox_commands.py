"""Sandbox agent command-builder and stdout / return-contract seam, FAR-3163 slice 8.

Moved verbatim out of :mod:`node_runner`: the sandbox_agent command-execution
wrappers - the env/context setup and prompt/command rendering
(:func:`resolve_env_var_refs`, :func:`_build_sandbox_envs`,
:func:`_render_sandbox_prompt_and_command`), the ``_exec_*`` context adapters,
the exec-process stdout stream wait/outcome wrapper, the no-output / stdout
diagnostic builders, and the Agent Return Contract envelope assembly
(:class:`_SandboxNodeOutput`, :func:`_build_sandbox_node_envelope` and its
per-datum provenance helpers).

No behaviour change: the command quoting/escaping, output.json parse
diagnostics, exit-code interpretation, synthetic-failure marker handling and
reported-versus-observed provenance semantics are byte-for-byte the code that
lived in :mod:`node_runner` and must stay that way.

Dependency direction: this module imports only ``farna.core`` boundaries and
never from :mod:`node_runner` - that would reintroduce the cycle this extraction
exists to remove. ``node_runner`` re-imports and re-exports every name here, so
its intra-module references and the test monkeypatch strings that target
``...node_runner.<name>`` keep resolving for call sites that stay in
``node_runner``.
"""

import asyncio
import contextlib
import inspect
import json
import os
import re as _re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

import jinja2

from farna.core.capability_scope import filter_run_context_scope
from farna.core.credential_issuer import (
    IssuedRunCredential,
    default_credential_issuer,
)
from farna.core.egress_broker import (
    EGRESS_BROKER_TOKEN_ENV,
    EGRESS_BROKER_URL_ENV,
    PROVIDER_UPSTREAM_URLS,
    EgressBrokerBindingUnsupportedError,
    assert_no_provider_credentials_in_container,
    build_container_egress_env,
    build_egress_broker_proxy_base_url,
    build_opencode_egress_config,
    resolve_egress_broker_base_url,
    resolve_egress_token_ttl,
)
from farna.core.egress_mediation import MediatedEgress, build_mediated_proxy_env
from farna.core.guardrails.loop_intercept import (
    BRIDGE_ESCALATED_EXIT_CODE,
    parse_bridge_escalation_marker,
)
from farna.core.model_class_registry import effective_model_template_value
from farna.core.opencode_trace_config import (
    LANGFUSE_BASE_URL_ENV,
    LANGFUSE_PUBLIC_KEY_ENV,
    LANGFUSE_SECRET_KEY_ENV,
    OPENCODE_TRACE_PLUGIN_SPEC,
    AgentTraceUnavailableError,
    LangfuseDestination,
    OpenCodeTraceConfigError,
    attempt_number_from_attempt_key,
    build_agent_trace_tags,
    build_opencode_trace_config,
    node_supports_opencode_trace,
)
from farna.core.parameter_validation import guard_resolved_parameters
from farna.core.pipeline_engine.node_cost import (
    _TOKEN_USAGE_FIELD_MAP,
    _build_model_cost_fields,
    _build_token_usage_fields,
)
from farna.core.pipeline_engine.node_inflight import (
    _sandbox_acquire_dispatch_marker,
    _sandbox_clear_dispatch_marker,
    _sandbox_store_dispatch_marker_sandbox,
    _sandbox_store_script_lease,
)
from farna.core.pipeline_engine.node_runner_common import _log
from farna.core.pipeline_engine.sandbox_mode import sandbox_jinja_environment
from farna.core.provenance import PROVENANCE_KEY, PROVENANCE_REPORTED
from farna.floor_components import FloorComponent, require_floor_component
from farna.util.sandbox_render import TemplateRenderError, render_template

_MAX_OTEL_LOG_ATTR = 32768
_MAX_ERROR_MSG = 500


# FAR-197: bounds for the no-output.json diagnostic message. The raised
# SandboxNodeFailedError message must survive the executor's terminal-fail
# surface AFTER retries exhausted — `_sanitize_detail("Sandbox node failed
# (transient) after retries exhausted: " + msg, limit=5000)` — and the
# `runs.error_detail` Text column (widened from String(5000) by migration 0199), so every section stays small and
# the COMBINED message (sections + headers + truncation markers) stays well
# under 5000 chars. Sections are ordered by diagnostic value: the E2B log
# tail (the only place the kill reason lives) FIRST, then the captured agent
# stderr and stdout (agent errors typically sit at the END of stderr), and
# any raw bytes read back from output.json (the invalid-JSON case) LAST.
# Section caps are sized so the whole message stays under the sanitizer's
# hard cap (5000 chars) AND the executor's terminal-fail write surface
# (`_sanitize_detail(..., limit=5000)`) and the `runs.error_detail`
# Text column (widened from String(5000) by migration 0199), so the diagnostic is never truncated away.
#
# FAR-2929: the live sandbox command merges stderr into stdout
# (`(cmd) > agent.log 2>&1`), so the model-fallback log the pipeline tails
# arrives in the STDOUT section — the separately captured stderr is normally
# EMPTY on that path (it is retained only for a non-redirected provider). The
# stdout section is therefore the one that carries the fallback ladder.
#
# The section caps are sized so the WORST-CASE message (longest exit-code
# width + longest classified cause + bounded sandbox id + every section at its
# cap including a truncation marker) stays comfortably under the 5000-char
# write/read cap EVEN AFTER the two stock executor prefixes are prepended
# (`"Sandbox node failed (transient) after retries exhausted: "`, side 57, and
# the ~301-char `_attempt_capped_failure_detail` prefix). The previous caps
# summed to ~5.0 KB and clipped the read-back section; these leave headroom.
# The stdout tail is the one WIDENED section (1024 -> 2048) so it can carry a
# multi-line model-fallback ladder; the others are narrowed (log 1024 -> 832,
# stderr 1536 -> 768, read-back 512 -> 256).
_NO_OUTPUT_LOG_TAIL = 832
_NO_OUTPUT_STDERR_TAIL = 768
_NO_OUTPUT_STDOUT_TAIL = 2048
_NO_OUTPUT_RAW_SNIPPET = 256
#: Upper bound on the sandbox id rendered into a diagnostic message. E2B ids
#: are far shorter; the bound makes the worst-case message length PROVABLE
#: (an unbounded provider-controlled id would defeat the cap arithmetic).
_NO_OUTPUT_SANDBOX_ID_MAX = 128


_SANDBOX_TAIL_INTERVAL = 5.0  # seconds between sandbox log drain probes
_SANDBOX_TAIL_READ_TIMEOUT = 10.0  # per-drain probe wait_for timeout


# FAR-510: machine marker stamped on a sandbox_agent synthetic failure envelope
# (the generic-exception path). The executor's finalize-time downgrade predicate
# requires ``status == "failed"`` AND this field True. Single source of truth so
# runner and executor cannot drift.
# Persisted value: NAMESPACED on purpose. The finalize scan also inspects the
# pure agent return (``outputs_json``) for the envelope fields, so the marker
# key must be collision-resistant: a bare ``synthetic_failure`` would let an
# agent-authored ``{"status": "failed", "synthetic_failure": true}`` masquerade
# as the runner's marker and downgrade a run that should finalize complete.
# The product namespace keeps it out of the agent's business JSON. Rename the
# CONSTANT, never the string.
SYNTHETIC_FAILURE_MARKER = "farna_control_synthetic_failure"
#: Legacy key written by releases before the rebrand. Persisted node telemetry
#: (and older ``outputs_json`` rows) can still carry it, and a run can outlive a
#: rolling deploy, so the writer stamps BOTH keys (dual-write) and the finalize
#: predicate reads BOTH (dual-read) until the drop release. Do not write only
#: this key.
LEGACY_SYNTHETIC_FAILURE_MARKERS: tuple[str, ...] = ("modulo_synthetic_failure",)


def _bridge_escalation_failure_detail(exit_code: int, stdout_raw: str) -> str | None:
    """Failure detail for a loop stopped by an in-loop escalation FAR-1694 S2.

    The sandbox bridge client refuses an ``escalate``-verdict call, prints a
    ``FARNA_CONTROL_BRIDGE_ESCALATED:<json>`` marker and exits with
    ``BRIDGE_ESCALATED_EXIT_CODE``. Returns a summary-only descriptor of the
    escalation (tool / guardrail / reason — never raw args), or ``None`` when
    the run was not stopped by an escalation. FAR-1694 S3 suspends the node on
    the HOST-recorded escalation decision; this helper is the failure
    explanation for a non-host-authorised stop (a forged or stale marker
    fails the node closed rather than suspending).

    UNTRUSTED CHANNEL FAR-1694 S2 security note: both *exit_code* and the
    marker inside *stdout_raw* come from the wrapped agent's process, which can
    forge them. This helper therefore produces a human-readable failure
    EXPLANATION only — it must never gate a control decision. S3 authenticates
    the escalation channel from the host-recorded decision the agent cannot
    write before turning it into ``interrupt()``/``awaiting_human``.
    """
    if exit_code != BRIDGE_ESCALATED_EXIT_CODE:
        return None
    escalation = parse_bridge_escalation_marker(stdout_raw)
    if escalation is None:
        return None
    return f"Agent loop escalation requested — human decision required ({escalation.describe()})"


def _bounded_tail(text: str, limit: int) -> str:
    """Return the last ``limit`` chars of *text* with a clear truncation marker.

    Empty input yields "" (no marker); a short tail reads verbatim. When cut,
    a marker line naming how many chars were dropped precedes the retained
    suffix so consumers can tell truncation from a genuine short tail.
    """
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return f"...[truncated {len(text) - limit} chars]...\n{text[-limit:]}"


def _classify_no_output_cause(*, read_error: str, read_raw: str) -> str:
    """Name WHY output.json was unparseable FAR-487.

    The runner reads AND parses output.json inside ONE try block, so a JSON
    parse failure surfaces here as a ``JSONDecodeError`` read error with the
    raw bytes still captured. Classification order: a parse failure of bytes
    that were read (invalid JSON), a missing-file read error, any other read
    failure (dead sandbox, network), a successful read whose bytes parse to
    JSON null. The schema-rejection case is a DIFFERENT code path (validated
    dicts) and is not classified here. Returns "" when the evidence cannot
    classify.
    """
    if read_error:
        if "JSONDecodeError" in read_error:
            return "output.json was written but is NOT valid JSON"
        if "NotFound" in read_error or "FileNotFound" in read_error:
            return "output.json was MISSING (the agent never wrote it)"
        return f"output.json could not be read ({read_error[:200]})"
    if read_raw:
        try:
            parsed = json.loads(read_raw)
        except (ValueError, TypeError):
            return "output.json was written but is NOT valid JSON"
        if parsed is None:
            return "output.json was JSON null"
    return ""


def _build_no_output_message(
    *,
    exit_code: int,
    stdout_raw: str,
    stderr_raw: str,
    sandbox_id: str | None,
    read_raw: str = "",
    read_error: str = "",
    log_tail: str = "",
) -> str:
    """Compose the FAR-197 diagnostic for an unparseable/missing output.json.

    A compact, bounded message: a prefix naming the exit code and sandbox id,
    then a cause line naming WHY the output was unparseable (missing file /
    unreadable / invalid JSON — FAR-487), then bounded tails ordered by
    diagnostic value — the best-effort E2B log
    tail FIRST (the only place the kill reason lives), then the captured agent
    stderr and stdout (the command merges stderr into stdout with ``2>&1``, so
    the model-fallback tail normally lands in the STDOUT section and the stderr
    section is usually empty), and any raw bytes read back from output.json (the
    invalid-JSON case) LAST. Section caps are sized so the whole message stays
    under the sanitizer's hard cap (5000 chars) AND the executor's
    terminal-fail write surface (`_sanitize_detail(..., limit=5000)`) and the
    `runs.error_detail` String(5000) column, so the diagnostic — including the
    read-back section — is never truncated away. The sandbox id is bounded so
    that worst-case length is provable rather than provider-controlled.
    Downstream error-detail sanitization (``sanitize_error_text``) strips control
    chars and redacts secrets; this just keeps the WHY visible within the
    sanitizer's hard cap.
    """
    stdout_raw = str(stdout_raw)
    stderr_raw = str(stderr_raw)
    read_raw = str(read_raw)
    log_tail = str(log_tail)

    parts = [f"Sandbox agent produced no parseable output.json (exit code {exit_code})"]
    cause = _classify_no_output_cause(read_error=read_error, read_raw=read_raw)
    if cause:
        parts.append(cause)
    if isinstance(sandbox_id, str) and sandbox_id:
        parts.append(f"sandbox id: {sandbox_id[:_NO_OUTPUT_SANDBOX_ID_MAX]}")
    log_tail_cap = _bounded_tail(log_tail, _NO_OUTPUT_LOG_TAIL)
    if log_tail_cap:
        parts.append("--- sandbox log tail ---")
        parts.append(log_tail_cap)
    stderr_tail = _bounded_tail(stderr_raw, _NO_OUTPUT_STDERR_TAIL)
    if stderr_tail:
        parts.append("--- stderr tail ---")
        parts.append(stderr_tail)
    stdout_tail = _bounded_tail(stdout_raw, _NO_OUTPUT_STDOUT_TAIL)
    if stdout_tail:
        parts.append("--- stdout tail ---")
        parts.append(stdout_tail)
    read_snippet = _bounded_tail(read_raw, _NO_OUTPUT_RAW_SNIPPET)
    if read_snippet:
        parts.append(f"--- output.json read ({len(read_raw)} chars) ---")
        parts.append(read_snippet)

    return "\n".join(parts)


def _build_schema_failure_message(
    *,
    schema_exc: str,
    sandbox_id: str | None,
    stdout_raw: str,
    stderr_raw: str,
    log_tail: str = "",
) -> str:
    """Compose the FAR-780 diagnostic for an output that failed schema validation.

    Mirrors ``_build_no_output_message``'s bounded-tail shape so the raised
    retryable ``SandboxNodeFailedError`` keeps the schema-rejection reason
    (which names the rejected field — FAR-487) plus the captured agent
    stdout/stderr and the E2B log tail visible in the executor's error-detail
    surface (the message stays under the sanitizer's 5000-char hard cap).
    """
    schema_exc = str(schema_exc)
    stdout_raw = str(stdout_raw)
    stderr_raw = str(stderr_raw)
    log_tail = str(log_tail)

    parts = [f"Sandbox agent output failed declared output schema validation: {schema_exc}"]
    if isinstance(sandbox_id, str) and sandbox_id:
        parts.append(f"sandbox id: {sandbox_id[:_NO_OUTPUT_SANDBOX_ID_MAX]}")
    log_tail_cap = _bounded_tail(log_tail, _NO_OUTPUT_LOG_TAIL)
    if log_tail_cap:
        parts.append("--- sandbox log tail ---")
        parts.append(log_tail_cap)
    stderr_tail = _bounded_tail(stderr_raw, _NO_OUTPUT_STDERR_TAIL)
    if stderr_tail:
        parts.append("--- stderr tail ---")
        parts.append(stderr_tail)
    stdout_tail = _bounded_tail(stdout_raw, _NO_OUTPUT_STDOUT_TAIL)
    if stdout_tail:
        parts.append("--- stdout tail ---")
        parts.append(stdout_tail)
    return "\n".join(parts)


_secret_ref_re = _re.compile(r"^\{\{\s*secrets\.(\w+)\s*\}\}$")


async def resolve_env_var_refs(
    env_vars: dict[str, Any],
    resolver: Callable[[str], Awaitable[str | None]],
) -> dict[str, str]:
    """Resolve ``{{ secrets.KEY }}`` references in env var values.

    Non-reference values pass through unchanged. ``{{ secrets.KEY }}`` values
    are resolved via *resolver*; an UNRESOLVED reference (resolver returns
    None) is OMITTED from the returned dict with a warning naming the key
    FAR-480. It is never resolved to an empty string: an empty value would
    still reach the sandbox envs dict and CLOBBER the system-injected default
    (e.g. the host GITHUB_TOKEN), silently breaking the sandbox credential.
    Never raises.
    """
    resolved: dict[str, str] = {}
    for key, value in env_vars.items():
        m = _secret_ref_re.fullmatch(str(value))
        if m:
            secret_key = m.group(1)
            resolved_value = await resolver(secret_key)
            if resolved_value is None:
                _log.warning(
                    "env_var.secret_ref_not_found: env var %s references secret %r which could not be resolved — key omitted from sandbox envs",
                    key,
                    secret_key,
                )
                continue
            resolved[key] = resolved_value
        else:
            resolved[key] = value
    return resolved


@dataclass
class _ExecStreamOutcome:
    """What the stream wait returns on a healthy (or failed) stream end.

    Mirrors the shape the dispatch reads off the legacy command result
    (``exit_code`` / ``stdout`` / ``stderr``) plus the one thing the legacy
    handle could not express: ``stream_error``, set only when the ABC stream
    itself dropped (engine/proxy). ``exit_code`` is NEVER a fabricated zero on
    that path — it is ``-1`` (ADR 040 "Streaming parity").
    """

    exit_code: int
    stdout: str
    stderr: str
    stream_error: str | None = None


async def _wait_command_with_exec_process(
    process: Any,
    *,
    total_timeout: float,
    idle_timeout: float,
    last_activity: Callable[[], float],
    on_tick: Callable[[], Awaitable[None]] | None = None,
    tick_interval: float | None = None,
    on_stdout: Callable[[str], Awaitable[None] | None] | None = None,
    on_stderr: Callable[[str], Awaitable[None] | None] | None = None,
) -> tuple[Any, str | None]:
    """FAR-1050 R4: the idle watchdog re-expressed over ``ExecProcess``.

    The dispatch's idle watchdog over the ABC ``ExecProcess``: total-timeout
    raise, idle-window kill + ``stall_reason``, per-tick ``on_tick``, with the
    E2B ``handle.wait()`` / ``handle.kill()`` pair replaced by
    ``ExecProcess.done`` / ``ExecProcess.kill`` and the SDK's ``on_stdout`` /
    ``on_stderr`` callbacks replaced by an explicit pump over
    ``ExecProcess.chunks``.

    Invariants carried over from the legacy helper:

    - **Slice timeouts never cancel the underlying wait.** Each poll slice is
      ``asyncio.wait({done_waiter}, timeout=...)`` over ONE persistent waiter
      task; ``asyncio.wait`` neither cancels its futures on timeout nor on
      cancellation of the caller, so a slice timeout leaves the waiter (and
      the current task's ``cancelling()`` counter) untouched — the FAR-97/98
      ``cancelling()==0`` invariant the legacy shield exists to protect.
    - **Chunk order is preserved.** The pump awaits the watchdog callback for
      chunk *n* before asking the stream for chunk *n+1*, so activity
      tracking, the live-stream broker and the artifact writer see the same
      sequence the legacy callback stream delivered.
    - **No fabricated zero exit.** A stream ERROR (engine/proxy drop) or an
      end with no exit code returns ``exit_code = -1`` with ``stream_error``
      set; only a healthy stream end carries the real exit code.

    Returns ``(outcome, None)`` on a stream end, ``(None, stall_reason)``
    when the idle watchdog fired.
    """
    if tick_interval is None:
        tick_interval = _SANDBOX_TAIL_INTERVAL
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []

    # nosemgrep: create-task-without-guard — this helper is an async def, so a
    # running event loop always exists (same exclusion as the other in-module
    # task creations).
    pump = asyncio.ensure_future(_pump_exec_chunks(process, stdout_parts, stderr_parts, on_stdout=on_stdout, on_stderr=on_stderr))  # nosemgrep: create-task-without-guard
    # One persistent waiter for ``done``: reused across slices so a slice
    # timeout cancels nothing (see the invariant above).
    done_waiter = asyncio.ensure_future(process.done.wait())  # nosemgrep: create-task-without-guard
    deadline = time.monotonic() + total_timeout
    reached_done = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"command exceeded total timeout of {total_timeout:.0f}s")
            if on_tick is not None:
                await on_tick()
            _, pending = await asyncio.wait({done_waiter}, timeout=min(tick_interval, remaining))
            if not pending:
                reached_done = True
                break
            if time.monotonic() - last_activity() >= idle_timeout:
                # Kill the command so the still-running agent cannot write a
                # fabricated /home/user/output.json, then fail fast.
                await _kill_exec_process(process)
                return None, f"agent produced no output for {idle_timeout:.0f}s"
    finally:
        await _finalize_exec_wait(done_waiter, pump, reached_done=reached_done)

    return _exec_stream_outcome(process, "".join(stdout_parts), "".join(stderr_parts))


async def _invoke_stream_callback(callback: Callable[[str], Awaitable[None] | None], data: str) -> None:
    """Invoke a stream callback that may be sync or coroutine-returning."""
    # The callback contract accepts EITHER a coroutine-returning (``async def``)
    # callback or a plain synchronous one; only await when the call actually
    # returned an awaitable (the watchdog's stream callbacks are synchronous).
    result = callback(data)
    if result is not None:
        await result


async def _pump_exec_chunks(
    process: Any,
    stdout_parts: list[str],
    stderr_parts: list[str],
    *,
    on_stdout: Callable[[str], Awaitable[None] | None] | None,
    on_stderr: Callable[[str], Awaitable[None] | None] | None,
) -> None:
    """Pump ``ExecProcess.chunks`` into the buffers and the watchdog callbacks."""
    async for chunk in process.chunks:
        data = getattr(chunk, "data", "")
        if getattr(chunk, "stream", "stdout") == "stderr":
            stderr_parts.append(data)
            if on_stderr is not None:
                await _invoke_stream_callback(on_stderr, data)
        else:
            stdout_parts.append(data)
            if on_stdout is not None:
                await _invoke_stream_callback(on_stdout, data)


async def _kill_exec_process(process: Any) -> None:
    """Best-effort bounded kill of the still-running exec process."""
    try:
        await asyncio.wait_for(process.kill(), timeout=10.0)
    except Exception:
        _log.exception("sandbox_agent.idle_watchdog_kill_failed")


async def _finalize_exec_wait(done_waiter: Any, pump: Any, *, reached_done: bool) -> None:
    """Cancel the waiter and (when the stream ended) join the pump, bounded."""
    if not done_waiter.done():
        done_waiter.cancel()
    if reached_done:
        # ``done`` fires from the chunk generator's finally, one hop after the
        # LAST chunk has been fed to the watchdog callbacks — join the pump
        # (bounded) so no callback is still pending when we return.
        try:
            await asyncio.wait_for(pump, timeout=_SANDBOX_TAIL_READ_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug("sandbox_agent.stream_pump_failed", exc_info=True)
    if not pump.done():
        pump.cancel()


def _exec_stream_outcome(process: Any, stdout: str, stderr: str) -> tuple[Any, str | None]:
    """Map the exec process's terminal state to ``(outcome, None)``.

    A stream ERROR or an end with no exit code returns ``exit_code = -1`` plus
    ``stream_error``; a healthy end carries the real exit code.
    """
    error = getattr(process, "error", None)
    exit_code = getattr(process, "exit_code", None)
    if error is not None or exit_code is None:
        stream_error = str(error) if error else "stream ended without an exit code"
        _log.warning(
            "sandbox_agent.stream_error",
            extra={"stream_error": stream_error[:_MAX_ERROR_MSG]},
        )
        return (
            _ExecStreamOutcome(exit_code=-1, stdout=stdout, stderr=stderr, stream_error=stream_error),
            None,
        )
    return (
        _ExecStreamOutcome(exit_code=int(exit_code), stdout=stdout, stderr=stderr),
        None,
    )


# FAR-227: the E2B sandbox wrapper's fallback echo written to /home/user/output.json
# when the opencode session dies without producing output. It is a PLACEHOLDER,
# NOT an agent verdict — the agent never spoke; the session was interrupted. When
# this echo is detected, the node must NOT be classified as ``agent.failed``
# (a genuine self-declared verdict, non-retryable) — the session death is a
# transient sandbox infra failure, routed to the retryable ``sandbox.no_output_json``.
_SANDBOX_SESSION_LOST_SUMMARY = "No output from agent - session interrupted"


def _is_sandbox_session_lost_echo(output_json: Any) -> bool:
    """True when output.json is the E2B wrapper's fallback echo for a dead session.

    Matched on the wrapper's exact placeholder summary (and the ``error`` field
    as a secondary surface), AND on ``status == "failed"`` — the wrapper always
    writes ``"status":"failed"`` on the echo. Requiring the failed status is the
    anti-false-positive guard: a genuine agent verdict that merely MENTIONS
    session interruption (e.g. "the session was interrupted, here is what I
    completed") carries a ``summary`` without the dead-session signature, and a
    non-failed status can never be the wrapper's dead-session echo. Non-dict /
    non-matching output is never misread.
    """
    if not isinstance(output_json, dict):
        return False
    if output_json.get("status") != "failed":
        return False
    summary = output_json.get("summary")
    error = output_json.get("error")
    haystack = [s for s in (summary, error) if isinstance(s, str)]
    return any(_SANDBOX_SESSION_LOST_SUMMARY in s for s in haystack)


async def _sandbox_issue_run_credential_for_sandbox(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
    sandbox_timeout: int,
) -> IssuedRunCredential | None:
    """Issue a run-scoped Farna Control credential for this sandbox FAR-1690 slice A1.

    EVERY sandbox dispatch — script AND llm mode — issues a short-TTL,
    run-scoped runner-role API key through the :class:`CredentialIssuer` seam
    (``core.credential_issuer``). The default Farna Control-minted provider computes
    the TTL as ``max(15 min, node_timeout + 5 min)`` capped by the org max
    (default 1 hour), links the key to the run (``OrgApiKey.run_id``), and
    stamps the issuance provenance ``self_minted`` (attested — NEVER
    ``observed``).

    Fail-open: a mint failure returns ``None`` — the sandbox runs without the
    key rather than failing the dispatch. The raw secret rides on the returned
    handle only; it is NEVER logged, checkpointed, or placed in LangGraph state.
    """
    issuer = default_credential_issuer()
    issued = await issuer.issue_for_run(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        sandbox_timeout=sandbox_timeout,
    )
    if issued is not None:
        # Provenance is stamped on the run's telemetry (attested evidence), in
        # addition to the ``FARNA_CONTROL_CREDENTIAL_PROVENANCE`` env stamp applied by
        # the dispatch site.
        _emit_script_span_event(
            "credential.issued",
            {"run_id": run_id, "node_id": node_id, **issuer.describe()},
        )
    return issued


def _emit_script_span_event(name: str, attrs: dict[str, Any]) -> None:
    """Emit an OTel span event for script-mode milestones FAR-296 Phase 5a."""
    try:
        from opentelemetry import trace as _otel_trace

        _span = _otel_trace.get_current_span()
        if _span.is_recording():
            _span.add_event(name, {k: str(v)[:_MAX_OTEL_LOG_ATTR] for k, v in attrs.items()})
    except Exception:  # noqa: S110  # nosec B110 -- never fail on observability
        pass


_UNSET = object()


class _SandboxNodeOutput(NamedTuple):
    """Grouped output fields for a sandbox_agent node envelope.

    The sandbox_agent dispatch builds its ``{artifacts, output}`` envelope in
    three places (success, schema-failed, generic-exception) with subtly
    different key sets. Grouping the fields into this NamedTuple and routing
    them through ``_build_sandbox_node_envelope`` removes the triplicated dict
    construction while keeping each path's exact key presence (sentinel
    ``_UNSET`` = key omitted).
    """

    status: str
    summary: str
    exit_code: int
    wall_clock_time_ms: int
    cost_estimate_usd: float
    cost_source: Any = None
    output_json: Any = _UNSET
    agent_stdout: str = ""
    agent_stderr: str = ""
    stdout_length: int = 0
    stderr_length: int = 0
    # FAR-792: True when the captured stdout exceeded the node's effective
    # retention cap (512KB "tail" default, or stdout_max_bytes in "full"
    # mode) and the stored agent_stdout/agent_stderr were truncated. Default
    # False so honest envelopes carry no key at all (backwards-compatible).
    stdout_truncated: bool = False
    # FAR-811: when the redacted stdout exceeds the retention cap, a pointer to
    # the FULL redacted transcript in the artifact store is surfaced here
    # ({rel_path, size_bytes, sha256, stream, compression, truncated: False,
    # redacted: True}). Absent (default) = today's inline-only behaviour.
    stdout_artifact: Any = _UNSET
    # FAR-879: stdout parity — when the redacted stderr exceeds the retention
    # cap, a pointer to the FULL redacted stderr transcript in the artifact
    # store is surfaced here. Absent (default) = no stderr artifact.
    stderr_artifact: Any = _UNSET
    attempt_key: str | None = None
    changed_files: Any = _UNSET
    pr_url: Any = _UNSET
    agent_status: Any = _UNSET
    agent_outcome: Any = _UNSET
    stall_reason: Any = _UNSET
    sandbox_session_lost: Any = _UNSET
    error_type: Any = _UNSET
    error_message: Any = _UNSET
    sandbox_id: Any = _UNSET
    sandbox_log_tail: Any = _UNSET
    # FAR-800: workspace input drift detection results.  List of per-input
    # drift dicts (dest, expected_sha, final_sha, drift_detected).  Default
    # empty list; populated only when workspace inputs are configured.
    workspace_drift: Any = _UNSET
    # FAR-800: first-class run flag — True when ANY workspace input drifted.
    workspace_drift_detected: Any = _UNSET
    # FAR-510: True ONLY on the runner's synthetic failure envelopes (the
    # executor's downgrade predicate keys on this marker, never on summary
    # text). Default False so honest envelopes carry no marker key at all.
    modulo_synthetic_failure: bool = False
    # FAR-1694 S4: evidence of the human-approved capability exemption that
    # let the resumed node execute (review_id / guardrail / tool / args hash /
    # honesty boundary). Left at the _UNSET sentinel when none was granted.
    escalation_exemption: Any = _UNSET


def _format_sandbox_provider_error(exc: Exception, provider_exc_type: type | None = None) -> str:
    """Compose a run-output-safe error message, optionally enriching a typed error.

    FAR-511: a bare ``str(exc)`` may carry the HTTP status (e.g. ``400: Timeout
    cannot be greater than 1 hours``) while the provider's response body carries
    extra detail. When ``provider_exc_type`` is supplied and matches the
    exception, append the response body so ``get_run_output`` reveals the full
    provisioning failure rather than a masked "Sandbox agent execution failed".

    FAR-1050 R6: the sandbox dispatch no longer holds an e2b SDK exception —
    node_runner's direct path, and its ``SandboxException`` import, were deleted
    — so the dispatch call site passes no ``provider_exc_type``. The enrichment
    hook remains as the generic typed-provider seam (exercised by unit tests)
    rather than being removed.
    """
    msg = str(exc)[:_MAX_ERROR_MSG]
    if provider_exc_type is not None and isinstance(exc, provider_exc_type):
        response = getattr(exc, "response", None)
        if response is not None:
            body = getattr(response, "text", None)
            if not body and isinstance(response, (dict, list)):
                try:
                    body = json.dumps(response)
                except (TypeError, ValueError):
                    body = None
            if body:
                msg = f"{msg} — {body}"[:_MAX_ERROR_MSG]
    return msg


def _set_envelope_sentinels(inner: dict[str, Any], output: _SandboxNodeOutput, attrs: tuple[str, ...]) -> None:
    """Copy sentinel-gated optional fields onto the envelope inner dict.

    Each named ``output`` attribute is set under its own name ONLY when it was
    left at the ``_UNSET`` sentinel; the insertion order follows *attrs* so the
    emitted key set — and its order — is identical to the per-field ``if``
    form it replaces.
    """
    for attr in attrs:
        value = getattr(output, attr)
        if value is not _UNSET:
            inner[attr] = value


#: FAR-1780: the sandbox envelope cost/token datum fields whose values are
#: extracted from the producer's ``output.json``. DERIVED from the extraction
#: vocabularies above (the token destinations + the agent's declared cost
#: fields ``model_cost_usd`` / ``model_cost_raw_usd``) so the reported-datum
#: stamp list cannot drift from what those helpers actually emit — a key
#: lands here only if an extraction helper can emit it FROM THE REPORT.
#:
#: ``model_cost_display_usd`` / ``model_cost_clamped`` /
#: ``model_cost_out_of_band_high`` are deliberately EXCLUDED: they are
#: ENGINE-COMPUTED, never agent claims. ``_build_model_cost_fields`` writes
#: them UNCONDITIONALLY per report (the display clamp value and the explicit
#: clamp / out-of-band flags derived from the TRUE raw), so per-key presence
#: identifies nothing about the producer — stamping them would over-attest
#: engine derivations as producer claims (matching finalize.py's
#: ``_UNION_PROVENANCE_DATUM_KEYS``, which excludes exactly those three).
_SANDBOX_AGENT_COST_DATUM_FIELDS: frozenset[str] = frozenset(dst for _, dst in _TOKEN_USAGE_FIELD_MAP) | frozenset(
    {
        "model_cost_usd",
        "model_cost_raw_usd",
    }
)

#: FAR-1780: the extraction datums lifted verbatim from a parsed producer
#: ``output.json`` (the main extraction branch). For EACH datum the map
#: ``_EXTRACTED_DATUM_SOURCE_KEYS`` below names the report key it is lifted
#: from — these carry the agent's OWN report ONLY when that branch ran (llm
#: mode): script mode never extracts (its summary is engine-generated), and
#: when output.json fails to parse the builder's ``changed_files``/``pr_url``
#: are empty placeholders, not an agent report. The datum tuple is kept as
#: the declarative vocabulary (test suites and future union propagation read
#: it); the stamp loop walks the key map, which cannot name a key outside it.
_EXTRACTED_DATUM_SOURCE_KEYS: dict[str, str] = {
    "summary": "summary",
    "changed_files": "changed_files",
    "pr_url": "pr_url",
    "agent_status": "status",
    "agent_outcome": "outcome",
}
_SANDBOX_AGENT_EXTRACTION_DATUM_FIELDS: tuple[str, ...] = tuple(
    _EXTRACTED_DATUM_SOURCE_KEYS,
)


def _sandbox_summary_is_reported(output: _SandboxNodeOutput, report: dict[str, Any]) -> bool:
    """True when the envelope summary IS the producer's reported summary.

    The engine rewrites ``summary`` for a failed command or a generic
    exception, and an extraction over an empty / missing report summary is
    engine-authored — neither is an agent claim.
    """
    producer_summary = report.get("summary", "")
    return bool(producer_summary) and output.summary == producer_summary


def _sandbox_extracted_datum_is_reported(output: _SandboxNodeOutput, key: str) -> bool:
    """True when an extracted datum reflects the producer's absorbed report.

    ``agent_status`` / ``agent_outcome`` are stamped only when the extraction
    actually absorbed a string (a non-string report value, or a session-lost
    echo, leaves the engine-authored ``None``). The other extraction datums
    have no engine placeholder that can masquerade as a claim once their
    source key is present.
    """
    if key not in {"agent_status", "agent_outcome"}:
        return True
    return isinstance(getattr(output, key), str)


def _sandbox_reported_extraction_datums(output: _SandboxNodeOutput, report: dict[str, Any]) -> dict[str, Any]:
    """The extraction datums the producer's ``output.json`` actually supplied."""
    reported: dict[str, Any] = {}
    for key, source_key in _EXTRACTED_DATUM_SOURCE_KEYS.items():
        if key == "summary":
            if _sandbox_summary_is_reported(output, report):
                reported[key] = PROVENANCE_REPORTED
        elif source_key in report and _sandbox_extracted_datum_is_reported(output, key):
            reported[key] = PROVENANCE_REPORTED
    return reported


def _sandbox_reported_datum_provenance(inner: dict[str, Any], output: _SandboxNodeOutput, *, sandbox_mode: str) -> dict[str, Any]:
    """The per-datum ``provenance`` map for a sandbox_agent envelope FAR-1780.

    A sandbox envelope MIXES agent-claimed and engine-observed facts, so the
    whole-dict stamp the dispatch arm applies would over-claim
    ``exit_code`` / ``wall_clock_time_ms``. Instead the envelope types its
    agent-claimed datums ``reported`` under the ONE envelope ``provenance``
    key as a per-datum map — ``{datum_name: PROVENANCE_REPORTED}`` — leaving
    every engine-observed datum unstamped.

    Classifying *which* keys are agent-reported:

    - ``output_json`` IS the verbatim producer surface — always reported when
      present, in every sandbox mode (script mode's parsed output included:
      it is still the substrate's own report).
    - the extraction keys are reported ONLY in llm mode (``sandbox_mode ==
      "llm"`` — the validated LLM-mode value; legacy builders passing no mode
      keep their unstamped key set) AND the producer's report actually wrote
      each datum's SOURCE key (the ``_EXTRACTED_DATUM_SOURCE_KEYS`` map —
      e.g. ``agent_status`` is lifted from the report's ``status`` key, so a
      literal ``"agent_status"`` report key stamps nothing under it) —
      ``changed_files``/``pr_url`` defaults for an omitted key (``[]`` /
      ``""``) and the absorbed status keys' engine-None (a non-string report
      value, or a session-lost echo the extraction refuses to absorb) are
      engine placeholders, not agent claims. ``summary`` additionally ONLY
      when the envelope's summary value IS the one extracted from the
      producer's ``output.json``. Two substitutions produce an engine value:
      the failed-node substitution replaces an empty extracted summary with
      ``command_error`` / "Sandbox agent command failed", and the generic
      exception envelope stamps the ``SANDBOX_AGENT_FAILED_SUMMARY``
      constant — in both the envelope value differs from (or the extraction
      found nothing in) ``output.json``, so neither is agent-reported.
    - the cost/token fields are reported per-key presence: those extraction
      helpers emit a key only for a real producer report (an unproven zero is
      never written), so presence alone identifies an agent claim. The three
      ENGINE-COMPUTED cost annotations (``model_cost_display_usd``,
      ``model_cost_clamped``, ``model_cost_out_of_band_high``) are explicitly
      NOT in this set — they are written UNCONDITIONALLY per report
      (display clamp + flags derived from the TRUE raw), so presence never
      identifies an agent claim for them.

    Engine-observed or engine-derived keys (``status``, ``exit_code``,
    ``wall_clock_time_ms``, ``cost_estimate_usd``, ``agent_stdout``/stderr and
    their lengths/artifacts, ``error_*``, ``sandbox_*``, ``stall_reason``,
    ``workspace_drift*``, ``provider``/``via_provider``) are deliberately NOT
    stamped — stamping them would attest Farna Control's own measurements as producer
    claims (the taxonomy's over-claim failure mode).
    """
    reported: dict[str, Any] = {}
    if output.output_json is not _UNSET:
        reported["output_json"] = PROVENANCE_REPORTED
    if sandbox_mode == "llm" and isinstance(output.output_json, dict):
        reported.update(_sandbox_reported_extraction_datums(output, output.output_json))
    reported.update(dict.fromkeys(_SANDBOX_AGENT_COST_DATUM_FIELDS & set(inner), PROVENANCE_REPORTED))
    return reported


def _build_sandbox_node_envelope(
    *,
    node_id: str,
    output: _SandboxNodeOutput,
    exclude_from_output: frozenset[str] = frozenset(),
    provider: str = "",
    via_provider: bool = False,
    sandbox_mode: str = "",
    legacy_format: bool = False,
) -> dict[str, Any]:
    """Assemble a sandbox_agent node envelope from grouped output fields.

    NEW FORMAT (default, legacy_format=False): Returns a split envelope with
    three top-level keys:
      - ``output``: the PURE agent return (``output_json`` for sandbox_agent)
      - ``telemetry``: exhaustive telemetry (what ``split_node_output`` extracts
        as telemetry for sandbox_agent)
      - ``artifacts``: the ``[{node_id, status, output}]`` accumulator entry.
        This is NOT the split channel — it is the LangGraph state channel the
        ``_pipeline_state_reducer`` CONCATENATES into ``state["artifacts"]`` so
        the state readers that resolve a node by id keep working: HITL
        gate-check resolution (``_resolve_gate_check_target`` / FAR-311),
        DAG-ancestor work-item-ref folding (``_fold_ancestor_emission_refs`` /
        FAR-795) and the evidence probes. Dropping it from the return silently
        emptied those for every graph downstream of a sandbox node FAR-130.
        Its ``output`` carries the FULL inner field set; ``split_node_output``
        keys on the ``output``+``telemetry`` channels, never on the artifact,
        so the accumulator is never re-split or double-counted.

    LEGACY FORMAT (``legacy_format=True``): Returns the legacy envelope shape
    ``{artifacts: [{node_id, status, output}], output}``. TEST-SUPPORT ONLY —
    production callers never pass ``legacy_format=True``; it exists so the
    executor/finalize tests can build pre-split legacy envelopes to exercise
    the read-side fallbacks. The artifact's inner ``output`` carries the FULL
    field set; the top-level ``output`` is the reduced telemetry view that
    omits ``output_json`` and ``exit_code`` plus any caller-supplied
    artifact-only keys.

    FAR-1050 (ADR 040 "Flag and revert observability"): passing a non-empty
    ``provider`` stamps BOTH the resolved tier and the provider-routing
    state (``via_provider``) onto the envelope, which the P1b splitter folds
    into ``node_telemetry_json`` verbatim — every run is then attributable
    to provider-mediated execution. Both keys are emitted together. The
    ``FARNA_CONTROL_E2B_VIA_PROVIDER`` flag ``via_provider`` once reported was
    RETIRED by FAR-1050 R6 (PR #1033) — the provider path is unconditional —
    so the key is a historical attribution field; callers that pass no tier
    (the Bundled Runner route) get neither, so their envelope key set is
    unchanged.

    FAR-1780: passing ``sandbox_mode`` (the node's validated sandbox mode)
    lets the builder type the envelope's agent-claimed datums. When the
    reported-datum map is non-empty it is stamped under the ONE envelope
    ``provenance`` key into BOTH views (see
    :func:`_sandbox_reported_datum_provenance` for the per-datum rules).
    Callers that pass no mode get no stamp (builder-level tests construct
    partial envelopes that way); the production paths always pass it.
    """
    # Build the full inner dict (same as before)
    inner: dict[str, Any] = {
        "status": output.status,
        "summary": output.summary,
        "exit_code": output.exit_code,
        "wall_clock_time_ms": output.wall_clock_time_ms,
        "cost_estimate_usd": output.cost_estimate_usd,
        **_build_model_cost_fields(output.cost_source),
        **_build_token_usage_fields(output.cost_source),
    }
    if provider:
        inner["provider"] = provider
        inner["via_provider"] = bool(via_provider)
    _set_envelope_sentinels(inner, output, ("output_json",))
    inner["agent_stdout"] = output.agent_stdout
    inner["agent_stderr"] = output.agent_stderr
    inner["stdout_length"] = output.stdout_length
    inner["stderr_length"] = output.stderr_length
    if output.stdout_truncated:
        inner["stdout_truncated"] = True
    _set_envelope_sentinels(inner, output, ("stdout_artifact", "stderr_artifact"))
    _set_envelope_sentinels(inner, output, ("changed_files", "pr_url", "agent_status", "agent_outcome"))
    if output.stall_reason is not _UNSET and output.stall_reason:
        inner["stall_reason"] = output.stall_reason
    if output.sandbox_session_lost is not _UNSET and output.sandbox_session_lost:
        inner["sandbox_session_lost"] = True
    # FAR-800: surface managed workspace-input drift detection on the envelope.
    # Left at the ``_UNSET`` sentinel when no workspace inputs were configured,
    # so the key set is unchanged for every other node type.
    _set_envelope_sentinels(
        inner,
        output,
        (
            "error_type",
            "error_message",
            "sandbox_id",
            "sandbox_log_tail",
            "workspace_drift",
            "workspace_drift_detected",
            "escalation_exemption",
        ),
    )
    if output.modulo_synthetic_failure:
        inner[SYNTHETIC_FAILURE_MARKER] = True
        # Dual-write: an older release may finalize a run this release wrote,
        # and it reads only the legacy key. Both are persisted until R3.
        for _legacy_marker in LEGACY_SYNTHETIC_FAILURE_MARKERS:
            inner[_legacy_marker] = True
    inner["attempt_key"] = output.attempt_key
    # FAR-1780: type every agent-claimed datum in the envelope ``reported``
    # under the ONE envelope ``provenance`` key (a per-datum map) — the
    # extracted cost/token fields, the verbatim ``output_json`` and the LLM
    # extraction keys. Engine-observed keys stay unstamped. The stamp rides
    # BOTH views: the full artifact output AND the reduced telemetry view
    # (and, after the P1b split, ``node_telemetry_json``), so every surface
    # rendering or persisting a BYO value sees its class.
    reported = _sandbox_reported_datum_provenance(inner, output, sandbox_mode=sandbox_mode)
    if reported:
        inner[PROVENANCE_KEY] = reported

    # The pure return for sandbox_agent is output_json (from the artifact)
    pure_return = output.output_json if output.output_json is not _UNSET else None

    # The new-format telemetry channel is the exhaustive ``inner`` field set
    # minus the pure return (``output_json``). The comprehension already
    # carries every other key — including the ``excluded`` ones — so no
    # follow-up ``telemetry.update`` is needed (an earlier one re-added the
    # same values as a dead no-op).
    telemetry = {k: v for k, v in inner.items() if k != "output_json"}

    # ``excluded`` names the keys the LEGACY outer view omits; it is unused by
    # the new-format return below.
    excluded = frozenset(("output_json", "exit_code")) | exclude_from_output

    if legacy_format:
        # Legacy format: {artifacts: [...], output: outer}
        outer = {key: value for key, value in inner.items() if key not in excluded}
        return {
            "artifacts": [{"node_id": node_id, "status": output.status, "output": inner}],
            "output": outer,
        }

    # New split format: {output: pure_return, telemetry: telemetry}. The
    # ``artifacts`` accumulator rides alongside so LangGraph's state reducer
    # still concatenates this node into ``state["artifacts"]`` (gate-check
    # resolution, ancestor ref folding, evidence probes) — see the docstring.
    return {
        "output": pure_return,
        "telemetry": telemetry,
        "artifacts": [{"node_id": node_id, "status": output.status, "output": inner}],
    }


def _host_provider_credentials(
    *,
    sandbox_mode: str,
    runner_bindings: dict[str, str] | None,
) -> dict[str, str]:
    host_provider_credentials: dict[str, str] = dict(runner_bindings or {})
    if sandbox_mode != "script":
        host_opencode_key = os.environ.get("FARNA_CONTROL_OPENCODE_API_KEY", "")
        if host_opencode_key:
            host_provider_credentials.setdefault("FARNA_CONTROL_OPENCODE_API_KEY", host_opencode_key)
    return host_provider_credentials


def _validate_host_provider_credentials(
    *,
    sandbox_mode: str,
    host_provider_credentials: dict[str, str],
) -> None:
    unsupported_targets = sorted(name for name in host_provider_credentials if name not in PROVIDER_UPSTREAM_URLS)
    if unsupported_targets:
        raise EgressBrokerBindingUnsupportedError(f"runner binding target env var(s) {unsupported_targets} have no mediated egress broker provider endpoint; bind a supported provider credential (for example OPENCODE_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY) or remove the binding")
    if sandbox_mode == "script" and host_provider_credentials:
        raise EgressBrokerBindingUnsupportedError("script-mode sandbox cannot receive a runner binding credential (the job container never receives provider keys); remove the runner binding or use a mediated model-capable sandbox")


def validate_runner_binding_targets(
    *,
    sandbox_mode: str,
    runner_bindings: dict[str, str] | None,
) -> None:
    """Fail closed on unmediable runner bindings before workspace provisioning."""
    _validate_host_provider_credentials(
        sandbox_mode=sandbox_mode,
        host_provider_credentials=_host_provider_credentials(sandbox_mode=sandbox_mode, runner_bindings=runner_bindings),
    )


def _required_agent_trace_field(trace_config: dict[str, Any], field_name: str) -> str:
    """Read one required agent-trace setting, failing loud when it is absent."""
    value = trace_config.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise AgentTraceUnavailableError(f"agent tracing is enabled but the destination setting {field_name!r} is missing")
    return value.strip()


@contextlib.asynccontextmanager
async def _org_session_context(session_factory: Callable[..., Any]) -> AsyncIterator[Any]:
    """Open an org-RLS transaction from a sync-or-async session factory.

    ``async_sessionmaker()`` returns a session context manager directly; some
    dispatcher seams supply an async factory returning one. Both shapes are
    entered here so the trace resolver works on every dispatch path (including
    test fakes) without duplicating the session lifecycle.
    """
    factory_result = session_factory()
    if inspect.isawaitable(factory_result):
        factory_result = await factory_result
    async with factory_result as session, session.begin():
        yield session


async def _read_org_otel_config_best_effort(
    session_factory: Callable[..., Any],
    org_uuid: uuid.UUID,
) -> dict[str, Any] | None:
    """Read the org's OTel config; a DB outage logs and degrades to default-off.

    Observability enrichment is additive: a settings-read failure must not fail
    every dispatch in the fleet. It is NOT silent — the warning names the org
    and the exception class, and tracing stays off for this dispatch.
    """
    from farna.db.crud.observability import get_otel_config
    from farna.db.rls import set_rls_org

    try:
        async with _org_session_context(session_factory) as session:
            await set_rls_org(session, org_uuid)
            return await get_otel_config(session, org_uuid)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.agent_trace.settings_read_failed",
            extra={"org_id": str(org_uuid)},
            exc_info=True,
        )
        return None


async def _resolve_agent_trace_credentials(
    session_factory: Callable[..., Any],
    org_uuid: uuid.UUID,
    public_key_ref: str,
    secret_key_ref: str,
) -> tuple[str, str]:
    """Resolve the two Langfuse vault refs under the org RLS context.

    Fail closed with the typed AgentTraceUnavailableError — the error carries
    only the vault key name (via CredentialReferenceError) and never a value.
    """
    from farna.core.secrets_backend import (
        CredentialReferenceError,
        create_secrets_backend,
        is_secret_ref,
        resolve_credential,
    )
    from farna.db.rls import set_rls_org
    from farna.settings import get_settings

    for field_name, reference in (("public_key_ref", public_key_ref), ("secret_key_ref", secret_key_ref)):
        if not is_secret_ref(reference):
            raise AgentTraceUnavailableError(f"agent trace setting {field_name!r} must be a secretref:// vault reference")
    try:
        async with _org_session_context(session_factory) as session:
            await set_rls_org(session, org_uuid)
            backend = create_secrets_backend(fernet_key=get_settings().fernet_key, session=session)
            public_key = await resolve_credential(backend, public_key_ref)
            secret_key = await resolve_credential(backend, secret_key_ref)
    except asyncio.CancelledError:
        raise
    except CredentialReferenceError as exc:
        raise AgentTraceUnavailableError(f"agent trace credentials could not be resolved: {exc}") from None
    except Exception as exc:
        raise AgentTraceUnavailableError(f"agent trace credentials could not be resolved ({type(exc).__name__})") from None
    return public_key, secret_key


async def _read_org_slug_best_effort(
    session_factory: Callable[..., Any],
    org_uuid: uuid.UUID,
) -> str | None:
    """Read the organisation slug for the optional ``farna:instance`` trace tag.

    Best-effort: the slug is an optional discovery aid, so a read failure logs a
    warning and returns ``None`` rather than failing the dispatch. The slug is
    non-secret and is never logged with a credential.
    """
    from sqlalchemy import select

    from farna.db.models.organisation import Organisation
    from farna.db.rls import set_rls_org
    from farna.db.soft_delete import include_soft_deleted

    try:
        async with _org_session_context(session_factory) as session:
            await set_rls_org(session, org_uuid)
            result = await session.execute(include_soft_deleted(select(Organisation.slug).where(Organisation.id == org_uuid)))
            slug = result.scalar_one_or_none()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.agent_trace.instance_slug_read_failed",
            extra={"org_id": str(org_uuid)},
            exc_info=True,
        )
        return None
    return slug.strip() if isinstance(slug, str) and slug.strip() else None


async def _resolve_agent_trace_payload(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
    attempt_key: str | None,
    node_def: dict[str, Any],
    sandbox_mode: str,
) -> LangfuseDestination | None:
    """Resolve an org's opt-in Langfuse trace destination for one dispatch.

    Returns ``None`` when tracing is off (the default, or when no org DB context
    exists to read the setting). When the org HAS enabled a destination but the
    dispatch cannot honour it — non-OpenCode harness, malformed settings,
    unresolvable vault reference — raises the typed AgentTraceUnavailableError
    rather than silently sending nothing.

    The organisation slug is read best-effort for the optional
    ``farna:instance=<slug>`` tag; an unreadable or unusable slug omits the tag
    and never fails the dispatch.
    """
    if session_factory is None:
        return None
    try:
        org_uuid = uuid.UUID(str(org_id))
    except (ValueError, AttributeError, TypeError):
        _log.warning(
            "sandbox_agent.agent_trace.invalid_org_context",
            extra={"org_id": org_id},
        )
        return None
    config = await _read_org_otel_config_best_effort(session_factory, org_uuid)
    if not isinstance(config, dict):
        return None
    trace_config = config.get("agent_trace")
    if not isinstance(trace_config, dict) or trace_config.get("enabled") is not True:
        return None
    provider = str(trace_config.get("provider") or "").strip().lower()
    if provider != "langfuse":
        raise AgentTraceUnavailableError(f"agent tracing provider {provider!r} is not supported (only 'langfuse')")
    base_url = _required_agent_trace_field(trace_config, "host")
    _required_agent_trace_field(trace_config, "project_id")
    public_key_ref = _required_agent_trace_field(trace_config, "public_key_ref")
    secret_key_ref = _required_agent_trace_field(trace_config, "secret_key_ref")
    supported, reason = node_supports_opencode_trace(node_def, sandbox_mode)
    if not supported:
        raise AgentTraceUnavailableError(f"agent tracing is enabled for this organisation but node {node_id!r} cannot be traced: {reason}")
    public_key, secret_key = await _resolve_agent_trace_credentials(session_factory, org_uuid, public_key_ref, secret_key_ref)
    instance_slug = await _read_org_slug_best_effort(session_factory, org_uuid)
    attempt = attempt_number_from_attempt_key(attempt_key)
    tags = build_agent_trace_tags(run_id=run_id, node_id=node_id, attempt=attempt, instance=instance_slug)
    return LangfuseDestination(
        base_url=base_url,
        public_key=public_key,
        secret_key=secret_key,
        tags=tags,
    )


def _build_sandbox_envs(
    *,
    run_id: str,
    pipeline_id: str,
    org_id: str,
    input_json: str,
    sandbox_mode: str,
    env_vars_extra: dict[str, str],
    runner_bindings: dict[str, str] | None = None,
    sandbox_timeout: int | None = None,
    provider_type: str | None = None,
    node_id: str | None = None,
    mediated_egress: MediatedEgress | None = None,
    agent_trace: LangfuseDestination | None = None,
) -> dict[str, str]:
    """Compose the sandbox envs dict with a per-run broker token and no provider key.

    System env vars are set first and ``env_vars_extra`` merges after them;
    the broker token and mediated proxy variables are set last so node
    ``env_vars`` cannot override them. Script mode does not auto-inject the
    host GitHub PAT. Runner bindings are
    provider credentials: they stay host-side on the egress broker keyed by the
    minted per-run token, and the container receives only the broker token and
    audience. Any provider credential found in the environment fails closed.

    A mediated dispatch also receives a separate general egress token inside
    its proxy variables. Those are set last, so node ``env_vars`` cannot
    redirect them; the internal job network is what enforces the route.

    When the organisation opted into agent tracing, ``agent_trace`` supplies the
    resolved Langfuse destination: its credentials are placed in
    ``LANGFUSE_PUBLIC_KEY`` / ``LANGFUSE_SECRET_KEY`` / ``LANGFUSE_BASE_URL`` and
    the OpenCode observability plugin (with farna correlation tags) is merged
    into the final ``OPENCODE_CONFIG_CONTENT`` (after the egress-helper config,
    so both the provider routing and the plugin survive). Those keys are set
    after ``env_vars_extra`` so a node cannot redirect the org's destination.
    """
    require_floor_component(FloorComponent.EGRESS_MEDIATOR)
    sandbox_envs: dict[str, str] = {
        "FARNA_CONTROL_RUN_ID": run_id,
        "FARNA_CONTROL_PIPELINE_ID": pipeline_id,
        "FARNA_CONTROL_ORG_ID": org_id,
        "FARNA_CONTROL_INPUT_PAYLOAD": input_json,
    }
    host_provider_credentials = _host_provider_credentials(sandbox_mode=sandbox_mode, runner_bindings=runner_bindings)
    if sandbox_mode != "script":
        sandbox_envs["GITHUB_TOKEN"] = os.environ.get("GITHUB_DOGFOOD_PAT_ALL", "") or os.environ.get("GITHUB_DOGFOOD_PAT_WR", "") or os.environ.get("GITHUB_TOKEN", "")
    sandbox_envs.update(env_vars_extra)
    assert_no_provider_credentials_in_container(
        environment=sandbox_envs,
        secret_values=host_provider_credentials.values(),
    )
    _validate_host_provider_credentials(
        sandbox_mode=sandbox_mode,
        host_provider_credentials=host_provider_credentials,
    )
    broker_env = build_container_egress_env(
        run_id=run_id,
        org_id=org_id,
        ttl_seconds=resolve_egress_token_ttl(sandbox_timeout),
        provider_credentials=host_provider_credentials or None,
        node_id=node_id,
    )
    sandbox_envs.update(broker_env)
    if mediated_egress is not None:
        sandbox_envs.update(
            build_mediated_proxy_env(
                mediated_egress,
                run_id=run_id,
                org_id=org_id,
                node_id=node_id,
                ttl_seconds=resolve_egress_token_ttl(sandbox_timeout),
            )
        )
    if sandbox_mode != "script" and host_provider_credentials:
        broker_proxy_base = build_egress_broker_proxy_base_url(run_id, resolve_egress_broker_base_url(provider_type))
        sandbox_envs[EGRESS_BROKER_URL_ENV] = broker_proxy_base
        existing_opencode_config = sandbox_envs.get("OPENCODE_CONFIG_CONTENT")
        sandbox_envs["OPENCODE_CONFIG_CONTENT"] = build_opencode_egress_config(
            broker_proxy_base_url=broker_proxy_base,
            token=broker_env[EGRESS_BROKER_TOKEN_ENV],
            existing_content=existing_opencode_config if isinstance(existing_opencode_config, str) else None,
            credential_env_names=host_provider_credentials.keys(),
        )
    if agent_trace is not None:
        sandbox_envs[LANGFUSE_PUBLIC_KEY_ENV] = agent_trace.public_key
        sandbox_envs[LANGFUSE_SECRET_KEY_ENV] = agent_trace.secret_key
        sandbox_envs[LANGFUSE_BASE_URL_ENV] = agent_trace.base_url
        existing_trace_content = sandbox_envs.get("OPENCODE_CONFIG_CONTENT")
        try:
            sandbox_envs["OPENCODE_CONFIG_CONTENT"] = build_opencode_trace_config(
                existing_trace_content if isinstance(existing_trace_content, str) else None,
                OPENCODE_TRACE_PLUGIN_SPEC,
                agent_trace.tags,
            )
        except OpenCodeTraceConfigError as exc:
            raise AgentTraceUnavailableError(f"agent trace plugin could not be applied: {exc}") from None
    return sandbox_envs


def _render_sandbox_prompt_and_command(  # NOSONAR S3776 - one inline Jinja render step; its per-arm except clauses are the documented legacy-command contract
    *,
    state: dict[str, Any],
    node_def: dict[str, Any],
    sandbox_mode: str,
    agent_command: str,
    agent_prompt_template: str,
    run_context: dict[str, Any],
    raw_input: Any,
    run_id: str,
    node_id: str,
) -> tuple[str, str] | dict[str, Any]:
    """Render the sandbox prompt + agent_command, or a ``skipped`` result.

    Returns ``(rendered_prompt, rendered_agent_command)`` on success, or the
    executor's ``skipped`` result dict when a template references missing input
    fields (the caller returns it verbatim). Behaviour is unchanged from the
    former in-body block; extracted from ``_sandbox_agent_impl`` only.
    """
    # FAR-436: context_scope — the sandbox agent's run_context VIEW (the keys
    # fed to the prompt + agent_command templates) is allowlist-gated to the
    # node's need-to-know set. Internal control keys are always preserved by
    # filter_run_context_scope (_CONTEXT_ALWAYS_KEPT). Absent scope = legacy.
    _node_cap = node_def.get("capability_scope") or {}
    scoped_run_context = filter_run_context_scope(run_context, _node_cap.get("context_scope"))
    scoped_state = dict(state)
    scoped_state["run_context"] = scoped_run_context

    # FAR-296 mode split: llm mode renders the prompt + agent_command through
    # the SandboxedEnvironment; script mode runs script_command VERBATIM —
    # no Jinja render of the command, no prompt, no template_vars.
    if sandbox_mode == "script":
        rendered_prompt: str = ""
        rendered_agent_command = agent_command
    else:
        # Validate the node's RESOLVED parameter dict before it reaches the
        # template (same gate as the agent path). Raised BEFORE the render's
        # TypeError->"skipped" handler, so a wrong-typed or missing required
        # value fails the node with a typed error instead of a skipped node that
        # reports exit code 0.
        guard_resolved_parameters(node_def, node_id=node_id)
        env = sandbox_jinja_environment()
        template_vars: dict[str, Any] = {
            "state": scoped_state,
            "run_context": scoped_run_context,
            "input": raw_input,
        }
        resolved = node_def.get("_resolved_parameters")
        if isinstance(resolved, dict):
            template_vars["parameter"] = resolved

        # FAR-1743 / ADR 037 rev 2 (EXPERIMENTAL): the top-level `{{ model }}`
        # template variable — the dedicated resolution channel. The value is
        # interpolated from the SNAPSHOT (baked `_resolved_model`), with the
        # run's frozen `_run_overrides.model` folded in pre-dispatch (run
        # override wins). Render is interpolation, NEVER resolution: no
        # registry read here, and `input.model` is neither read nor written
        # (caller input keeps its own meaning; provenance stays intact).
        # Reads the full run_context, not the context_scope-filtered view —
        # the fold-in is a product mechanism, not a user template key.
        _model_value = effective_model_template_value(node_def, run_context)
        if _model_value is not None:
            template_vars["model"] = _model_value
        elif node_def.get("model_class"):
            # Fail closed (D3) BEFORE any sandbox work: an opted-in node with
            # no resolved model must not render `{{ model }}` as empty and
            # dispatch a sandbox on a blank --model. The normal path bakes at
            # mint (fail-closed there); this backstop catches a snapshot whose
            # bake is missing (e.g. an edit-kind snapshot consumed by a run).
            raise ValueError(f"sandbox_agent node '{node_id}' declares model_class {node_def.get('model_class')!r} but no model was resolved at snapshot mint (no baked _resolved_model and no run-override model) — refusing to dispatch pre-sandbox (ADR 037 D3)")

        try:
            rendered_prompt = render_template(env, agent_prompt_template, context=template_vars, label="Prompt template")
        except TemplateRenderError as e:
            # Only a missing input reference degrades to an explicit skip; every
            # other typed render failure (bad syntax, a pathological template, or
            # the rendered-output cap) is a hard node failure.
            if not isinstance(e.cause, (jinja2.UndefinedError, TypeError)):
                raise
            _log.warning("Prompt template UndefinedError for run %s: %s", run_id, e)
            return {
                "status": "skipped",
                "summary": f"Skipped: prompt template references missing input fields ({e})",
                "agent_stdout": "",
                "agent_stderr": "",
                "exit_code": 0,
            }

        # Render agent_command through the same SandboxedEnvironment +
        # template vars as the prompt, so the LLM model (or any other
        # command flag) can be a per-run / per-parameter value (e.g.
        # ``--model {{ input.model }}`` for A/B testing). A command with NO
        # ``{{ }}`` templates renders to itself unchanged — backward
        # compatible with every existing pipeline.
        try:
            rendered_agent_command = render_template(env, agent_command, context=template_vars, label="agent_command template")
        except TemplateRenderError as e:
            if isinstance(e.cause, (jinja2.UndefinedError, TypeError)):
                _log.warning(
                    "agent_command template UndefinedError for run %s node %s: %s",
                    run_id,
                    node_id,
                    e,
                )
                return {
                    "status": "skipped",
                    "summary": f"Skipped: agent_command template references missing input fields ({e})",
                    "agent_stdout": "",
                    "agent_stderr": "",
                    "exit_code": 0,
                }
            if isinstance(e.cause, jinja2.TemplateSyntaxError):
                # Legacy commands that contain Jinja-like syntax without being
                # valid templates (e.g. ``${{ }}`` shell fragments or an unclosed
                # ``{{``) predate #1291 and must keep running verbatim.
                # Rendering them as templates would crash the run with an
                # uncaught TemplateSyntaxError.
                _log.warning(
                    "agent_command is not a valid template for run %s node %s; using verbatim: %s",
                    run_id,
                    node_id,
                    e,
                )
                rendered_agent_command = agent_command
            else:
                raise
        if not rendered_agent_command.strip():
            raise ValueError(f"sandbox_agent node '{node_id}' rendered agent_command is empty after template resolution — a sandbox agent cannot run an empty command")
    return rendered_prompt, rendered_agent_command


@dataclass(frozen=True)
class _SandboxExecContext:
    """The dispatch-wide bindings the sandbox exec helpers used to close over.

    ``_sandbox_agent_impl`` previously defined five nested async helpers
    (``_acquire_dispatch_marker``, ``_store_dispatch_marker_sandbox``,
    ``_store_script_lease``, ``_issue_run_credential_for_sandbox``,
    ``_clear_dispatch_marker``) that captured its locals by closure. They are
    hoisted to module level and take this frozen context instead, so the same
    values are passed explicitly.

    Field use per helper (each reads only this subset):
      * acquire        — session_factory, claim_lease, org_id, run_id, node_id, provider
      * store marker   — session_factory, claim_lease, org_id, run_id, attempt_key, provider
      * script lease   — session_factory, claim_lease, org_id, run_id, attempt_key, provider
      * run credential — session_factory, org_id, run_id, node_id, sandbox_timeout
      * clear marker   — session_factory, claim_lease, org_id, run_id

    ``attempt_key`` is the one LATE-BOUND field: it is produced by the fenced
    acquire inside the dispatch ``try`` and is ``None`` before that. The caller
    therefore rebuilds the context with ``_dc_replace`` the moment the acquire
    returns, which reproduces the former closure's late binding exactly (the
    two store helpers saw ``None`` only if the acquire never succeeded).
    """

    session_factory: Callable[..., Any] | None
    org_id: str
    run_id: str
    node_id: str
    claim_lease: str | None
    sandbox_timeout: int
    provider: str
    attempt_key: str | None = None


async def _exec_acquire_dispatch_marker(ctx: _SandboxExecContext) -> str | None:
    """D8 atomic dispatch gate + marker FAR-594: capacity check and the
    dispatch reservation commit in ONE transaction — own-row fenced lock,
    per-org advisory lock (flag-on), lock-free count over the
    running-only marker population, then the fenced marker UPDATE. The
    marker carries the tier (``provider``/``written_at``). Applied to
    EVERY sandbox_agent dispatch regardless of sandbox_mode (the
    pre-D8 script-only racy pre-gate is REPLACED by this).

    Returns the attempt key on success, ``None`` when denied
    (superseded / not running — no sandbox may be created). Raises
    :class:`SandboxCapacityExceededError` (retryable, ``capacity.org``)
    when at capacity or the lock degraded. Fail-open on any other DB
    error: the marker is still written best-effort in its own
    transaction, then the sandbox provisions.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    return await _sandbox_acquire_dispatch_marker(
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        node_id=ctx.node_id,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_store_dispatch_marker_sandbox(
    sandbox_id_value: str | None,
    ctx: _SandboxExecContext,
) -> None:
    """Persist the real sandbox id onto the runs row after a successful create.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    await _sandbox_store_dispatch_marker_sandbox(
        sandbox_id_value,
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        attempt_key=ctx.attempt_key,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_store_script_lease(ctx: _SandboxExecContext) -> None:
    """FAR-296 Phase 2 fencing lease: record the script-mode execution claim.

    Reuses the EXISTING ``runs.sandbox_dispatch_state`` machinery — no
    parallel lease store. Persists ``{"state": "script_executing",
    "attempt_key": ...}`` IMMEDIATELY BEFORE ``sandbox.commands.run``, so
    the durable marker proves "the script PROCESS started (execution
    claimed, completion marker pending)". Fenced on the claim token +
    status so a superseded original cannot stamp a lease on a successor's
    row. Fail-open (no session factory / claim lease / org) — the lease
    is a safety backstop, never a correctness dependency.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    await _sandbox_store_script_lease(
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        attempt_key=ctx.attempt_key,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_issue_run_credential_for_sandbox(
    ctx: _SandboxExecContext,
) -> IssuedRunCredential | None:
    """Issue a short-TTL run-scoped credential for this sandbox FAR-1690 A1.

    Returns the issued credential handle (secret + issuance provenance), or
    None when issuance is unavailable/failed (fail-open — the sandbox runs
    without the key rather than failing the dispatch). The raw secret is
    returned to the caller only, which injects it into the sandbox envs —
    it is NEVER logged, checkpointed, or placed in LangGraph state.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    return await _sandbox_issue_run_credential_for_sandbox(
        session_factory=ctx.session_factory,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        node_id=ctx.node_id,
        sandbox_timeout=ctx.sandbox_timeout,
    )


async def _exec_clear_dispatch_marker(ctx: _SandboxExecContext) -> None:
    """Fenced marker clear and independent grant revocation.

    A superseded original (token rotated by a successor) must not clear
    the successor's dispatch marker / sandbox id; grant revocation is a
    separate failure-isolated teardown step that runs even if marker clearing
    fails.
    """
    clear_error: BaseException | None = None
    try:
        await _sandbox_clear_dispatch_marker(
            session_factory=ctx.session_factory,
            claim_lease=ctx.claim_lease,
            org_id=ctx.org_id,
            run_id=ctx.run_id,
        )
    except asyncio.CancelledError as exc:  # NOSONAR S7497 - deferred re-raise after grant-revocation cleanup
        clear_error = exc
    except Exception as exc:
        clear_error = exc
    try:
        from farna.core.agent_bundle_grants import revoke_agent_bundle_grants_for_attempt_with_factory

        await revoke_agent_bundle_grants_for_attempt_with_factory(
            ctx.session_factory,
            org_id=ctx.org_id,
            run_id=ctx.run_id,
            attempt_id=ctx.attempt_key,
            reason="node_completed",
        )
    except asyncio.CancelledError as exc:  # NOSONAR S7497 - deferred re-raise after grant-revocation cleanup
        if clear_error is None:
            clear_error = exc
    except Exception:
        _log.warning(
            "sandbox_agent.agent_bundle_grant_revoke_failed",
            extra={"node_id": ctx.node_id, "run_id": ctx.run_id},
            exc_info=True,
        )
    if clear_error is not None:
        raise clear_error


async def _exec_issue_agent_bundle_bootstrap(
    ctx: _SandboxExecContext,
    *,
    agent_version_id: str | None,
) -> Any:
    """Mint a bundle grant and return its isolated fetch channel, if pinned."""
    from farna.core.agent_bundle_grants import prepare_agent_bundle_bootstrap

    return await prepare_agent_bundle_bootstrap(
        session_factory=ctx.session_factory,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        node_id=ctx.node_id,
        attempt_id=ctx.attempt_key,
        agent_version_id=agent_version_id,
        sandbox_timeout=ctx.sandbox_timeout,
        provider_type=ctx.provider,
    )
