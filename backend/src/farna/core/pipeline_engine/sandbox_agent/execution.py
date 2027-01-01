"""Sandbox-agent execution cluster moved from :mod:`node_runner` FAR-3163).

Moved verbatim out of :mod:`node_runner` (slice 9): the sandbox execution phase
helpers (runtime build, policy application, command preparation and execution,
stream capture, output.json read/parse and unusable-output rejection), together
with the tightly-coupled runtime state / watchdog / stall-detector types and
constants they construct and read.

No behaviour change: the command quoting/escaping, log-redirect wrapping,
stall/timeout detection and kill-before-read evidence ordering, output.json
read/parse, unusable-output rejection, exit-code interpretation and sandbox
policy application semantics are byte-for-byte the code that lived in
:mod:`node_runner` and must stay that way.

Dependency direction: this module imports only ``farna.core`` boundaries and
sibling modules and never from :mod:`node_runner` - that would reintroduce the
cycle this extraction exists to remove. ``node_runner`` re-imports and
re-exports every name here, so its intra-module references and the test
monkeypatch strings that target ``...node_runner.<name>`` keep resolving for
call sites that stay in ``node_runner``.
"""

import asyncio
import difflib
import json
import re as _re
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

if TYPE_CHECKING:
    from farna.core.artifacts.streaming import StreamingArtifactWriter
    from farna.core.artifacts.writer import ArtifactWriter
    from farna.core.pipeline_engine.node_provider_seams import _ProviderMediatedHandle
    from farna.core.runtime_provider import RuntimeProvider

from farna.core.agent_event_evidence import _event_part
from farna.core.check_engine import CheckEngine
from farna.core.credential_issuer import RUN_CREDENTIAL_PROVENANCE_ENV, assert_run_broker_token_mintable
from farna.core.egress_broker import EgressTokenMintDeniedError, assert_no_provider_credentials_in_container
from farna.core.guardrails.loop_intercept import (
    EscalationExemption,
    HostEscalation,
    LoopEscalationRequiredError,
    LoopInterceptConfig,
)
from farna.core.pipeline_engine import node_provider_seams as _provider_seams
from farna.core.pipeline_engine.event_broker import RunEventBroker, get_registry
from farna.core.pipeline_engine.node_cost import (
    _attach_recovered_token_usage,
    _is_real_number,
)
from farna.core.pipeline_engine.node_inflight import SupersededNodeError
from farna.core.pipeline_engine.node_markers import (
    _normalize_marker_text,
    _RawOutputMarkerRequest,
    _retain_raw_output_marker,
)
from farna.core.pipeline_engine.node_runner_common import (
    _MAX_ARTIFACT_LOG,
    _SANDBOX_LOG_PATH,
    _log,
    _path_matches_any_glob,
    _redact_raw_output,
)
from farna.core.pipeline_engine.node_sandbox_commands import (
    _MAX_ERROR_MSG,
    _NO_OUTPUT_STDERR_TAIL,
    _SANDBOX_TAIL_INTERVAL,
    _SANDBOX_TAIL_READ_TIMEOUT,
    _bounded_tail,
    _bridge_escalation_failure_detail,
    _build_no_output_message,
    _build_sandbox_envs,
    _emit_script_span_event,
    _exec_issue_agent_bundle_bootstrap,
    _exec_issue_run_credential_for_sandbox,
    _exec_store_script_lease,
    _resolve_agent_trace_payload,
    _SandboxExecContext,
    _wait_command_with_exec_process,
)
from farna.core.pipeline_engine.retry_policy import NO_OUTPUT_TRANSIENT_SIGNAL_ATTR
from farna.core.pipeline_engine.sandbox_errors import SandboxNodeFailedError
from farna.core.runtime_provider import ProviderCapabilityUnsupportedError
from farna.db.rls import set_rls_org


class ScriptModeError(Exception):
    """Base for FAR-296 Phase 2 script-mode TERMINAL faults.

    Script mode is exactly-once: once the script PROCESS has started (the
    fencing lease is claimed), re-dispatching could double-execute a
    side-effecting script, so every post-claim fault is TERMINAL — the executor
    must never fenced-reset / retry these. ``SandboxNodeFailedError`` (the
    retryable sandbox-infra failure) is deliberately NOT a parent — the two
    retryability classes must be disjoint so the executor's retry machinery can
    never confuse them.
    """


class ScriptSideEffectUnknownError(ScriptModeError):
    """The script process was terminated mid-execution with exit undetermined.

    Raised on a timeout / budget / watchdog kill while the process is alive or
    its exit is undetermined — the side effect may or may not have happened, so
    this maps to the never-retryable ``script.side_effect_unknown`` code and is
    treated as needs-human.
    """


class ScriptInvalidOutputError(ScriptModeError):
    """The script-mode output was invalid after the process started (post-claim).

    Raised for invalid / oversized / unparseable output.json AFTER the script
    process started — maps to the never-retryable ``script.invalid_output``
    code. Re-dispatching is forbidden (exactly-once).
    """


class ScriptBudgetKilledError(ScriptModeError):
    """The script's sandbox was killed by the platform-side resource-cap
    killer FAR-296 Phase 3b-3). Post-claim, TERMINAL (never retryable)."""


def _script_budget_killed_message(node_id: str) -> str:
    """Message for a platform-side budget kill (ScriptBudgetKilledError).

    Covers BOTH kill sources: the resource-cap killer FAR-296 Phase 3b-3) and
    the wall-clock spend budget killer FAR-296 Phase 4a).
    """
    return f"Script-mode sandbox exceeded its budget (resource limits or wall-clock spend) for node '{node_id}' — killed by platform-side runtime killer"


_OUTPUT_READ_TIMEOUT = 30.0  # max seconds to wait for sandbox output after command times out


_SANDBOX_IO_TIMEOUT = 30.0  # max seconds for a single sandbox file read/write
# Max seconds of agent OUTPUT silence before treating the command as stalled
# FAR-97). Raised 300 -> 600 by FAR-1088: the probe-success heartbeat touch
# that used to refresh liveness every ~5s is now on its own `connection`
# channel, so the bound is a genuine output-silence window; 600s sits at 2.2x
# the measured max inter-output gap across Branch Fixer runs (268.8s). Must
# stay comfortably below the node `timeout_seconds` cap (3300s).
#
# FAR-1088 scope: this window is a KILL bound only for STREAMING nodes
# (``sandbox_mode != "script"``) — the 600s figure was measured on
# LLM-agent runs, whose output is expected to stream. A script-mode node
# keeps ``connection`` in ``last_activity()`` unconditionally (see
# ``_StallDetector.expect_streaming``), so for a healthy-but-quiet script
# (docker pull, pnpm/uv install, buffered builds/tests redirecting stdout to
# agent.log) the effective bound is the node's own total ``timeout_seconds``;
# this window applies to script mode only once the probes themselves die —
# never as a false-stall kill of a legitimately silent buffered child.
_SANDBOX_IDLE_TIMEOUT = 600.0
_STREAM_FLUSH_INTERVAL = 1.0  # min seconds between live stdout/stderr chunk publishes per node FAR-98)


def _wrap_sandbox_command_with_log_redirect(wrapped_cmd: str, log_path: str) -> str:
    """Group the sandbox command in a subshell and redirect all output to log_path.

    Newline-safe FAR-651): the opening paren and closing paren each sit on
    their OWN line. An inline wrap (`( {cmd} ) > log`) appends ` ) > log` to
    the command's final line — which breaks any command whose final line must
    stand alone, notably a heredoc terminator without a trailing newline
    (`PYFAR647 ) > log` never matches the bare delimiter → unterminated
    heredoc → bash exit 2 → the agent never runs). A command that already
    ends with a newline just gains a harmless blank line before the paren.

    This is the POSIX-container-shaped wrap used by E2B/Docker/Kubernetes.
    A provider that declares ``sandbox_shell_argv`` (the OS-sandboxed local
    runner) supplies its own shell + log redirect instead — see
    :func:`_sandbox_command_argv_for_provider`.
    """
    return f"(\n{wrapped_cmd}\n) > {log_path} 2>&1"


def _sandbox_map_exec_environment(provider: Any, provider_ref: str, environment: dict[str, str]) -> dict[str, str]:
    mapper = getattr(provider, "map_sandbox_env", None)
    if callable(mapper):
        mapped: dict[str, str] = mapper(provider_ref, environment)
        return mapped
    return environment


def _sandbox_command_argv_for_provider(
    provider: Any,
    provider_ref: str,
    *,
    wrapped_command: str,
    raw_command: str,
    log_path: str,
) -> list[str]:
    builder = getattr(provider, "sandbox_shell_argv", None)
    if callable(builder):
        argv: list[str] = builder(provider_ref, raw_command, log_path=log_path)
        return argv
    mapped = _provider_seams._map_agent_command_for_provider(provider, provider_ref, wrapped_command)
    return ["bash", "-c", mapped]


# FAR-296 Phase 3b-3: platform-side resource-cap killer cadence. The killer
# polls sandbox.get_metrics() once every N _tick invocations; _tick runs every
# _SANDBOX_TAIL_INTERVAL (5s), so 6 ticks = a 30s poll cadence.
_SANDBOX_BUDGET_POLL_INTERVAL_TICKS = 6
# Bounds for the killer's get_metrics / kill calls (never let the SDK hang a
# tick forever; the shield keeps SDK internal tasks alive).
_SANDBOX_METRICS_POLL_TIMEOUT = 10.0
_SANDBOX_KILL_TIMEOUT = 15.0
# FAR-212 PR B: per-host DNS resolution bound for the selected-mode egress
# allowlist (the iptables rules bind concrete IPs, never DNS names).
_SANDBOX_EGRESS_RESOLVE_TIMEOUT = 5.0


async def _resolve_egress_allowlist(
    egress_allowlist: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Pre-resolve selected-mode egress allowlist hostnames to IPv4 addresses.

    iptables rules can only match numeric addresses, not DNS names, so node_runner
    resolves each allowlisted host before the policy step builds the rules. The
    resolution is BEST-EFFORT and FAIL-CLOSED: a host that cannot be resolved is
    simply left without a ``_resolved_ip`` key, and the resulting iptables rule
    for it falls through to the raw hostname (which iptables cannot match, so the
    host stays denied). Combined with the ``allow_internet_access=False`` sandbox
    flag, an unresolved host is unreachable — never accidentally opened. Hosts
    that are already numeric are passed through untouched. Entries carry the
    resolved address under ``_resolved_ip`` (never a secret — just a public IP).
    """
    if not egress_allowlist:
        return egress_allowlist

    async def _resolve_one(entry: dict[str, Any]) -> dict[str, Any]:
        host = entry.get("host")
        if not isinstance(host, str) or not host:
            return entry
        if _re.match(r"^[\d.]+$", host) or ":" in host:
            return entry
        try:
            infos = await asyncio.wait_for(
                asyncio.to_thread(
                    socket.getaddrinfo,
                    host,
                    None,
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                ),
                timeout=_SANDBOX_EGRESS_RESOLVE_TIMEOUT,
            )
        except Exception:
            # Unresolvable host -> no rule -> host stays denied (fail-closed).
            return entry
        if infos:
            ip = infos[0][4][0]
            return {**entry, "_resolved_ip": ip}
        return entry

    return [await _resolve_one(e) for e in egress_allowlist]


# D3 drain-probe bound: the E2B files API has NO offset/range read (only
# path/format/user/timeout), so every drain re-transfers the whole log — O(n)
# per tick, O(n^2) total on a long agent run. Bounding the retained/processed
# window to the last _MAX_DRAIN_WINDOW bytes keeps per-tick memory + slicing
# constant (and matches the artifact cap, so nothing is lost that would have
# survived the artifact truncation anyway). Absolute file offsets (from
# get_info size) drive the new-bytes slice, so window truncation can neither
# lose nor double-emit — the emitted chunk is always a suffix of the file.
_MAX_DRAIN_WINDOW = _MAX_ARTIFACT_LOG


def _agent_produced_a_step(raw_output: str | None) -> bool:
    """True when the retained agent stream carries at least one ``step_finish``.

    The opencode CLI emits one JSONL ``step_finish`` event per completed model
    step, so its PRESENCE is the evidence that the agent actually ran before it
    died (the FAR-2929 incident showed exactly one step, then an exit). An
    empty / non-agent stream proves nothing ran.

    Parsed through the shared leaf's ``_event_part`` guard rather than a local
    ``json.loads``: a pathologically nested line makes ``json.loads`` raise
    ``RecursionError`` (a ``RuntimeError``, NOT a ``ValueError``), and this runs
    while the transient signal is being attached BEFORE the typed
    ``SandboxNodeFailedError`` is raised — an uncaught ``RecursionError`` there
    would replace the real failure. ``_event_part`` already treats a
    ``RecursionError`` as an unusable line, so the typed failure survives.
    Bounded and fail-open: non-str input, malformed lines and non-dict payloads
    are all skipped and this never raises.
    """
    if not isinstance(raw_output, str):
        return False
    return any(_event_part(line) is not None for line in raw_output.splitlines())


def _attach_no_output_transient_signal(
    exc: BaseException,
    *,
    stdout_raw: str | None,
    elapsed_seconds: float | None,
    sandbox_timeout: int | None,
) -> None:
    """Record the raw transient evidence on a no-output failure FAR-2929).

    The retry policy owns the THRESHOLD (what counts as "well inside the node
    budget"); this records the raw measurements so the policy can decide:
    whether the agent completed at least one step, and the fraction of the node
    budget the attempt consumed (``elapsed / sandbox_timeout``). Attached with
    ``setattr`` because ``sandbox_errors`` is a deliberately dependency-free
    shared module (its exception is imported by the API layer), the same
    pattern FAR-1994 uses for recovered token usage.

    Fail-open: an unknown elapsed time or a non-positive budget records
    ``budget_fraction = None``, which the policy reads as NOT transient — the
    deterministic cap stays.
    """
    fraction: float | None = None
    if isinstance(elapsed_seconds, (int, float)) and not isinstance(elapsed_seconds, bool) and isinstance(sandbox_timeout, int) and not isinstance(sandbox_timeout, bool) and sandbox_timeout > 0:
        fraction = max(0.0, float(elapsed_seconds) / float(sandbox_timeout))
    setattr(
        exc,
        NO_OUTPUT_TRANSIENT_SIGNAL_ATTR,
        {
            "partial_step": _agent_produced_a_step(stdout_raw),
            "budget_fraction": fraction,
        },
    )


class _StallDetector:
    """Per-channel liveness tracking for the sandbox_agent idle watchdog FAR-306).

    Stall detection is OPT-IN tooling layered on top of the default heartbeat
    (real-output) channels. Each *channel* (heartbeat, connection, log-growth,
    stdout-delta, filesystem) tracks its own last-activity timestamp. The
    watchdog fires only when ALL *enabled* channels have been silent for
    ``stall_timeout_seconds``.

    ``last_activity()`` returns the most recent activity across all enabled
    channels, which is what the idle watchdog compares against the stall
    window — with ONE mode switch FAR-1088), scoped to STREAMING nodes
    (``expect_streaming=True``, the ``sandbox_mode != "script"`` default —
    see :func:`_configure_stall_detector` for the discriminator):

    - **Connection fallback (no output seen yet):** while the run has never
      produced real output, the probe-success ``connection`` channel
      participates. A node whose ``agent.log`` never grows (a silent command,
      or nothing writing the log at all) is therefore NOT stalled
      unconditionally — a healthy connection keeps it alive up to the node's
      own total ``timeout_seconds``, and only a DEAD connection (probes
      failing) lets the silence window trip. Per-node
      ``stall_timeout_seconds`` keeps its semantics: it still bounds
      connection-death silence exactly as it bounded the pre-FAR-1088
      heartbeat.
    - **Output-exclusivity (output seen, STREAMING nodes only):** the first
      recorded touch of any non-``connection`` channel flips the mode. From
      then on ``connection`` is EXCLUDED from ``last_activity()``, so a
      successful probe can no longer mask genuine output silence — the
      FAR-1088 stall-detector kill. This is the behaviour the 600s window was
      measured for (LLM-agent runs whose output is EXPECTED to stream).

    **Script mode (``expect_streaming=False``) keeps the connection channel
    unconditionally**, before AND after first output FAR-1088 scope fix): a
    script-mode command redirects its stdout to ``agent.log``, so only log
    growth refreshes output-liveness and a block-buffered child
    (``docker pull``, ``pnpm``/``uv install``, a buffered test run) can be
    silent far longer than any output window. For those workloads the
    pre-FAR-1088 rule stands — connection liveness participates in
    ``last_activity()`` at all times, so a healthy-but-quiet script node is
    bounded by its node's own total ``timeout_seconds``, never by the silence
    window (the 600s window only bites once probes themselves die).

    **Never-output streaming node (F5, intended):** a streaming node that
    NEVER emits a single output event is held alive by the ``connection``
    fallback for its whole life — the silence window cannot fire while
    probes succeed. Its ONLY bound is the node's total ``timeout_seconds``
    (the wall-clock/total-timeout raise in the wait loop), not
    ``stall_timeout_seconds``. That is deliberate: "output never started" is
    indistinguishable from "slow start", and killing it early would be a
    false stall; the node deadline is the honest backstop.

    With ``enable_heartbeat=False`` (strict) the ``connection`` channel is
    never enabled, so behaviour is exactly the pre-FAR-1088 strict contract:
    log-growth/output silence alone governs (a probe touch was already a
    no-op on the disabled channel).

    Channels are registered explicitly via ``enable(channel)`` so that a channel
    the user has not opted into never counts as a silent channel (which would
    otherwise break the all-channels-silent rule for a default run).
    """

    def __init__(self, now: Callable[[], float] | None = None, *, expect_streaming: bool = True) -> None:
        self._now: Callable[[], float] = now or time.monotonic
        self._activity: dict[str, float] = {}
        self._enabled: set[str] = set()
        self._output_seen = False
        # FAR-1088 scope: only a STREAMING workload (``sandbox_mode !=
        # "script"``) drops ``connection`` after first output; a quiet
        # script-mode workload keeps connection liveness permanently.
        self._expect_streaming = expect_streaming

    def enable(self, channel: str) -> None:
        """Mark a channel as active. Enabling seeds its baseline so a brand-new
        channel does not look "already stalled" the instant the run starts."""
        self._enabled.add(channel)
        self._activity.setdefault(channel, self._now())

    def disable(self, channel: str) -> None:
        """Remove a channel from the active set (e.g. heartbeat opt-out)."""
        self._enabled.discard(channel)

    @property
    def enabled(self) -> set[str]:
        return set(self._enabled)

    def touch(self, channel: str) -> None:
        """Record activity on a channel. Ignored for a channel that is not
        enabled (so a stray probe never resurrects a disabled channel)."""
        if channel in self._enabled:
            self._activity[channel] = self._now()
            if channel != "connection":
                # FAR-1088: the first REAL output event (log growth, stream
                # chunk, opt-in detector) ends the connection-fallback mode —
                # for STREAMING nodes only; the flag is consulted only when
                # ``expect_streaming`` (see last_activity()).
                self._output_seen = True

    def last_activity(self) -> float:
        """Most recent activity across all enabled channels FAR-1088 modes).

        Before the run's first real output the ``connection`` channel counts
        (see the class docstring — a never-output node must not be stalled
        unconditionally). Once output has been seen on a STREAMING node
        (``expect_streaming=True``), ``connection`` is excluded:
        output-liveness governs exclusively. Script mode
        (``expect_streaming=False``) never excludes it — a quiet, block-buffered
        script stays alive on connection liveness alone, pre-FAR-1088 style.

        With no enabled channels there is nothing to stall on — return ``now``
        so the watchdog never fires (belt-and-braces against a misconfigured
        node with every detector disabled).
        """
        if not self._enabled:
            return self._now()
        if self._expect_streaming and self._output_seen:
            return max(self._activity[channel] for channel in self._enabled if channel != "connection")
        return max(self._activity[channel] for channel in self._enabled)


def _delta_ratio(prev: str, new: str) -> float:
    """Fraction of ``new`` that differs from ``prev`` (0.0..1.0).

    Absolute-growth semantics for the stdout-delta detector: a chunk counts as
    meaningful activity when it is substantially different from the previous
    chunk (spinner noise like a repeating cursor or progress bar is near-zero).
    The first chunk always counts as activity (caller handles the None case).
    """
    if prev == new:
        return 0.0
    if not new:
        return 0.0
    if not prev:
        return 1.0
    return 1.0 - difflib.SequenceMatcher(None, prev, new).ratio()


@dataclass(frozen=True)
class _WatchdogWallClock:
    """Wall-clock spend budget + node-start monotonic time FAR-296 Phase 4a).

    Bundled so ``_SandboxWatchdog.__init__`` does not take a separate parameter
    for each loosely-related timing input.
    """

    budget_seconds: int | None
    start_time: float


@dataclass(frozen=True)
class _WatchdogWatchConfig:
    """Opt-in stall-detector watch inputs FAR-306).

    Bundled so ``_SandboxWatchdog.__init__`` takes ONE parameter for the
    loosely-related watch inputs (log path / globs / stdout-delta ratio) rather
    than three.
    """

    log_path: str | None
    globs: list[str]
    percentage_delta: float | None


class _SandboxWatchdog:
    """Per-run sandbox watchdog + live-streaming state FAR-310 chunk 2b-2)."""

    def __init__(
        self,
        *,
        sandbox: "_ProviderMediatedHandle | None",
        stall: _StallDetector,
        node_id: str,
        run_id: str,
        watch: _WatchdogWatchConfig,
        resource_limits: dict[str, Any] | None,
        sandbox_mode: str,
        stream_broker: RunEventBroker | None,
        drained_chunks: list[str],
        wall_clock: _WatchdogWallClock,
        drain_window_bytes: int | None = None,
        provider_type: str | None = None,
    ) -> None:
        if sandbox is None:
            raise RuntimeError("Sandbox was not created before use")
        self._sandbox = sandbox
        # FAR-1050 R2b: provider ref for the ABC file-I/O probes — the
        # ABC addresses a workspace by dispatch sandbox id, not by SDK handle.
        self._sandbox_ref: str | None = getattr(sandbox, "sandbox_id", None) or None
        # FAR-1051: the run's bound profile provider type, threaded into every
        # ABC probe below so a Kubernetes dispatch probes ITS provider (the
        # probes fail open and would otherwise always resolve the legacy E2B
        # route, leaving a kubernetes dispatch with a permanently failing
        # connection-liveness probe — i.e. a healthy node read as stalled).
        self._provider_type = provider_type
        # FAR-1051 follow-up: the dispatch's OWN already-resolved provider,
        # assigned post-construction by ``_sandbox_agent_impl`` (same pattern
        # as ``_artifact_writer`` — keeps __init__ param count stable). When
        # set, every probe below borrows it instead of building a fresh
        # hub+provider per tick (a per-tick build leaked a client per probe;
        # a borrowed handle is closed once, by the dispatch's finally). When
        # ``None`` (direct construction / legacy route) the probe builds its
        # own and closes it, exactly as the seam documents.
        self._dispatch_provider: "RuntimeProvider | None" = None  # noqa: UP037 - quotes needed: no `from __future__`
        self._stall = stall
        self._node_id = node_id
        self._run_id = run_id
        self._watch_log_path = watch.log_path
        self._watch_globs = watch.globs
        self._resource_limits = resource_limits
        self._sandbox_mode = sandbox_mode
        self._stdout_ratio = watch.percentage_delta
        self._stream_broker = stream_broker
        self._stream_enabled = isinstance(stream_broker, RunEventBroker)
        self._drained_chunks = drained_chunks
        self._activity: dict[str, Any] = {"last": time.monotonic()}
        self._stdout_prev: str | None = None
        self._drain_offset = 0
        self._drained_len = 0
        self._watch_log_prev_size: int | None = None
        self._fs_state: dict[str, tuple[Any, int]] = {}
        self._fs_last_stat = 0.0
        self._fs_min_stat_interval = 2.0
        self._budget_killed = False
        self._budget_check_ticks = 0
        # FAR-1050 R4 follow-up: one-shot latch for the "caps not enforced"
        # warning (ADR 040 metrics gap) — logged once per watchdog (i.e. once
        # per node dispatch), not once per budget poll tick.
        self._resource_gap_logged = False
        # FAR-296 Phase 4a: wall-clock spend budget. The watchdog's tick checks
        # the elapsed wall-clock against this budget and kills the sandbox when
        # exceeded (script mode only). ``start_time`` is the monotonic clock at
        # node start so the elapsed measurement survives the provisioning phase.
        self._wallclock_budget_seconds = wall_clock.budget_seconds
        self._start_time = wall_clock.start_time
        # FAR-792: the drain window scales with the per-node retention cap in
        # full mode so the retained tail can actually reach the configured
        # ``stdout_max_bytes`` (a 512KB drain window would starve a 5MB cap).
        # Defaults to the legacy ``_MAX_DRAIN_WINDOW`` (512KB) bound.
        self._drain_window = drain_window_bytes or _MAX_DRAIN_WINDOW
        # FAR-582: optional artifact writer for full stdout/stderr side-car files.
        # Assigned post-construction to keep __init__ param count under 13 (S107).
        self._artifact_writer: "ArtifactWriter | None" = None  # noqa: UP037
        # FAR-844: optional streaming artifact writer for incremental stdout
        # capture during drain. Assigned post-construction like _artifact_writer.
        self._streaming_writer: "StreamingArtifactWriter | None" = None  # noqa: UP037

    @property
    def budget_killed(self) -> bool:
        return self._budget_killed

    def stream_chunk(self, chunk: str, stream: str) -> None:
        broker = self._stream_broker
        if not self._stream_enabled or not isinstance(broker, RunEventBroker):
            return
        now = time.monotonic()
        buf_key = f"{stream}_buf"
        buf = self._activity.setdefault(buf_key, [])
        if chunk:
            buf.append(chunk)
        if not buf:
            return
        if now - self._activity.get("last_stream_ts", 0.0) < _STREAM_FLUSH_INTERVAL:
            return
        payload: dict[str, Any] = {
            "node_id": self._node_id,
            "chunk": _redact_raw_output("".join(buf)),
            "ts": int(now * 1000),
        }
        buf.clear()
        self._activity["last_stream_ts"] = now
        try:
            event = broker.publish(
                "node.stdout_chunk" if stream == "stdout" else "node.stderr_chunk",
                payload,
            )
            payload["seq"] = event.seq
        except RuntimeError:
            # Broker already closed (run finalised) — stop streaming.
            return
        except Exception:
            _log.exception(
                "sandbox_agent.stream_publish_failed",
                extra={"node_id": self._node_id, "run_id": self._run_id},
            )

    def touch_stdout(self, chunk: str) -> None:
        if self._stdout_ratio is None:
            return
        prev = self._stdout_prev
        self._stdout_prev = chunk
        if prev is None or _delta_ratio(prev, chunk) > self._stdout_ratio:
            self._stall.touch("stdout")

    def on_stdout(self, chunk: str) -> None:
        self._stall.touch("heartbeat")
        self.touch_stdout(chunk)
        self.stream_chunk(chunk, "stdout")
        # FAR-582: append to the side-car artifact writer (uncapped).
        if self._artifact_writer is not None:
            self._artifact_writer.append(chunk, "stdout")

    def on_stderr(self, chunk: str) -> None:
        self._stall.touch("heartbeat")
        self.stream_chunk(chunk, "stderr")
        # FAR-582: append to the side-car artifact writer (uncapped).
        if self._artifact_writer is not None:
            self._artifact_writer.append(chunk, "stderr")

    async def drain_sandbox_log(self) -> None:
        # Probe failed (log file not created yet, sandbox connection
        # unresponsive). Do NOT refresh liveness — the idle watchdog
        # treats a prolonged probe failure as a genuine stall.
        try:
            info = await asyncio.wait_for(
                _provider_seams._get_info_via_provider(
                    self._sandbox_ref,
                    _SANDBOX_LOG_PATH,
                    provider_type=self._provider_type,
                    borrowed_provider=self._dispatch_provider,
                ),
                timeout=_SANDBOX_TAIL_READ_TIMEOUT,
            )
            # FAR-1088: a successful get_info proves only that the sandbox
            # CONNECTION is responsive — it is NOT agent output. Record it on
            # the dedicated `connection` channel: while the node has not yet
            # produced any real output this is the liveness fallback (so a
            # node whose log never grows is not stalled unconditionally), and
            # once output has been seen the channel drops out of
            # `last_activity()` entirely — a healthy connection can no longer
            # mask output silence (the FAR-1088 stall-detector kill). With
            # enable_heartbeat=False (strict) the channel is not enabled, so
            # this touch remains the FAR-306 no-op it always was.
            self._stall.touch("connection")
            size = int(getattr(info, "size", 0) or 0)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info(
                "sandbox_agent.log_drain_probe_failed",
                extra={"node_id": self._node_id},
                exc_info=True,
            )
            return
        if size <= self._drain_offset:
            return
        try:
            content = await asyncio.wait_for(
                _provider_seams._read_file_via_provider(
                    self._sandbox_ref,
                    _SANDBOX_LOG_PATH,
                    provider_type=self._provider_type,
                    borrowed_provider=self._dispatch_provider,
                ),
                timeout=_SANDBOX_TAIL_READ_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception(
                "sandbox_agent.log_drain_failed",
                extra={"node_id": self._node_id},
            )
            return
        text = content if isinstance(content, str) else bytes(content).decode("utf-8", "replace")
        # Capture the pre-truncation content length BEFORE the window
        # bound below: ``full_len`` is the authoritative absolute end
        # of the file as READ this tick. The probe ``size`` (get_info)
        # is taken before the read and can lag it when the agent
        # appends between probe and read.
        full_len = len(text)
        # D3 trailing-window bound: the E2B files API has no range
        # read, so the full log was transferred again above. Only the
        # last ``self._drain_window`` bytes are retained/processed —
        # bounded per-tick memory and slicing on a multi-MB log.
        # ``full_len`` (what the read actually returned) is the
        # authoritative absolute file length; ``window_start`` is the
        # absolute offset the retained slice begins at, and the
        # new-bytes slice is computed against it, so truncation never
        # loses or double-emits (the emitted chunk is always a
        # suffix). Deriving ``window_start`` from the STALE probe
        # ``size`` instead of ``full_len`` shifts the retained slice
        # left and permanently drops the first (full_len - size)
        # bytes of new in-window content.
        window = self._drain_window
        if len(text) > window:
            text = text[-window:]
        window_start = max(full_len - len(text), 0)
        emit_start = max(self._drain_offset, window_start)
        new = text[emit_start - window_start :] if emit_start < full_len else ""
        if new:
            self._drained_chunks.append(new)
            self._drained_len += len(new)
            # FAR-844: feed new bytes to the streaming writer for incremental
            # artifact capture. The writer enforces the byte cap and computes
            # SHA256 incrementally — no full-string assembly needed.
            if self._streaming_writer is not None:
                try:
                    self._streaming_writer.write(new)
                except Exception:
                    _log.debug(
                        "sandbox_agent.streaming_writer_write_failed",
                        extra={"node_id": self._node_id},
                    )
            self.stream_chunk(new, "stdout")
            # Actual agent-log growth is real progress: refresh the
            # output channel (always active, the strict-mode signal),
            # the heartbeat (when enabled), and feed the stdout-delta
            # detector FAR-306).
            self._stall.touch("output")
            self._stall.touch("heartbeat")
            self.touch_stdout(new)
            self._trim_drained_chunks()
        # Self-correcting drain offset: ``full_len`` (what this tick's
        # read returned) can exceed the STALE probe ``size`` when the
        # agent appends between probe and read. Advancing to the max
        # keeps the no-double-emit invariant — the next tick starts
        # where THIS tick's emitted bytes actually ended, not where
        # the probe saw the file.
        self._drain_offset = max(self._drain_offset, full_len)

    def _trim_drained_chunks(self) -> None:
        """Bound retained memory to the drain window.

        Drops the oldest chunks once the accumulated log exceeds the window,
        then clamps the head chunk to the window so the in-memory total can
        never grow past ``self._drain_window``.
        """
        while self._drained_len > self._drain_window and len(self._drained_chunks) > 1:
            dropped = self._drained_chunks.pop(0)
            self._drained_len -= len(dropped)
        if self._drained_len > self._drain_window and self._drained_chunks:
            self._drained_chunks[0] = self._drained_chunks[0][-self._drain_window :]
            self._drained_len = len(self._drained_chunks[0])

    async def probe_log_growth(self) -> None:
        try:
            info = await asyncio.wait_for(
                _provider_seams._get_info_via_provider(
                    self._sandbox_ref,
                    self._watch_log_path,
                    provider_type=self._provider_type,
                    borrowed_provider=self._dispatch_provider,
                ),
                timeout=_SANDBOX_TAIL_READ_TIMEOUT,
            )
            size = int(getattr(info, "size", 0) or 0)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info(
                "sandbox_agent.watch_log_probe_failed",
                extra={"node_id": self._node_id, "path": self._watch_log_path},
                exc_info=True,
            )
            return
        if self._watch_log_prev_size is not None and size > self._watch_log_prev_size:
            self._stall.touch("log_growth")
        self._watch_log_prev_size = size

    async def probe_filesystem(self) -> None:
        now = time.monotonic()
        if now - self._fs_last_stat < self._fs_min_stat_interval:
            return
        self._fs_last_stat = now
        matches: Any
        try:
            matches = await asyncio.wait_for(
                _provider_seams._list_fs_entries_via_provider(
                    self._sandbox_ref,
                    "/",
                    watch_log_path=self._watch_log_path,
                    watch_globs=self._watch_globs,
                    provider_type=self._provider_type,
                    borrowed_provider=self._dispatch_provider,
                ),
                timeout=_SANDBOX_TAIL_READ_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info(
                "sandbox_agent.watch_fs_probe_failed",
                extra={"node_id": self._node_id},
                exc_info=True,
            )
            return
        try:
            entries = matches if isinstance(matches, list) else list(getattr(matches, "files", []) or [])
        except Exception:
            _log.info("sandbox_agent.watch_fs_list_invalid", extra={"node_id": self._node_id})
            return
        changed = False
        seen: set[str] = set()
        for entry in entries:
            if self._track_fs_entry(entry, seen):
                changed = True
        if self._prune_missing_paths(seen):
            changed = True
        if changed:
            self._stall.touch("filesystem")

    def _track_fs_entry(self, entry: Any, seen: set[str]) -> bool:
        """Track one watch-glob fs entry; True when its stat changed or it is new."""
        path = getattr(entry, "path", None) or getattr(entry, "name", None)
        if not isinstance(path, str):
            return False
        if path == _SANDBOX_LOG_PATH or (self._watch_log_path and path == self._watch_log_path):
            return False
        if _path_matches_any_glob(path, self._watch_globs):
            seen.add(path)
            key = (getattr(entry, "mtime", None), int(getattr(entry, "size", 0) or 0))
            if path in self._fs_state and self._fs_state[path] != key:
                return True
            self._fs_state[path] = key
        return False

    def _prune_missing_paths(self, seen: set[str]) -> bool:
        """Drop previously-seen paths that no longer match; True when any were pruned."""
        missing = set(self._fs_state) - seen
        for prev_path in missing:
            del self._fs_state[prev_path]
        return bool(missing)

    def _log_resource_caps_gap_once(self, reason: str) -> None:
        """Explicit, once-per-dispatch warning that resource caps are NOT enforced.

        Shared by both gap shapes — a handle with no ``get_metrics``
        surface at all, and a provider whose ABC default refused the
        primitive — so an operator sees ONE clear warning naming the gap
        per node dispatch, never the generic "metrics unavailable"
        traceback (which reads as a transient SDK hiccup) and never once
        per poll tick.
        """
        if self._resource_gap_logged:
            return
        self._resource_gap_logged = True
        _log.warning(
            "sandbox_agent.resource_caps_not_enforced_via_provider",
            extra={
                "node_id": self._node_id,
                "run_id": self._run_id,
                "reason": reason,
            },
        )

    async def enforce_resource_limits(self) -> bool:
        """Platform-side resource-cap killer FAR-296 Phase 3b-3).

        Polls self._sandbox.get_metrics() (bounded wait_for), compares the
        observable caps, and kills the self._sandbox when a cap is exceeded.
        Returns True when the self._sandbox was killed (the caller maps the
        outcome to ``script.budget_killed``).

        Observable caps:
          - ``cpu_usage_pct`` (0-100 PERCENTAGE) vs ``cpu_used_pct``
          - ``memory_mb`` vs ``mem_used`` bytes
          - ``disk_mb`` vs ``disk_used`` bytes

        ``cpu_count`` is a CORE COUNT, NOT a percentage — it is
        informational/metadata-only and is NOT enforced here (same as
        ``max_processes`` / ``max_fds`` / ``max_sockets``, which the
        SDK exposes no observable metric for). Treating a core count
        as a percentage threshold would kill a 2-core self._sandbox at >2%
        CPU usage.

        FAR-1050 R6 (ADR 040 metrics gap, now CLOSED): on the provider
        path ``self._sandbox`` is the ABC-mediated ``_ProviderMediatedHandle``
        and polls the ABC's ``get_metrics`` primitive, so ``resource_limits``
        ARE enforced there whenever the provider implements it (E2B does).

        Three fail-open shapes remain, all explicit and none fatal to the
        run — resource-cap enforcement is best-effort monitoring:
          1. a handle with no ``get_metrics`` surface at all, or
          2. a provider that does not implement the primitive (its ABC
             default refuses with ``ProviderCapabilityUnsupportedError``)
             -> the ONE-PER-DISPATCH
             ``sandbox_agent.resource_caps_not_enforced_via_provider``
             warning naming the gap, then fail open;
          3. a metrics poll/compare failure (SDK unreachable, bad sample)
             -> ``sandbox_agent.resource_metrics_unavailable`` /
             ``..._compare_failed``, then fail open. Never kill on a
             measurement failure.
        """
        if not self._resource_limits or self._sandbox_mode != "script" or self._sandbox is None:
            return False
        get_metrics = getattr(self._sandbox, "get_metrics", None)
        if not callable(get_metrics):
            # Shape 1: no primitive on the handle at all — explicit,
            # observable fail-open (ADR 040 metrics gap).
            self._log_resource_caps_gap_once("the sandbox handle exposes no get_metrics primitive, so the configured resource_limits are NOT enforced for this workspace; fail open by design (ADR 040 metrics gap)")
            return False
        try:
            # get_metrics is a fresh coroutine per call, so wait_for is
            # safe to cancel; shield for consistency with the SDK-task
            # lesson (never cancel long-lived SDK internal tasks).
            metrics_raw = await asyncio.wait_for(
                asyncio.shield(get_metrics()),
                timeout=_SANDBOX_METRICS_POLL_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except ProviderCapabilityUnsupportedError as exc:
            # Shape 2: the provider genuinely cannot report metrics — the
            # ABC default's typed refusal. Same EXPLICIT, once-per-dispatch
            # warning as a missing primitive (never the generic transient
            # "metrics unavailable" traceback an operator would read as an
            # SDK hiccup), then fail open: never crash the run.
            self._log_resource_caps_gap_once(f"{exc} - the configured resource_limits are NOT enforced for this workspace; fail open by design (ADR 040 metrics gap)")
            return False
        except Exception:
            # Shape 3 - Fail-open: metrics unavailable (SDK too old / self._sandbox
            # unreachable) — never kill on a measurement failure.
            _log.warning(
                "sandbox_agent.resource_metrics_unavailable",
                extra={"node_id": self._node_id, "run_id": self._run_id},
                exc_info=True,
            )
            return False
        # get_metrics returns a LIST of samples (SandboxMetrics on the legacy
        # handle, WorkspaceMetrics through the ABC) — compare against the
        # latest (most recent instantaneous sample).
        metrics = metrics_raw[-1] if isinstance(metrics_raw, (list, tuple)) and metrics_raw else metrics_raw
        if metrics is None:
            return False
        try:
            # Observable caps only. cpu_count / max_processes /
            # max_fds / max_sockets are NOT enforceable via the SDK
            # (no matching observable metric) — they stay
            # metadata-only (template-side enforcement).
            killed = self._budget_exceeded(metrics)
        except Exception:
            _log.exception(
                "sandbox_agent.resource_metrics_compare_failed",
                extra={"node_id": self._node_id},
            )
            return False
        if not killed:
            return False
        await self.kill_sandbox_for_budget(self._node_id, reason="resource_limits_exceeded")
        return True

    def _budget_exceeded(self, metrics: Any) -> bool:
        """True when any observable resource cap is exceeded (best-effort).

        Memory/disk thresholds are MB values compared against byte metrics;
        the first exceeded cap short-circuits the rest.
        """
        if not self._resource_limits:
            return False
        cpu_cap = self._resource_limits.get("cpu_usage_pct")
        if cpu_cap is not None:
            cpu_used_pct = getattr(metrics, "cpu_used_pct", None)
            if _is_real_number(cpu_used_pct) and cpu_used_pct > float(cpu_cap):
                return True
        mem_cap = self._resource_limits.get("memory_mb")
        if mem_cap is not None:
            mem_used = getattr(metrics, "mem_used", None)
            if _is_real_number(mem_used) and mem_used > float(mem_cap) * 1024 * 1024:
                return True
        disk_cap = self._resource_limits.get("disk_mb")
        if disk_cap is not None:
            # Disk is only enforced when the SDK reports disk
            # fields (older envd/API versions may omit them).
            disk_used = getattr(metrics, "disk_used", None)
            if _is_real_number(disk_used) and disk_used > float(disk_cap) * 1024 * 1024:
                return True
        return False

    async def kill_sandbox_for_budget(self, node_id: str, reason: str) -> None:
        """Kill the sandbox for a budget overrun (resource caps or wall-clock spend).

        Shared kill semantics for BOTH budget killers FAR-296 Phase 3b-3
        resource caps + Phase 4a wall-clock spend): set ``self._budget_killed``,
        kill the sandbox (bounded + shielded), and log on failure that the
        sandbox MAY REMAIN ALIVE (the node's finally-block teardown is the
        second kill attempt).
        """
        self._budget_killed = True
        _log.warning(
            "sandbox_agent.budget_killed",
            extra={"node_id": node_id, "run_id": self._run_id, "reason": reason},
        )
        _emit_script_span_event(
            "script.budget_killed",
            {
                "run_id": self._run_id,
                "node_id": node_id,
                "reason": reason,
                "elapsed_seconds": round(time.monotonic() - self._start_time, 1),
            },
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(self._sandbox.kill(request_timeout=10)),
                timeout=_SANDBOX_KILL_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Best-effort kill. The failure is logged but the budget was
            # genuinely exceeded — the sandbox MAY REMAIN ALIVE after this
            # (the kill timed out / the SDK errored), so the budget flag still
            # propagates as a terminal outcome and the sandbox teardown in the
            # node's finally block is the second kill attempt.
            _log.exception(
                "sandbox_agent.resource_kill_failed",
                extra={
                    "node_id": node_id,
                    "run_id": self._run_id,
                    "budget_killed": True,
                    "reason": reason,
                },
            )
            _log.warning(
                "sandbox_agent.budget_killed_sandbox_may_remain_alive",
                extra={"node_id": node_id, "run_id": self._run_id},
            )

    async def tick(self) -> None:
        await self.drain_sandbox_log()
        if self._watch_log_path is not None:
            await self.probe_log_growth()
        if self._watch_globs:
            await self.probe_filesystem()
        self._budget_check_ticks += 1
        if self._budget_check_ticks % _SANDBOX_BUDGET_POLL_INTERVAL_TICKS == 0:
            await self.enforce_resource_limits()
        # FAR-296 Phase 4a: wall-clock spend budget. Pure monotonic comparison —
        # no SDK poll needed. When the elapsed time exceeds the budget and the
        # sandbox has not already been budget-killed, kill it. The guard
        # ``and not self._budget_killed`` prevents a second kill if the
        # resource-cap killer already fired. Gated to script mode only —
        # LLM-mode nodes do not take a wall-clock budget; raising
        # ScriptBudgetKilledError (script-specific, terminal) for an LLM-mode
        # node would be a misclassification.
        if (
            _sandbox_wallclock_budget_exceeded(
                sandbox_mode=self._sandbox_mode,
                wallclock_budget_seconds=self._wallclock_budget_seconds,
                start_time=self._start_time,
            )
            and not self._budget_killed
        ):
            _elapsed = time.monotonic() - self._start_time
            _log.warning(
                "sandbox_agent.wallclock_budget_overrun",
                extra={
                    "run_id": self._run_id,
                    "node_id": self._node_id,
                    "budget_seconds": self._wallclock_budget_seconds,
                    "elapsed_seconds": round(_elapsed, 1),
                },
            )
            await self.kill_sandbox_for_budget(self._node_id, reason="wallclock_budget_exceeded")


def _check_wallclock_budget_pre_run(
    *,
    sandbox_mode: str,
    wallclock_budget_seconds: int | None,
    start_time: float,
    watchdog: _SandboxWatchdog,
    run_id: str,
    node_id: str,
) -> None:
    """Raise ``ScriptBudgetKilledError`` when the wall-clock budget is already spent.

    FAR-296 Phase 4a non-tick path: a slow provisioning / bridge / env-setup
    sequence may already have consumed the wall-clock spend budget before the
    script process starts. Script mode only — LLM-mode nodes take no wall-clock
    budget, and raising the script-specific terminal error for an LLM-mode node
    would be a misclassification. ``watchdog.budget_killed`` may already be set
    by an earlier check, so it guards against a double kill/raise.
    """
    if (
        not _sandbox_wallclock_budget_exceeded(
            sandbox_mode=sandbox_mode,
            wallclock_budget_seconds=wallclock_budget_seconds,
            start_time=start_time,
        )
        or watchdog.budget_killed
    ):
        return
    _log.warning(
        "sandbox_agent.wallclock_budget_overrun_pre_run",
        extra={
            "run_id": run_id,
            "node_id": node_id,
            "budget_seconds": wallclock_budget_seconds,
            "elapsed_seconds": round(time.monotonic() - start_time, 1),
        },
    )
    watchdog._budget_killed = True
    raise ScriptBudgetKilledError(_script_budget_killed_message(node_id)) from None


def _configure_stall_detector(
    *,
    enable_heartbeat: bool,
    watch_log_path: str | None,
    stdout_percentage_delta: float | None,
    watch_globs: list[str],
    sandbox_mode: str,
) -> _StallDetector:
    """Build the per-run stall detector for the idle watchdog FAR-306 / FAR-1088).

    The agent's ACTUAL output is always a liveness signal (``output`` channel,
    plus the ``heartbeat`` channel which real-output callbacks refresh); the
    ``connection`` channel carries probe-success liveness and is enabled only
    with the heartbeat (dropped in strict mode — ``enable_heartbeat=False``
    keeps the pre-FAR-306 output-only contract). Opt-in detectors (log-growth,
    stdout-delta, filesystem) are enabled only when their config is present.

    ``sandbox_mode`` FAR-1088 scope discriminator) is the node's validated
    mode from :func:`sandbox_mode._validate_sandbox_mode_config` — ``"llm"``
    (an LLM agent whose output is EXPECTED to stream) or ``"script"`` (a
    verbatim shell command whose stdout is redirected to ``agent.log`` and can
    legitimately be silent for minutes under a block-buffered child). It is
    REQUIRED so no caller can silently fall back to the streaming contract:

    - ``"llm"`` (streaming): ``_StallDetector`` counts ``connection`` only
      until the run's first real output; after that it is excluded (the
      FAR-1088 stall-detector kill the 600s window was measured for).
    - ``"script"`` (quiet): ``connection`` participates unconditionally —
      pre-FAR-1088 liveness, bounded by the node's total ``timeout_seconds``
      rather than by the silence window.

    An explicit per-node ``stall_timeout_seconds`` still overrides the window
    itself in both modes (resolved by the caller before this build).
    """
    _stall = _StallDetector(expect_streaming=sandbox_mode != "script")
    _stall.enable("output")
    _stall.enable("heartbeat")
    if enable_heartbeat:
        # FAR-1088: probe-success liveness on its OWN channel — the probe no
        # longer touches `heartbeat` (which real output also refreshes), so a
        # healthy connection cannot keep a silent STREAMING node alive once
        # output has been observed (script mode keeps it always — see
        # _StallDetector.expect_streaming).
        _stall.enable("connection")
    else:
        _stall.disable("heartbeat")
    if watch_log_path is not None:
        _stall.enable("log_growth")
    if stdout_percentage_delta is not None:
        _stall.enable("stdout")
    if watch_globs:
        _stall.enable("filesystem")
    return _stall


def _has_enforcement_sandbox_controls(
    *,
    read_only: bool,
    git_credentials: str | None,
    egress_policy: str | None,
    egress_allowlist: list[dict[str, Any]] | None,
) -> bool:
    """True when an ENFORCEMENT-CRITICAL sandbox control is configured.

    The pre-FAR-1264 body of :func:`_should_apply_sandbox_policy`: the
    git-credential scope, the read-only seal, and the selected-mode egress
    allowlist. Failures of THESE controls must propagate (fail-closed — see
    ``apply_sandbox_policy``), unlike the FAR-1264 ``gh``-guard install,
    which is best-effort.
    """
    return read_only or git_credentials in ("scoped", "none") or (egress_policy == "selected" and bool(egress_allowlist))


def _should_apply_sandbox_policy(
    *,
    read_only: bool,
    git_credentials: str | None,
    egress_policy: str | None,
    egress_allowlist: list[dict[str, Any]] | None,
    single_pr_per_run: bool = False,
) -> bool:
    """True when the FAR-212 sandbox policy step must run before the command.

    FAR-1273: a node with ``single_pr_per_run=True`` runs the step too — that
    is what scopes the run-scoped one-PR-per-run ``gh`` guard to flagged nodes
    (e.g. Prompt-to-PR) even when ``read_only``, ``git_credentials`` and the
    egress policy are all default. For such a flag-only node the policy step
    installs ONLY the ``gh`` guard (every enforcement step is skipped by
    ``apply_sandbox_policy``'s own branches), and the call site treats its
    failure as best-effort — degrade to the prompt-level guard, never wedge
    the dispatch.

    A non-empty ``delivery_sentinel`` does NOT arm the step FAR-1273): the
    sentinel keeps only its FAR-228 idempotency meaning, so a sentinel-only
    node gets no policy step at all unless an enforcement control is set.
    """
    return bool(single_pr_per_run) or _has_enforcement_sandbox_controls(
        read_only=read_only,
        git_credentials=git_credentials,
        egress_policy=egress_policy,
        egress_allowlist=egress_allowlist,
    )


def _is_script_post_claim_fault(sandbox_mode: str, script_lease_claimed: bool) -> bool:
    """FAR-296 Phase 2 stage-split: a fault AFTER the script's fencing lease was
    claimed is POST-CLAIM (terminal, never retryable)."""
    return sandbox_mode == "script" and script_lease_claimed


def _sandbox_wallclock_budget_exceeded(
    *,
    sandbox_mode: str,
    wallclock_budget_seconds: int | None,
    start_time: float,
) -> bool:
    """True when a script-mode node's wall-clock spend budget is already exceeded."""
    return sandbox_mode == "script" and wallclock_budget_seconds is not None and (time.monotonic() - start_time) >= wallclock_budget_seconds


def _persist_full_stdout_artifact(
    *,
    org_id: str,
    run_id: str,
    node_id: str,
    attempt_key: str | None,
    node_cap: int,
    redacted_stdout: str,
) -> dict[str, Any] | None:
    """FAR-811: write the full redacted stdout transcript to the artifact store
    when it exceeds the retention cap, returning an envelope pointer.

    Best-effort and non-fatal: any store failure returns None and the caller
    keeps today's inline (truncated) behaviour. The transcript is written under
    a ``:full:<cap>``-suffixed attempt key so it never collides with (or doubles)
    the FAR-582 live side-car writer's per-attempt stream files. The returned
    pointer mirrors the artifact-store pointer contract plus the FAR-811 flags
    ``truncated: False`` / ``redacted: True`` (the stored content is the
    pre-truncation REDACTED transcript, full length).
    """
    if not attempt_key or not redacted_stdout:
        return None
    try:
        from farna.core.artifacts.store import get_store

        store = get_store()
        overflow_key = f"{attempt_key}:full:{node_cap}"
        store.append(org_id, run_id, node_id, overflow_key, "stdout", redacted_stdout)
        pointer = store.finalize(org_id, run_id, node_id, overflow_key, "stdout")
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.stdout_artifact_write_failed",
            extra={"node_id": node_id, "run_id": run_id},
        )
        return None
    if pointer is None:
        return None
    return {
        "rel_path": pointer.get("rel_path"),
        "size_bytes": pointer.get("size_bytes"),
        "sha256": pointer.get("sha256"),
        "stream": "stdout",
        "compression": pointer.get("compression"),
        "truncated": False,
        "redacted": True,
    }


def _persist_full_stderr_artifact(
    *,
    org_id: str,
    run_id: str,
    node_id: str,
    attempt_key: str | None,
    node_cap: int,
    redacted_stderr: str,
) -> dict[str, Any] | None:
    """FAR-879: write the full redacted stderr transcript to the artifact store
    when it exceeds the retention cap, returning an envelope pointer.

    Best-effort and non-fatal: any store failure returns None and the caller
    keeps today's inline (truncated) behaviour. The transcript is written under
    a ``:full:stderr:<cap>``-suffixed attempt key so it never collides with (or
    doubles) the stdout artifact key pattern or the FAR-582 live side-car
    writer's per-attempt stream files. The returned pointer mirrors the
    artifact-store pointer contract plus the FAR-811 flags
    ``truncated: False`` / ``redacted: True`` (the stored content is the
    pre-truncation REDACTED transcript, full length).
    """
    if not attempt_key or not redacted_stderr:
        return None
    try:
        from farna.core.artifacts.store import get_store

        store = get_store()
        overflow_key = f"{attempt_key}:full:stderr:{node_cap}"
        store.append(org_id, run_id, node_id, overflow_key, "stderr", redacted_stderr)
        pointer = store.finalize(org_id, run_id, node_id, overflow_key, "stderr")
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.stderr_artifact_write_failed",
            extra={"node_id": node_id, "run_id": run_id},
        )
        return None
    if pointer is None:
        return None
    return {
        "rel_path": pointer.get("rel_path"),
        "size_bytes": pointer.get("size_bytes"),
        "sha256": pointer.get("sha256"),
        "stream": "stderr",
        "compression": pointer.get("compression"),
        "truncated": False,
        "redacted": True,
    }


@dataclass
class _SandboxDispatchState:
    """Mutable per-dispatch state threaded through the sandbox phase split.

    ``_sandbox_agent_impl`` used to run its whole dispatch body as one 2,299-line
    ``try`` block with the dispatch state in plain locals (the FAR-1315 pre-bind
    pattern). The phases are now separate coroutines, so this object carries
    that state instead.

    Every phase binds the locals it needs from ``_state`` at its top and writes
    them back in a ``finally``. That reproduces the former locals EXACTLY: a
    phase that raises part-way through still leaves every value it had already
    assigned visible to ``_sandbox_agent_impl``'s ``except`` / ``finally`` arms,
    which is what the FAR-228 / FAR-704 / FAR-1315 recovery paths depend on.
    """

    exec_ctx: _SandboxExecContext
    # --- phases A-E (_sandbox_prepare_dispatch)
    attempt_key: str | None = None
    dispatch_marker_set: bool = False
    runner_bindings: dict[str, str] = field(default_factory=dict)
    resolved_workspace_inputs: list[Any] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    egress_resolved: Any = None
    # --- phases F-J (_sandbox_provision_and_materialise)
    sandbox: Any = None
    sandbox_id: str | None = None
    dispatch_provider: Any = None
    node_schema_profile: Any = None
    # --- phases K-M (_sandbox_apply_policy_and_exec)
    artifact_writer: Any = None
    streaming_writer_instance: Any = None
    bridge_server: Any = None
    gh_guard_install_status: str | None = None
    script_lease_claimed: bool = False
    agent_bundle_bootstrap: Any = None
    stall_reason: str | None = None
    drain_fn: Any = None
    drift_results: list[Any] = field(default_factory=list)
    # --- phases N-T (_sandbox_interpret_result) — read by phase U and by the
    # outer handlers, exactly as the former locals were.
    elapsed: float = 0.0
    exit_code: int = -1
    stdout_len: int = 0
    stderr_len: int = 0
    stdout_truncated: bool = False
    agent_stdout: str = ""
    agent_stderr: str = ""
    agent_stdout_raw: str = ""
    agent_stderr_raw: str = ""
    output_json: Any = None
    pr_url: str = ""
    cost_estimate_usd: float = 0.0
    # FAR-1694 S4: the one-shot escalation exemption resolved on resume (None
    # on a first execution); stamped into the node envelope as evidence.
    escalation_exemption: EscalationExemption | None = None


class _SandboxMaterialisation(NamedTuple):
    """What provisioning hands to the exec phase (phases F-J → K-M)."""

    schema_dir: dict[str, str]
    input_json: str
    env_vars_extra: dict[str, str]


class _SandboxExecOutcome(NamedTuple):
    """What the exec phase hands to result interpretation (phases K-M → N-T)."""

    cmd_result: Any
    watchdog: Any


class _SandboxExecRuntime(NamedTuple):
    """What the exec-runtime builder hands to the command phase (phases K-M)."""

    watchdog: _SandboxWatchdog
    stall: _StallDetector
    stall_timeout: float


def _sandbox_resolve_stall_window(
    *,
    node_id: str,
    enable_heartbeat: bool,
    watch_log_path: str | None,
    stdout_percentage_delta: float | None,
    watch_globs: list[str],
    sandbox_mode: str,
    stall_timeout_override: Any,
) -> tuple[_StallDetector, float]:
    """FAR-306 / FAR-1088: build the per-channel stall detector and resolve the
    idle watchdog's silence window.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Pure apart from the invalid-override warning log.
    """
    # FAR-306 / FAR-1088: per-channel stall detector. The `heartbeat`
    # channel is refreshed only by REAL output callbacks (stream
    # chunks / log growth); probe-success liveness sits on the
    # separate `connection` channel (enabled with the heartbeat,
    # dropped in strict mode) and — for a STREAMING node only —
    # counts until the run's first output. `sandbox_mode` scopes that
    # exclusion: script mode keeps connection liveness unconditionally
    # (its stdout is redirected to agent.log and a block-buffered
    # child can be quiet for far longer than the silence window).
    # The opt-in detectors (log-growth, stdout-delta, filesystem) add
    # extra channels that must ALL be silent before the watchdog
    # fires. ``_activity`` remains the stream-buffer/throttle dict
    # (not a liveness source).
    _stall = _configure_stall_detector(
        enable_heartbeat=enable_heartbeat,
        watch_log_path=watch_log_path,
        stdout_percentage_delta=stdout_percentage_delta,
        watch_globs=watch_globs,
        sandbox_mode=sandbox_mode,
    )
    # FAR-98: stall_timeout_seconds (node config) overrides the idle
    # watchdog's silence window. Resolve the DEFAULT at runtime so
    # the constant stays patchable (the FAR-97 tests patch it).
    try:
        stall_timeout: float = float(stall_timeout_override) if stall_timeout_override is not None else _SANDBOX_IDLE_TIMEOUT
    except (TypeError, ValueError):
        _log.warning(
            "sandbox_agent.stall_timeout_invalid_fallback",
            extra={"node_id": node_id, "stall_timeout_raw": stall_timeout_override},
        )
        stall_timeout = _SANDBOX_IDLE_TIMEOUT
    return _stall, stall_timeout


async def _sandbox_apply_runtime_policy(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    pipeline_id: str,
    node_def: dict[str, Any],
    read_only: bool,
    git_credentials: str | None,
    single_pr_per_run: bool,
    delivery_sentinel: str | None,
    _resolved_provider: str,
) -> None:
    """Phase K: apply the enforced sandbox policy before the command runs.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Owns ``gh_guard_install_status`` (published back in ``finally``).
    """
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    _egress_resolved: Any = _state.egress_resolved
    _gh_guard_install_status: str | None = _state.gh_guard_install_status
    try:
        # FAR-212 PR B: apply the enforced sandbox policy AFTER the Modulo-owned
        # context files / prompt / input are written but BEFORE the agent/script
        # command executes. Any policy field set on the node invokes the policy
        # step (read-only workspace chmod, git-credential scope helper, or
        # selected-mode egress allowlist). Selected-mode allowlist hostnames are
        # pre-resolved to concrete IPs so the iptables rules bind real addresses
        # (an unresolvable host stays denied — fail-closed). The policy is
        # best-effort at the command level (each step is itself fail-closed) and
        # never wedges the dispatch.
        # FAR-1085: use the resolved egress values from resolve_egress, not the
        # raw config values, so the policy step enforces the same policy the
        # capability derivation certifies.
        _resolved_egress_for_policy = _egress_resolved.policy
        _resolved_allowlist_for_policy = _egress_resolved.allowlist
        # FAR-1273: OBSERVABLE DISARM. The guard's trigger moved from the
        # delivery sentinel to the explicit ``single_pr_per_run`` flag, so a
        # stored graph that predates the flag (e.g. a live Prompt-to-PR node
        # carrying only ``delivery_sentinel``) loses the in-sandbox guard the
        # moment this code deploys. Warn at the guard's own decision point so
        # the disarm is visible in logs/metrics (node id + pipeline id), and
        # FAIL OPEN: the run proceeds unchanged. Deliberately do NOT re-arm on
        # the sentinel — that would defeat the ticket; the operator must set
        # the flag (no JSON-rewriting data migration was shipped).
        if delivery_sentinel and not single_pr_per_run:
            _log.warning(
                "sandbox_agent.single_pr_per_run_flag_missing",
                extra={
                    "run_id": run_id,
                    "node_id": node_id,
                    "pipeline_id": pipeline_id,
                    "detail": ("node carries a non-empty delivery_sentinel but NOT single_pr_per_run: the one-PR-per-run gh guard is not installed for this run (set single_pr_per_run=true on the node to arm it)"),
                },
            )
        if _should_apply_sandbox_policy(
            read_only=read_only,
            git_credentials=git_credentials,
            egress_policy=_resolved_egress_for_policy,
            egress_allowlist=_resolved_allowlist_for_policy,
            # FAR-1273: a flagged node runs the policy step for the
            # one-PR-per-run gh guard even with every enforcement control
            # default (Prompt-to-PR's shape). A delivery sentinel alone does
            # NOT arm it.
            single_pr_per_run=single_pr_per_run,
        ):
            # FAR-798: thread the node's validated ``allowed_hosts`` (host ->
            # per-host env-var name) into the sandbox policy so the multi-host
            # git-credential helper is actually installed when scoped
            # credentials grant more than one host. Without this, the capability
            # ``sandbox.git_credentials.multi_host`` certifies a guarantee the
            # runtime never enforced (capability/enforcement mismatch). Only
            # relevant for scoped credentials; other scopes ignore it.
            # Allowlist pre-resolution runs once, BEFORE the isolation call,
            # so resolution and enforcement use the identical resolved values
            # (unchanged by FAR-1050 R3 — only the invocation seam moved, onto
            # ``apply_isolation``; R6 then retired the flag and deleted the
            # legacy branch, leaving this single unconditional path).
            _resolved_allowlist = await _resolve_egress_allowlist(_resolved_allowlist_for_policy)
            _policy_allowed_hosts = node_def.get("allowed_hosts") if git_credentials == "scoped" else None
            # FAR-1264: when this invocation exists ONLY for the gh guard
            # (no enforcement control set), its failure must NOT fail the run
            # — degrade to the prompt-level one-PR-per-run guard, exactly as
            # before this ticket (the guard install is best-effort by
            # contract). When an enforcement control IS set, failures keep
            # propagating unchanged (fail-closed — a node that asked for the
            # read-only seal / scoped credentials / egress allowlist must
            # never run without it).
            _policy_enforces_controls = _has_enforcement_sandbox_controls(
                read_only=read_only,
                git_credentials=git_credentials,
                egress_policy=_resolved_egress_for_policy,
                egress_allowlist=_resolved_allowlist_for_policy,
            )
            try:
                _gh_guard_install_status = await _provider_seams._apply_isolation_via_provider(
                    _sandbox_id,
                    org_id=org_id,
                    run_id=run_id,
                    read_only=read_only,
                    git_credentials=git_credentials,
                    egress_policy=_resolved_egress_for_policy,
                    egress_allowlist=_resolved_allowlist,
                    allowed_hosts=_policy_allowed_hosts,
                    # FAR-1273: rides the typed IsolationPolicy (the single
                    # carrier) to the E2B policy call site.
                    single_pr_per_run=single_pr_per_run,
                    # FAR-1315: the claiming node's identity for the run's
                    # one-PR ledger (same typed carrier).
                    guard_owner=node_id,
                    # FAR-1051: the profile's provider (legacy E2B route
                    # unchanged; a kubernetes profile reaches its provider).
                    # ``borrowed_provider`` threads the dispatch's own
                    # already-resolved instance so the policy step reuses it
                    # instead of building a hub per call (closed by the
                    # dispatch's finally, never here).
                    provider_type=_resolved_provider,
                    borrowed_provider=_dispatch_provider,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # The install status is unknown when isolation failed — leave
                # the pre-bound None so the settle can never read a receipt
                # probe as definitive.
                _gh_guard_install_status = None
                if _policy_enforces_controls:
                    raise
                _log.warning(
                    "sandbox_policy.delivery_guard_install_failed",
                    extra={
                        "run_id": run_id,
                        "node_id": node_id,
                        "detail": "gh one-PR-per-run guard not installed; degrading to the prompt-level guard",
                    },
                    exc_info=True,
                )
    finally:
        _state.gh_guard_install_status = _gh_guard_install_status


def _sandbox_init_exec_artifact_writer(
    *,
    run_id: str,
    org_id: str,
    node_id: str,
    attempt_key: str | None,
) -> tuple[Any, Any]:
    """Build the live-output broker handle and the full-stdout artifact writer.

    Extracted from ``_sandbox_build_exec_runtime`` FAR-310 hardening wave 3).
    Both are best-effort: a broker lookup or writer-init failure leaves the
    corresponding handle ``None`` and never fails the dispatch. Returns
    ``(artifact_writer, stream_broker)``.
    """
    # Live-output streaming FAR-98): look the run event broker up in
    # the process-local registry by run id (the broker is never carried
    # inside LangGraph state — it is not msgpack-serializable, and
    # carrying it in state broke checkpoint writes for every run).
    # Buffer stdout/stderr chunks and publish a throttled
    # node.stdout_chunk / node.stderr_chunk event at most once per
    # _STREAM_FLUSH_INTERVAL so Run detail can show live output while
    # the sandbox process runs. No broker registered -> skip silently
    # (streaming is best-effort, never fatal).
    _stream_broker = None
    if run_id:
        try:
            _stream_broker = get_registry().get(uuid.UUID(run_id))
        except (TypeError, ValueError):
            _stream_broker = None

    # FAR-582: full stdout/stderr side-car artifact writer.
    # Bound to the node run; appends on every on_stdout/on_stderr
    # callback; finalized on every terminal path.
    _artifact_writer: Any = None
    if run_id and node_id:
        try:
            from farna.core.artifacts import ArtifactWriter
            from farna.core.artifacts.store import get_store
            from farna.settings import get_settings as _get_settings

            _settings = _get_settings()
            if getattr(_settings, "artifacts_enabled", True):
                _artifact_writer = ArtifactWriter(
                    org_id=org_id,
                    run_id=run_id,
                    node_id=node_id,
                    attempt_key=attempt_key or "",
                    store=get_store(),
                    enabled=True,
                )
        except Exception:
            _log.warning(
                "sandbox_agent.artifact_writer_init_failed",
                extra={"node_id": node_id, "run_id": run_id},
            )
            _artifact_writer = None
    return _artifact_writer, _stream_broker


@dataclass(frozen=True)
class _SandboxBuildExecRuntimeRequest:
    """The phase K-M prelude inputs ``_sandbox_build_exec_runtime`` consumes.

    Grouped into one immutable request so the function takes the shared
    ``_state`` plus this bundle instead of a long keyword-only parameter list
    (Sonar S107). Field names and order mirror the former parameters exactly
    and the call site builds it from the same locals, so every value passed is
    unchanged.
    """

    node_id: str
    run_id: str
    org_id: str
    sandbox_mode: str
    stdout_retention_mode: str
    resource_limits: dict[str, Any] | None
    enable_heartbeat: bool
    watch_log_path: str | None
    stdout_percentage_delta: float | None
    watch_globs: list[str]
    wallclock_budget_seconds: int | None
    stall_timeout_override: Any
    start_time: float
    stdout_cap: int
    drained_chunks: list[str]
    _resolved_provider: str


def _sandbox_build_exec_runtime(
    _state: _SandboxDispatchState,
    request: _SandboxBuildExecRuntimeRequest,
) -> _SandboxExecRuntime:
    """Phases K-M prelude: stall detector, artifact writers and the watchdog.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Owns ``artifact_writer``, ``streaming_writer_instance`` and
    ``drain_fn`` (published back in ``finally``) and returns the watchdog, the
    stall detector and the resolved idle window the command phase needs.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged. The
    body never awaits, so this is a plain ``def`` rather than a coroutine
    (Sonar S7503).
    """
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    sandbox_mode = request.sandbox_mode
    stdout_retention_mode = request.stdout_retention_mode
    resource_limits = request.resource_limits
    enable_heartbeat = request.enable_heartbeat
    watch_log_path = request.watch_log_path
    stdout_percentage_delta = request.stdout_percentage_delta
    watch_globs = request.watch_globs
    wallclock_budget_seconds = request.wallclock_budget_seconds
    stall_timeout_override = request.stall_timeout_override
    start_time = request.start_time
    _resolved_provider = request._resolved_provider
    sandbox = _state.sandbox
    attempt_key: str | None = _state.attempt_key
    _dispatch_provider = _state.dispatch_provider
    _artifact_writer = _state.artifact_writer
    _streaming_writer_instance = _state.streaming_writer_instance
    _drain_fn = _state.drain_fn
    _drained_chunks = request.drained_chunks
    _stdout_cap = request.stdout_cap
    try:
        _stall, stall_timeout = _sandbox_resolve_stall_window(
            node_id=node_id,
            enable_heartbeat=enable_heartbeat,
            watch_log_path=watch_log_path,
            stdout_percentage_delta=stdout_percentage_delta,
            watch_globs=watch_globs,
            sandbox_mode=sandbox_mode,
            stall_timeout_override=stall_timeout_override,
        )

        _artifact_writer, _stream_broker = _sandbox_init_exec_artifact_writer(
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
        )

        watchdog = _SandboxWatchdog(
            sandbox=sandbox,
            stall=_stall,
            node_id=node_id,
            run_id=run_id,
            watch=_WatchdogWatchConfig(
                log_path=watch_log_path,
                globs=watch_globs,
                percentage_delta=stdout_percentage_delta,
            ),
            resource_limits=resource_limits,
            sandbox_mode=sandbox_mode,
            stream_broker=_stream_broker,
            drained_chunks=_drained_chunks,
            wall_clock=_WatchdogWallClock(wallclock_budget_seconds, start_time),
            # FAR-792: only "full" mode widens the drain window to the node
            # cap (so 5MB can actually be retained); "tail" keeps the legacy
            # ``_MAX_DRAIN_WINDOW`` bound (and honors test patches of it).
            drain_window_bytes=_stdout_cap if stdout_retention_mode == "full" else None,
            # FAR-1051: the probes above run against the profile's provider.
            provider_type=_resolved_provider,
        )
        # FAR-582: assign artifact_writer post-construction to keep
        # __init__ param count under 13 (S107).
        watchdog._artifact_writer = _artifact_writer
        # FAR-1051 follow-up: hand the watchdog the dispatch's own
        # already-resolved provider (same post-construction pattern) so
        # its per-tick probes borrow it instead of building a fresh
        # hub+provider on every tick.
        watchdog._dispatch_provider = _dispatch_provider
        _drain_fn = watchdog.drain_sandbox_log

        # FAR-844: streaming artifact writer for incremental stdout capture.
        # Chunks are fed to the writer during drain_sandbox_log(), so the
        # full transcript is persisted to the artifact store without
        # assembling the entire string in memory. The writer computes SHA256
        # incrementally. It is deliberately UNCAPPED (max_bytes=None): it
        # must mirror the one-shot _persist_full_stdout_artifact fallback
        # (which stores the FULL redacted transcript) — the streaming path
        # is the incremental implementation of that same "keep everything
        # the drain delivered" contract, NOT the retention-cap truncation
        # that bounds the inline agent_stdout. Capping it at _stdout_cap
        # silently dropped the tail of an over-cap redacted stream while the
        # envelope still advertised truncated=False FAR-844 review fix).
        # Uses the same overflow key pattern as _persist_full_stdout_artifact.
        if attempt_key:
            try:
                from farna.core.artifacts.store import get_store as _get_streaming_store
                from farna.core.artifacts.streaming import StreamingArtifactWriter

                # NOSONAR S2083 - _streaming_overflow_key is a derived artifact
                # key (attempt_key + a size suffix); it flows into
                # StreamingArtifactWriter -> LocalArtifactStore, whose _raw_path
                # rejects path-traversal chars and percent-encodes every segment
                # (see store.py). No traversal is possible.
                _streaming_overflow_key = f"{attempt_key}:full:{_stdout_cap}"
                _streaming_writer_instance = StreamingArtifactWriter(
                    _get_streaming_store(),
                    org_id=org_id,
                    run_id=run_id,
                    node_id=node_id,
                    attempt_key=_streaming_overflow_key,
                    stream="stdout",
                    max_bytes=None,
                )
                watchdog._streaming_writer = _streaming_writer_instance
            except Exception:
                _log.warning(
                    "sandbox_agent.streaming_writer_init_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
                _streaming_writer_instance = None
    finally:
        _state.artifact_writer = _artifact_writer
        _state.streaming_writer_instance = _streaming_writer_instance
        _state.drain_fn = _drain_fn
    return _SandboxExecRuntime(watchdog=watchdog, stall=_stall, stall_timeout=stall_timeout)


async def _sandbox_prepare_exec_environment(
    _state: _SandboxDispatchState,
    _materialised: _SandboxMaterialisation,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    pipeline_id: str,
    sandbox_mode: str,
    start_time: float,
    watchdog: _SandboxWatchdog,
    wallclock_budget_seconds: int | None,
    agent_version_id: str | None = None,
    node_def: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build the command environment, claim the script lease, issue a credential.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Owns ``script_lease_claimed`` (published back in ``finally``) and
    returns the environment dict the command runs with.
    """
    _schema_dir_for_sandbox = _materialised.schema_dir
    _input_json = _materialised.input_json
    env_vars_extra = _materialised.env_vars_extra
    _exec_ctx = _state.exec_ctx
    _runner_bindings: dict[str, str] = _state.runner_bindings
    _script_lease_claimed: bool = _state.script_lease_claimed
    sandbox_envs: dict[str, str] = {}
    try:
        # Redirect the agent's stdout/stderr into a sandbox log file so
        # the process writes to a regular file — never a pipe that can
        # fill and block a long session FAR-97). The subshell preserves
        # the command's exit code for the SDK's wait().
        # System env vars first — provide defaults from the host. DO NOT
        # move pipeline env before these: pipelines need to override
        # GITHUB_TOKEN for identity separation (e.g. PR Reviewer uses
        # farna-reviewbot PAT, not the default GITHUB_TOKEN identity).
        # The reserved-prefix validator already prevents overriding
        # FARNA_CONTROL_* vars, so update() below is the sanctioned override.
        # Resolved runner bindings stay host-side on the egress broker; the
        # container environment receives only the per-run broker token.
        # KEYS-04: a revoked run credential (or a revoked owner state / grant
        # state) denies a new broker token BEFORE any token is issued.
        await assert_run_broker_token_mintable(
            session_factory=_exec_ctx.session_factory,
            org_id=org_id,
            run_id=run_id,
        )
        agent_trace_payload = await _resolve_agent_trace_payload(
            session_factory=_exec_ctx.session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=_state.attempt_key,
            node_def=node_def or {},
            sandbox_mode=sandbox_mode,
        )
        sandbox_envs = _build_sandbox_envs(
            run_id=run_id,
            pipeline_id=pipeline_id,
            org_id=org_id,
            input_json=_input_json,
            sandbox_mode=sandbox_mode,
            env_vars_extra=env_vars_extra,
            runner_bindings=_runner_bindings,
            sandbox_timeout=_exec_ctx.sandbox_timeout,
            provider_type=_exec_ctx.provider,
            node_id=node_id,
            agent_trace=agent_trace_payload,
        )
        sandbox_envs = {**_schema_dir_for_sandbox, **sandbox_envs}
        # FAR-296 Phase 4a: wall-clock spend budget — non-tick path. A very
        # slow provisioning sequence may already have consumed the budget
        # before the script process starts. Even though no side effects
        # occurred, the budget was exhausted — re-dispatching would waste
        # another provisioning cycle on a run that already consumed its
        # budget allocation. Script mode only: LLM-mode nodes do not take a
        # wall-clock budget; raising ScriptBudgetKilledError for an LLM-mode
        # node would be a misclassification.
        _check_wallclock_budget_pre_run(
            sandbox_mode=sandbox_mode,
            wallclock_budget_seconds=wallclock_budget_seconds,
            start_time=start_time,
            watchdog=watchdog,
            run_id=run_id,
            node_id=node_id,
        )
        # FAR-296 Phase 2 fencing lease (script mode only): persist the
        # execution claim IMMEDIATELY BEFORE the script process starts so
        # a durable marker proves the script RAN. Once claimed, any fault
        # is POST-CLAIM (terminal — never retryable, exactly-once). LLM
        # mode does NOT take a lease (at-least-once, no fencing).
        if sandbox_mode == "script":
            await _exec_store_script_lease(_exec_ctx)
            _script_lease_claimed = True
            _emit_script_span_event(
                "script.lease_claimed",
                {
                    "run_id": run_id,
                    "node_id": node_id,
                },
            )
        # FAR-1690 slice A1: EVERY sandbox dispatch (script AND llm mode)
        # issues a short-TTL, run-scoped runner-role API key through the
        # CredentialIssuer seam, so the workspace always holds a run-scoped
        # token and never only the long-lived host credentials. The key is
        # per-run, revoked at run finalization (and by the compensating
        # sweep), and its issuance provenance is stamped as
        # ``self_minted`` (attested — NEVER ``observed``). Fail-open: an
        # issuance failure leaves the key absent (the sandbox still runs).
        _issued_credential = await _exec_issue_run_credential_for_sandbox(_exec_ctx)
        if _issued_credential is not None:
            sandbox_envs["FARNA_CONTROL_API_KEY"] = _issued_credential.secret
            sandbox_envs[RUN_CREDENTIAL_PROVENANCE_ENV] = _issued_credential.provenance
        bootstrap = await _exec_issue_agent_bundle_bootstrap(
            _exec_ctx,
            agent_version_id=agent_version_id,
        )
        _state.agent_bundle_bootstrap = bootstrap
        if bootstrap is not None:
            from farna.core.agent_bundle_grants import AGENT_BUNDLE_PATH_ENV
            from farna.core.bundled_runner.runner_wrapper import ERROR_FILE

            sandbox_envs[AGENT_BUNDLE_PATH_ENV] = bootstrap.bundle_path
            sandbox_envs["FARNA_BOOTSTRAP_ERROR_PATH"] = ERROR_FILE
        assert_no_provider_credentials_in_container(environment=sandbox_envs)
    finally:
        _state.script_lease_claimed = _script_lease_claimed
    return sandbox_envs


async def _sandbox_wrap_command_with_bridge(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    state: dict[str, Any],
    rendered_agent_command: str,
    loop_intercept_config: LoopInterceptConfig | None,
    sandbox_envs: dict[str, str],
    _resolved_provider: str,
    escalation_exemption: EscalationExemption | None = None,
) -> str:
    """FAR-211: start the loop-interception bridge and wrap the command.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Best-effort and fail-open in EVERY direction; owns
    ``bridge_server`` (published back in ``finally``) and mutates
    ``sandbox_envs`` in place with the bridge endpoint/config when armed.
    Returns the command that should actually run.
    """
    # The lazy import the pre-split body performed at phase start: every name
    # below is used only by this block, and the parent module is already
    # imported at module scope, so importing here is behaviour-identical.
    from farna.core.guardrails.loop_intercept import (
        LoopInterceptCallbackServer,
        bridge_client_source,
        load_loop_intercept_guardrails,
        persist_loop_interception_audit,
    )

    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    _bridge_server = _state.bridge_server
    _bridge_wrapped_command = rendered_agent_command
    try:
        # FAR-211: start the loop-interception callback server + write
        # the bridge client into the sandbox. Best-effort and
        # fail-open in EVERY direction: the bridge is only started when
        # the node's loop_intercept config is enabled AND the pipeline
        # has bound guardrails (zero guardrails -> the bridge is
        # inert); a setup failure disables the bridge for this node but
        # NEVER blocks the dispatch or wedges the agent loop. The
        # endpoint is the Modulo sandbox-agent process's localhost —
        # the ADR 044 amendment documents how it is exposed into the
        # sandbox (in the test-driven slice it is the same host).
        if loop_intercept_config is not None and loop_intercept_config.enabled:
            try:
                bridge_defs = await load_loop_intercept_guardrails(
                    session_factory,
                    org_id=state.get("_org_id"),
                    pipeline_id=state.get("_pipeline_id"),
                )
                if bridge_defs:
                    _bridge_server = LoopInterceptCallbackServer(
                        engine=CheckEngine(),
                        definitions=bridge_defs,
                        config=loop_intercept_config,
                        audit_sink=partial(
                            persist_loop_interception_audit,
                            session_factory=session_factory,
                            org_id=org_id,
                            run_id=run_id,
                            node_id=node_id,
                        ),
                        exemptions=(escalation_exemption,) if escalation_exemption is not None else (),
                        run_id=run_id,
                    )
                    _bridge_port = await _bridge_server.start()
                    await asyncio.wait_for(
                        _provider_seams._write_file_via_provider(
                            _sandbox_id,
                            "/home/user/modulo_bridge.py",
                            bridge_client_source(),
                            provider_type=_resolved_provider,
                            borrowed_provider=_dispatch_provider,
                        ),
                        timeout=_SANDBOX_IO_TIMEOUT,
                    )
                    await asyncio.wait_for(
                        _provider_seams._write_file_via_provider(
                            _sandbox_id,
                            "/home/user/modulo_bridge_config.json",
                            json.dumps(loop_intercept_config.model_dump(mode="json")),
                            provider_type=_resolved_provider,
                            borrowed_provider=_dispatch_provider,
                        ),
                        timeout=_SANDBOX_IO_TIMEOUT,
                    )
                    sandbox_envs["FARNA_CONTROL_BRIDGE_ENDPOINT"] = f"http://127.0.0.1:{_bridge_port}"
                    sandbox_envs["FARNA_CONTROL_BRIDGE_CONFIG"] = "/home/user/modulo_bridge_config.json"
                    # FAR-664 (newline-safe bridge handoff): the rendered
                    # agent command is handed to the bridge via a FILE, not
                    # inline after ``--``. An inline interpolation word-
                    # splits a multi-line command in the outer bash, so only
                    # its first line would reach the bridge argv and any
                    # post-heredoc statement would escape guardrail
                    # interception (same class of bug FAR-651 fixed for the
                    # outer log-redirect wrap). ``bash <file>`` is a single
                    # argv element after ``--``; sandbox_bridge.py joins the
                    # post-``--`` argv and runs it as a shell command, so
                    # interception semantics are unchanged. Uniform for
                    # single-line and multi-line commands (one code path).
                    mapped_bridge_command = _provider_seams._map_agent_command_for_provider(
                        _dispatch_provider,
                        _sandbox_id or "",
                        rendered_agent_command,
                    )
                    await asyncio.wait_for(
                        _provider_seams._write_file_via_provider(
                            _sandbox_id,
                            "/home/user/.modulo_bridge_cmd.sh",
                            mapped_bridge_command,
                            provider_type=_resolved_provider,
                            borrowed_provider=_dispatch_provider,
                        ),
                        timeout=_SANDBOX_IO_TIMEOUT,
                    )
                    _bridge_wrapped_command = "python3 /home/user/modulo_bridge.py --wrap -- bash /home/user/.modulo_bridge_cmd.sh"
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception(
                    "sandbox_agent.loop_intercept_setup_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
                _bridge_server = None
    finally:
        _state.bridge_server = _bridge_server
    return _bridge_wrapped_command


async def _maybe_wrap_agent_bundle_command(
    _state: _SandboxDispatchState,
    rendered_command: str,
    *,
    _resolved_provider: str,
) -> str:
    """Wrap a pinned agent bundle node through the runner wrapper contract."""
    if _state.agent_bundle_bootstrap is None:
        return rendered_command
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.bundled_runner.runner_wrapper import (
        RUNNER_COMMAND_PATH,
        RUNNER_MANIFEST_PATH,
        RUNNER_RUNTIME_PREFLIGHT_SCRIPT,
        build_manifest_payload,
        runner_wrapper_command,
    )

    try:
        preflight = await asyncio.wait_for(
            _provider_seams._exec_command_via_provider(
                _state.sandbox_id,
                ["bash", "-c", RUNNER_RUNTIME_PREFLIGHT_SCRIPT],
                provider_type=_resolved_provider,
                borrowed_provider=_state.dispatch_provider,
                cmd_timeout=30,
            ),
            timeout=_SANDBOX_IO_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise AgentBundleGrantError(
            "bootstrap.runtime_missing",
            f"runner runtime preflight failed: {type(exc).__name__}",
        ) from exc
    if getattr(preflight, "exit_code", None) != 0:
        raise AgentBundleGrantError(
            "bootstrap.runtime_missing",
            "runner image lacks farna-runner-wrapper, farna-bootstrapper, node or python3 (or wrapper preflight failed); use a first-party runner image or build one with the required runtime",
        )

    _bootstrap_grant = _state.agent_bundle_bootstrap.grant
    manifest = build_manifest_payload(
        agent_version_id=str(_bootstrap_grant.agent_version_id),
        expected_bundle_digest=_bootstrap_grant.bundle_digest,
        harness=_bootstrap_grant.agent_harness or "opencodev1",
        persona=_bootstrap_grant.agent_persona or "default",
        model=_bootstrap_grant.model_id or "default",
        prompt_path=_provider_seams._map_agent_path_for_provider(_state.dispatch_provider, _state.sandbox_id or "", "/home/user/prompt.md"),
        source="farna-control",
    )
    await asyncio.wait_for(
        _provider_seams._write_file_via_provider(
            _state.sandbox_id,
            RUNNER_MANIFEST_PATH,
            json.dumps(manifest, sort_keys=True),
            provider_type=_resolved_provider,
            borrowed_provider=_state.dispatch_provider,
        ),
        timeout=_SANDBOX_IO_TIMEOUT,
    )
    mapped_command = _provider_seams._map_agent_command_for_provider(
        _state.dispatch_provider,
        _state.sandbox_id or "",
        rendered_command,
    )
    await asyncio.wait_for(
        _provider_seams._write_file_via_provider(
            _state.sandbox_id,
            RUNNER_COMMAND_PATH,
            mapped_command,
            provider_type=_resolved_provider,
            borrowed_provider=_state.dispatch_provider,
        ),
        timeout=_SANDBOX_IO_TIMEOUT,
    )
    return runner_wrapper_command(RUNNER_MANIFEST_PATH, RUNNER_COMMAND_PATH)


async def _sandbox_final_drain_and_drift(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    watchdog: _SandboxWatchdog,
) -> None:
    """Phase M: final drain plus post-exec workspace-input drift detection.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Owns ``drift_results`` (published back in ``finally``).
    """
    sandbox = _state.sandbox
    _resolved_workspace_inputs: list[Any] = _state.resolved_workspace_inputs
    _drift_results: list[Any] = _state.drift_results
    try:
        # One final drain so the last growth (between the last tick and the
        # process exit) is captured before we read output.json. The probe is
        # fully guarded — on a dead sandbox it returns immediately.
        await watchdog.drain_sandbox_log()

        # FAR-800: detect workspace input drift AFTER the agent command.
        # This MUST happen even if drift detection itself fails (wrap in
        # try/except — the audit write must still occur).  Drift results
        # are attached to the envelope as first-class run flags.
        if _resolved_workspace_inputs:
            from farna.core.pipeline_engine.workspace_input_orchestration import (
                detect_workspace_input_drift,
            )

            try:
                _drift_results = await detect_workspace_input_drift(
                    sandbox,
                    _resolved_workspace_inputs,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning(
                    "workspace_input.drift_detection_error",
                    extra={"run_id": run_id, "node_id": node_id},
                    exc_info=True,
                )
                _drift_results = []

            # FAR-801: persist the drift audit record (best-effort).
            if _drift_results and session_factory is not None and run_id and org_id:
                try:
                    import uuid as _uuid

                    from farna.core.pipeline_engine.workspace_input_audit import (
                        record_drift,
                    )
                    from farna.db.models.run_node_outputs import FINAL_ATTEMPT_KEY

                    _final_shas = {d.dest: d.final_sha for d in _drift_results}
                    _run_uuid = _uuid.UUID(run_id)
                    _org_uuid = _uuid.UUID(org_id)
                    async with session_factory() as _audit_session, _audit_session.begin():
                        # FAR-801/RBAC: run_node_outputs + runs are RLS FORCE, so
                        # the drift write must run with the tenant context set or
                        # Postgres raises 42501 (swallowed by the best-effort
                        # except) and the row + drift flag never persist.
                        await set_rls_org(_audit_session, _org_uuid)
                        await record_drift(
                            _audit_session,
                            run_id=_run_uuid,
                            organisation_id=_org_uuid,
                            node_id=node_id,
                            attempt_key=FINAL_ATTEMPT_KEY,
                            final_shas=_final_shas,
                        )
                except Exception:
                    _log.exception(
                        "workspace_input.drift_audit_failed",
                        extra={"run_id": run_id, "node_id": node_id},
                    )
    finally:
        _state.drift_results = _drift_results


class _SandboxPreparedCommand(NamedTuple):
    """What command preparation hands to the exec phase (phases K-M)."""

    sandbox_envs: dict[str, str]
    wrapped_command: str
    #: The pre-redirect command (bridge-wrapped) for providers that build their
    #: own platform shell + log redirect via ``sandbox_shell_argv``.
    raw_command: str = ""


@dataclass(frozen=True)
class _SandboxPrepareCommandRequest:
    """The phase K-M setup inputs ``_sandbox_prepare_command`` consumes.

    Grouped into one immutable request so the helper takes the shared
    ``_state``/materialisation/runtime plus this bundle instead of a long
    keyword-only parameter list (Sonar S107). Field names and order mirror the
    former parameters exactly and the call site builds it from the same locals,
    so every value passed is unchanged.
    """

    node_id: str
    run_id: str
    org_id: str
    pipeline_id: str
    session_factory: Callable[..., Any] | None
    state: dict[str, Any]
    sandbox_mode: str
    rendered_agent_command: str
    start_time: float
    wallclock_budget_seconds: int | None
    loop_intercept_config: LoopInterceptConfig | None
    _resolved_provider: str
    node_def: dict[str, Any] = field(default_factory=dict)
    escalation_exemption: EscalationExemption | None = None


async def _sandbox_prepare_command(
    _state: _SandboxDispatchState,
    _materialised: _SandboxMaterialisation,
    _runtime: _SandboxExecRuntime,
    request: _SandboxPrepareCommandRequest,
) -> _SandboxPreparedCommand:
    """Phases K-M setup: environment, bridge and the final budget gate.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Every step is the pre-split body verbatim and runs inside the
    caller's command ``try`` so the same ``except`` arms classify its failures.
    The runtime (watchdog + artifact writers) is built by the caller, which
    publishes the watchdog to its own scope the instant it exists — exactly as
    the pre-split body did, so a later failure still leaves the watchdog
    visible to the post-``try`` guard.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    pipeline_id = request.pipeline_id
    session_factory = request.session_factory
    state = request.state
    sandbox_mode = request.sandbox_mode
    rendered_agent_command = request.rendered_agent_command
    start_time = request.start_time
    wallclock_budget_seconds = request.wallclock_budget_seconds
    loop_intercept_config = request.loop_intercept_config
    escalation_exemption = request.escalation_exemption
    _resolved_provider = request._resolved_provider
    sandbox_envs = await _sandbox_prepare_exec_environment(
        _state,
        _materialised,
        node_id=node_id,
        run_id=run_id,
        org_id=org_id,
        pipeline_id=pipeline_id,
        sandbox_mode=sandbox_mode,
        start_time=start_time,
        watchdog=_runtime.watchdog,
        wallclock_budget_seconds=wallclock_budget_seconds,
        agent_version_id=request.node_def.get("_resolved_agent_version_id"),
        node_def=request.node_def,
    )
    _bridge_wrapped_command = await _sandbox_wrap_command_with_bridge(
        _state,
        node_id=node_id,
        run_id=run_id,
        org_id=org_id,
        session_factory=session_factory,
        state=state,
        rendered_agent_command=rendered_agent_command,
        loop_intercept_config=loop_intercept_config,
        sandbox_envs=sandbox_envs,
        _resolved_provider=_resolved_provider,
        escalation_exemption=escalation_exemption,
    )
    # FAR-296 Phase 4a: wall-clock spend budget — non-tick path (final
    # check immediately before the command starts). A very slow bridge /
    # env setup may have consumed the budget; do not start the command
    # past the budget. ``_budget_killed`` may already be set by the
    # pre-lease check above (script mode) — guard against a double
    # kill/raise. Script mode only: same rationale as the pre-lease
    # check.
    _check_wallclock_budget_pre_run(
        sandbox_mode=sandbox_mode,
        wallclock_budget_seconds=wallclock_budget_seconds,
        start_time=start_time,
        watchdog=_runtime.watchdog,
        run_id=run_id,
        node_id=node_id,
    )
    sandbox_envs = _sandbox_map_exec_environment(
        _state.dispatch_provider,
        _state.sandbox_id or "",
        sandbox_envs,
    )
    _bridge_wrapped_command = await _maybe_wrap_agent_bundle_command(
        _state,
        _bridge_wrapped_command,
        _resolved_provider=_resolved_provider,
    )
    wrapped_command = _wrap_sandbox_command_with_log_redirect(_bridge_wrapped_command, _SANDBOX_LOG_PATH)
    return _SandboxPreparedCommand(
        sandbox_envs=sandbox_envs,
        wrapped_command=wrapped_command,
        raw_command=_bridge_wrapped_command,
    )


async def _sandbox_exec_command(
    _state: _SandboxDispatchState,
    _prepared: _SandboxPreparedCommand,
    _runtime: _SandboxExecRuntime,
    *,
    node_id: str,
    run_id: str,
    sandbox_mode: str,
    rendered_agent_command: str,
    sandbox_timeout: int,
) -> tuple[Any, str | None]:
    """Start the agent/script process and wait for it under the watchdog.

    Extracted from ``_sandbox_apply_policy_and_exec`` FAR-310 hardening
    wave 3). Raises exactly what the pre-split exec body raised; the caller's
    ``except`` arms (cancel / timeout / superseded / other) are unchanged and
    still surround this call.
    """
    watchdog = _runtime.watchdog
    _cmd_start_bound = min(sandbox_timeout, 120)
    _exec_process: Any = None
    _dispatch_provider = _provider_seams._require_dispatch_provider(_state.dispatch_provider)
    _bundle_bootstrap = getattr(_state, "agent_bundle_bootstrap", None)
    if _bundle_bootstrap is not None:
        from farna.core.agent_bundle_grants import run_agent_bundle_bootstrap_fetch

        await run_agent_bundle_bootstrap_fetch(
            _dispatch_provider,
            _state.sandbox_id or "",
            _bundle_bootstrap,
            timeout_seconds=min(120.0, float(sandbox_timeout)),
        )
    # FAR-1470: E2B/Docker/Kubernetes use bash, not sh — ``sh`` on the sandbox
    # image is dash, which has no ``pipefail`` and aborted any
    # ``set -euo pipefail`` agent command. bash -c (NOT -lc) matches today's env
    # behaviour exactly. The OS-sandboxed local provider supplies its own
    # platform shell + mapped log redirect via ``sandbox_shell_argv``.
    _command_argv = _sandbox_command_argv_for_provider(
        _dispatch_provider,
        _state.sandbox_id or "",
        wrapped_command=_prepared.wrapped_command,
        raw_command=_prepared.raw_command or _prepared.wrapped_command,
        log_path=_SANDBOX_LOG_PATH,
    )
    _stream_kwargs: dict[str, Any] = {}
    if getattr(_dispatch_provider, "supports_command_timeout", False):
        _stream_kwargs["cmd_timeout"] = sandbox_timeout
    _exec_process = await asyncio.wait_for(
        _dispatch_provider.exec_command_stream(
            _state.sandbox_id or "",
            _command_argv,
            environment=_prepared.sandbox_envs,
            **_stream_kwargs,
        ),
        timeout=_cmd_start_bound,
    )
    cmd_handle: Any = _exec_process
    _emit_script_span_event(
        "script.command_started",
        {
            "run_id": run_id,
            "node_id": node_id,
            "command": rendered_agent_command[:200] if sandbox_mode == "script" else "llm",
        },
    )
    return await _wait_command_with_exec_process(
        cmd_handle,
        total_timeout=sandbox_timeout,
        idle_timeout=_runtime.stall_timeout,
        last_activity=_runtime.stall.last_activity,
        on_tick=watchdog.tick,
        tick_interval=_SANDBOX_TAIL_INTERVAL,
        on_stdout=watchdog.on_stdout,
        on_stderr=watchdog.on_stderr,
    )


@dataclass(frozen=True)
class _SandboxApplyPolicyExecRequest:
    """The phase K-M inputs ``_sandbox_apply_policy_and_exec`` consumes.

    Grouped into one immutable request so the function takes the shared
    ``_state`` and the materialisation plus this bundle instead of a
    25-parameter keyword-only list (Sonar S107). Field names and order mirror
    the former parameters exactly and the call site builds it from the same
    locals, so every value passed is unchanged.
    """

    node_id: str
    run_id: str
    org_id: str
    pipeline_id: str
    session_factory: Callable[..., Any] | None
    state: dict[str, Any]
    node_def: dict[str, Any]
    sandbox_mode: str
    rendered_agent_command: str
    sandbox_timeout: int
    start_time: float
    stdout_cap: int
    stdout_retention_mode: str
    resource_limits: dict[str, Any] | None
    read_only: bool
    git_credentials: str | None
    single_pr_per_run: bool
    delivery_sentinel: str | None
    enable_heartbeat: bool
    watch_log_path: str | None
    stdout_percentage_delta: float | None
    watch_globs: list[str]
    wallclock_budget_seconds: int | None
    stall_timeout_override: Any
    loop_intercept_config: LoopInterceptConfig | None
    drained_chunks: list[str]
    _resolved_provider: str
    escalation_exemption: EscalationExemption | None = None


async def _sandbox_apply_policy_and_exec(
    _state: _SandboxDispatchState,
    _materialised: _SandboxMaterialisation,
    request: _SandboxApplyPolicyExecRequest,
) -> _SandboxExecOutcome:
    """Phases K-M: apply the enforced sandbox policy, run the agent/script
    command under the watchdog, then do the final drain and workspace-input
    drift detection.

    Extracted from ``_sandbox_agent_impl`` FAR-310 hardening wave 2) and
    decomposed into cohesive sub-phases FAR-310 hardening wave 3). The
    385-line nested ``try`` that runs the command is preserved verbatim — its
    ``except`` arms distinguish cancel-during-exec from cancel-during-provision
    and that distinction is load-bearing for the FAR-296 stage split.

    Each sub-phase binds from ``_state`` and publishes back in its own
    ``finally``; the sub-phases own disjoint field sets
    (``gh_guard_install_status``; ``artifact_writer`` /
    ``streaming_writer_instance`` / ``drain_fn``; ``script_lease_claimed``;
    ``bridge_server``; ``drift_results``), so none can clobber another's
    partial progress. ``stall_reason`` stays owned here because the command
    outcome overwrites it.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    pipeline_id = request.pipeline_id
    session_factory = request.session_factory
    state = request.state
    node_def = request.node_def
    sandbox_mode = request.sandbox_mode
    rendered_agent_command = request.rendered_agent_command
    sandbox_timeout = request.sandbox_timeout
    start_time = request.start_time
    stdout_cap = request.stdout_cap
    stdout_retention_mode = request.stdout_retention_mode
    resource_limits = request.resource_limits
    read_only = request.read_only
    git_credentials = request.git_credentials
    single_pr_per_run = request.single_pr_per_run
    delivery_sentinel = request.delivery_sentinel
    enable_heartbeat = request.enable_heartbeat
    watch_log_path = request.watch_log_path
    stdout_percentage_delta = request.stdout_percentage_delta
    watch_globs = request.watch_globs
    wallclock_budget_seconds = request.wallclock_budget_seconds
    stall_timeout_override = request.stall_timeout_override
    loop_intercept_config = request.loop_intercept_config
    drained_chunks = request.drained_chunks
    escalation_exemption = request.escalation_exemption
    _resolved_provider = request._resolved_provider
    stall_reason: str | None = _state.stall_reason
    # The watchdog is constructed by ``_sandbox_build_exec_runtime`` — i.e.
    # INSIDE the command ``try`` below — while the guard after that try's
    # handlers and the terminal return both read it. Bind it (and
    # ``cmd_result``, the other pre-try-unset name those reads touch) HERE,
    # ABOVE the outer ``try`` and therefore above the policy step: a failure in
    # the policy step, or in any other statement that precedes the watchdog's
    # construction, can then never reach the guard with an UNBOUND local and
    # replace the intended error with ``UnboundLocalError``. The exception that
    # prevented the construction is carried in ``_exec_runtime_exc`` so the
    # guard can re-raise it (see below) instead of discarding it.
    watchdog: _SandboxWatchdog | None = None
    cmd_result: Any = None
    _exec_runtime_exc: BaseException | None = None
    try:
        await _sandbox_apply_runtime_policy(
            _state,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            node_def=node_def,
            read_only=read_only,
            git_credentials=git_credentials,
            single_pr_per_run=single_pr_per_run,
            delivery_sentinel=delivery_sentinel,
            _resolved_provider=_resolved_provider,
        )

        try:
            _runtime = _sandbox_build_exec_runtime(
                _state,
                _SandboxBuildExecRuntimeRequest(
                    node_id=node_id,
                    run_id=run_id,
                    org_id=org_id,
                    sandbox_mode=sandbox_mode,
                    stdout_retention_mode=stdout_retention_mode,
                    resource_limits=resource_limits,
                    enable_heartbeat=enable_heartbeat,
                    watch_log_path=watch_log_path,
                    stdout_percentage_delta=stdout_percentage_delta,
                    watch_globs=watch_globs,
                    wallclock_budget_seconds=wallclock_budget_seconds,
                    stall_timeout_override=stall_timeout_override,
                    start_time=start_time,
                    stdout_cap=stdout_cap,
                    drained_chunks=drained_chunks,
                    _resolved_provider=_resolved_provider,
                ),
            )
            watchdog = _runtime.watchdog
            # Track the last time the agent emitted output so the idle
            # watchdog can fail fast on stalls FAR-97) — cleared here, before
            # the command runs, exactly as the pre-split body did.
            stall_reason = None
            _prepared = await _sandbox_prepare_command(
                _state,
                _materialised,
                _runtime,
                _SandboxPrepareCommandRequest(
                    node_id=node_id,
                    run_id=run_id,
                    org_id=org_id,
                    pipeline_id=pipeline_id,
                    session_factory=session_factory,
                    state=state,
                    sandbox_mode=sandbox_mode,
                    rendered_agent_command=rendered_agent_command,
                    start_time=start_time,
                    wallclock_budget_seconds=wallclock_budget_seconds,
                    loop_intercept_config=loop_intercept_config,
                    _resolved_provider=_resolved_provider,
                    node_def=node_def,
                    escalation_exemption=escalation_exemption,
                ),
            )
            cmd_result, stall_reason = await _sandbox_exec_command(
                _state,
                _prepared,
                _runtime,
                node_id=node_id,
                run_id=run_id,
                sandbox_mode=sandbox_mode,
                rendered_agent_command=rendered_agent_command,
                sandbox_timeout=sandbox_timeout,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            _log.warning(
                "sandbox_agent.command_timed_out",
                extra={
                    "node_id": node_id,
                    "timeout": sandbox_timeout,
                },
            )
            cmd_result = None
        except SupersededNodeError:
            # A superseded script lease (rowcount 0 in _store_script_lease)
            # must propagate as a RETRYABLE SupersededNodeError — never be
            # swallowed into a post-claim script failure. Raising here lets
            # the outer handler re-raise it to the executor's retry path.
            raise
        except EgressTokenMintDeniedError:
            # KEYS-04: a revoked run key (or revoked owner state / grant state)
            # refuses a new broker token and run credential BEFORE any agent
            # command runs. Propagate the typed fail-closed denial so the
            # executor records its named ``egress.broker_token_denied`` code —
            # never fold it into a generic command failure that would surface
            # as a terminal ``script.failed`` or a retryable
            # ``sandbox.no_output_json``.
            raise
        except Exception as _cee:
            from farna.core.agent_bundle_grants import AgentBundleGrantError

            if isinstance(_cee, AgentBundleGrantError):
                raise
            _log.exception(
                "sandbox_agent.command_failed",
                extra={
                    "node_id": node_id,
                    "exc_type": type(_cee).__name__,
                    "exc_msg": str(_cee)[:_MAX_ERROR_MSG],
                },
            )
            cmd_result = getattr(_cee, "result", None) or _cee
            if watchdog is None:
                # The failure predates the watchdog's construction, so there is
                # no command result to interpret: remember WHY so the guard
                # below can surface the real cause rather than a synthetic one.
                _exec_runtime_exc = _cee

        # Narrow watchdog for post-try/except uses (drain, budget checks,
        # finalize). The watchdog is constructed inside the try block, so on
        # the "nothing was caught and it is still None" path mypy may flag it
        # as possibly-unbound. Guard with a runtime check instead of assert
        # (assert is stripped under -O and is a SonarQube S5779 when inside a
        # broad try-except). ``watchdog`` and the exception below are pre-bound
        # above the outer ``try``, so this read is always defined.
        if watchdog is None:
            if _exec_runtime_exc is not None:
                # Re-raise the failure that prevented construction: it is the
                # dispatch's real cause, and replacing it with the synthetic
                # RuntimeError below both mis-states the stage ("provisioning
                # failed before sandbox creation" is false — provisioning
                # already succeeded) and hides any typed provider error from
                # the caller's ``_translate_provider_dispatch_error`` pass.
                raise _exec_runtime_exc
            raise RuntimeError("watchdog was not constructed — provisioning failed before sandbox creation")
        await _sandbox_final_drain_and_drift(
            _state,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            watchdog=watchdog,
        )
    finally:
        _state.stall_reason = stall_reason
    return _SandboxExecOutcome(cmd_result=cmd_result, watchdog=watchdog)


def _sandbox_capture_output_streams(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    cmd_result: Any,
    start_time: float,
    drained_chunks: list[str],
    stdout_cap: int,
) -> None:
    """Phase N: exit code, raw stream capture, redaction and truncation flags.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3).
    Redaction happens BEFORE truncation FAR-792) so the credential-scrubbing
    pass sees the full stream.

    Owns (binds from ``_state``, publishes back in ``finally``): ``elapsed``,
    ``exit_code``, ``stdout_len``, ``stderr_len``, ``stdout_truncated``,
    ``agent_stdout``, ``agent_stderr``, ``agent_stdout_raw``,
    ``agent_stderr_raw``.
    """
    elapsed: float = _state.elapsed
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    stdout_truncated: bool = _state.stdout_truncated
    agent_stdout: str = _state.agent_stdout
    agent_stderr: str = _state.agent_stderr
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    _stdout_cap = stdout_cap
    try:
        elapsed = time.monotonic() - start_time
        exit_code = getattr(cmd_result, "exit_code", -1)
        # The redirected log file is the process's real stdout — prefer the
        # drained content (which also survives a timeout where cmd_result is
        # None and would otherwise surface EMPTY output), falling back to the
        # SDK's captured stream for non-redirected (legacy) paths.
        agent_stdout_raw = "".join(drained_chunks) or (getattr(cmd_result, "stdout", "") or "")
        agent_stderr_raw = getattr(cmd_result, "stderr", "") or ""
        _stdout_len = len(agent_stdout_raw)
        _stderr_len = len(agent_stderr_raw)
        # FAR-792: redact BEFORE truncation so credential-scrubbing sees the
        # full stream, then slice to the node's effective retention cap.
        agent_stdout = _redact_raw_output(agent_stdout_raw)[:_stdout_cap]
        agent_stderr = _redact_raw_output(agent_stderr_raw)[:_stdout_cap]
        stdout_truncated = _stdout_len > _stdout_cap
        if stdout_truncated or _stderr_len > _stdout_cap:
            _log.warning(
                "sandbox_agent.stdout_stderr_truncated",
                extra={
                    "node_id": node_id,
                    "run_id": run_id,
                    "retention_cap_bytes": _stdout_cap,
                    "stderr_truncated": _stderr_len > _stdout_cap,
                    "stdout_length": _stdout_len,
                    "stderr_length": _stderr_len,
                },
            )
    finally:
        _state.elapsed = elapsed
        _state.exit_code = exit_code
        _state.stdout_len = _stdout_len
        _state.stderr_len = _stderr_len
        _state.stdout_truncated = stdout_truncated
        _state.agent_stdout = agent_stdout
        _state.agent_stderr = agent_stderr
        _state.agent_stdout_raw = agent_stdout_raw
        _state.agent_stderr_raw = agent_stderr_raw


def _host_recorded_escalation(_state: _SandboxDispatchState) -> HostEscalation | None:
    """The callback server's host-recorded escalation decision, or None.

    The server instance is created per node execution; only a guardrail
    actually evaluated by THIS server can have produced this record, so it is
    the authenticated suspension signal. Defensive against a
    non-server / mock ``bridge_server``: only a genuine :class:`HostEscalation`
    returned by a callable ``recorded_escalation`` is trusted.
    """
    recorded = getattr(_state.bridge_server, "recorded_escalation", None)
    if not callable(recorded):
        return None
    escalation = recorded()
    return escalation if isinstance(escalation, HostEscalation) else None


async def _sandbox_derive_command_error(
    _state: _SandboxDispatchState,
    *,
    cmd_result: Any,
    watchdog: Any,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    sandbox_mode: str,
    sandbox_timeout: int,
    delivery_sentinel: str | None,
    stdout_cap: int,
    _resolved_provider: str,
) -> str:
    """Host-recorded escalation detection + stall/timeout terminal path.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3).
    Raises :class:`LoopEscalationRequiredError` when the callback server recorded an
    in-loop escalation verdict; otherwise returns the derived
    ``command_error`` for the success path; when the command produced no result
    at all it delegates to ``_sandbox_stall_or_timeout``, which retains the raw
    evidence and raises the same terminal error the pre-split body raised.

    Mutates no dispatch state: every branch either returns the derived
    ``command_error`` or raises.
    """
    exit_code: int = _state.exit_code
    agent_stdout_raw: str = _state.agent_stdout_raw

    # A timed-out command leaves ``cmd_result`` as None: the run timed
    # out (1800s node timeout) with COMPLETELY EMPTY stdout/stderr and
    # exit_code -1. Surface a clear explanation instead of silently
    # returning an empty-summary failure. A STALLED command (idle
    # watchdog fired, FAR-98) carries a distinct stall_reason so the
    # two failure modes are distinguishable.
    command_error: str = ""
    # FAR-1694 S3: suspend ONLY on the host-recorded escalation decision the
    # callback server made itself. The stdout marker is agent-controlled and
    # never drives control flow — a forged marker without a host record falls
    # through to the ordinary failure explanation below.
    host_escalation = _host_recorded_escalation(_state)
    if host_escalation is not None:
        raise LoopEscalationRequiredError(host_escalation)
    _bridge_escalation_error = _bridge_escalation_failure_detail(exit_code, agent_stdout_raw)
    if _bridge_escalation_error is not None:
        command_error = _bridge_escalation_error
    elif cmd_result is None:
        await _sandbox_stall_or_timeout(
            _state,
            cmd_result=cmd_result,
            watchdog=watchdog,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            sandbox_mode=sandbox_mode,
            sandbox_timeout=sandbox_timeout,
            delivery_sentinel=delivery_sentinel,
            stdout_cap=stdout_cap,
            _resolved_provider=_resolved_provider,
        )
    return command_error


async def _sandbox_stall_or_timeout(
    _state: _SandboxDispatchState,
    *,
    cmd_result: Any,
    watchdog: Any,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    sandbox_mode: str,
    sandbox_timeout: int,
    delivery_sentinel: str | None,
    stdout_cap: int,
    _resolved_provider: str,
) -> NoReturn:
    """The no-``cmd_result`` (idle stall / total timeout) terminal path.

    Extracted from ``_sandbox_derive_command_error`` FAR-310 hardening
    wave 3): retains the bounded raw evidence (``_sandbox_retain_stall_evidence``
    fetches the kill reason while the sandbox is still alive, kills it before
    reading ``output.json``, and persists the artifacts + marker), then raises
    the exact terminal error the pre-split body raised. Always raises, so it
    mutates no dispatch state.
    """
    command_error, _stall_source = await _sandbox_retain_stall_evidence(
        _state,
        cmd_result=cmd_result,
        node_id=node_id,
        run_id=run_id,
        org_id=org_id,
        session_factory=session_factory,
        sandbox_timeout=sandbox_timeout,
        delivery_sentinel=delivery_sentinel,
        stdout_cap=stdout_cap,
        _resolved_provider=_resolved_provider,
    )
    _script_lease_claimed: bool = _state.script_lease_claimed
    if watchdog.budget_killed:
        # FAR-296 Phase 3b-3: the platform-side resource-cap killer
        # fired — the sandbox was killed for exceeding its limits.
        # TERMINAL (never retryable, exactly-once) and distinct from
        # an unknown side-effect state: the kill REASON is known.
        raise ScriptBudgetKilledError(_script_budget_killed_message(node_id)) from None
    if _is_script_post_claim_fault(sandbox_mode, _script_lease_claimed):
        # FAR-296 Phase 2 stage-split (3): the script PROCESS started
        # (fencing lease claimed) and was terminated mid-execution
        # (timeout / budget / watchdog) with exit undetermined — the
        # side effect may or may not have happened. Never retryable:
        # escalate to needs-human via ``script.side_effect_unknown``.
        raise ScriptSideEffectUnknownError("Script-mode sandbox terminated mid-execution (side effect unknown): " + (command_error or f"no output within {sandbox_timeout}s"))
    # FAR-1994: the agent burned tokens before the stall/timeout. The
    # retained raw stdout carries opencode ``step_finish`` counters; the
    # failure records ZERO without them. Recover them (agent-reported)
    # so the terminal write prices the work the agent actually did.
    _stall_failure = SandboxNodeFailedError(
        command_error or f"Sandbox agent command failed (no output within {sandbox_timeout}s)",
        node_id=node_id,
    )
    _attach_recovered_token_usage(_stall_failure, _stall_source)
    raise _stall_failure


async def _sandbox_retain_stall_evidence(  # NOSONAR S3776 - one contiguous stall/timeout evidence step; kill-before-read ordering + per-arm persistence are a single FAR-97/FAR-811 contract
    _state: _SandboxDispatchState,
    *,
    cmd_result: Any,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    sandbox_timeout: int,
    delivery_sentinel: str | None,
    stdout_cap: int,
    _resolved_provider: str,
) -> tuple[str, str]:
    """Retain the bounded raw evidence for an idle stall / total timeout.

    Extracted from ``_sandbox_stall_or_timeout`` FAR-310 hardening wave 3):
    fetch the kill reason while the sandbox is still alive, kill it before
    ``output.json`` can be read, persist the over-cap stdout/stderr artifacts
    and the raw-output marker. Returns ``(command_error, stall_source)`` for
    the terminal classification. Mutates no dispatch state beyond the
    FAR-844 streaming-writer ``cleanup()``.

    ``cmd_result`` is None by construction (the caller only enters this path in
    that branch) and is taken as a parameter so the FAR-188 source-selection
    branch below evaluates exactly as it did in the pre-split body.
    """
    sandbox = _state.sandbox
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    attempt_key: str | None = _state.attempt_key
    _streaming_writer_instance = _state.streaming_writer_instance
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    stdout_truncated: bool = _state.stdout_truncated
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    stall_reason: str | None = _state.stall_reason
    _stdout_cap = stdout_cap

    command_error = stall_reason or f"Sandbox agent command produced no output within {sandbox_timeout}s. No stdout/stderr was captured — the agent likely hung before writing any result."
    # The E2B kill reason only lives in the sandbox logs, and the logs
    # endpoint only serves live sandboxes — fetch the tail BEFORE the
    # kill below FAR-97 observability).
    # Deliberately fire-and-forget: the tail is not consumed here; the pre-kill probe is the FAR-97 observability contract. FAR-2977: the diagnostic fetch degrades an air-gap refusal to "" so the kill + evidence retention below still run.
    await _provider_seams._read_diagnostic_log_tail_via_provider(_sandbox_id, max_bytes=6000, provider_type=_resolved_provider, borrowed_provider=_dispatch_provider)
    # The command stalled or timed out. Kill the sandbox BEFORE
    # reading output.json: the interrupted-but-alive process could
    # otherwise write a fabricated completion in the grace window
    # FAR-97 — Improve Tests reported "improvement applied" with
    # changed_files: [] exactly this way).
    try:
        await asyncio.wait_for(
            sandbox.kill(request_timeout=_OUTPUT_READ_TIMEOUT),
            timeout=_OUTPUT_READ_TIMEOUT,
        )
    except Exception:
        _log.exception(
            "sandbox_agent.kill_before_output_read_failed",
            extra={"node_id": node_id},
        )
    # A6: a stall or total timeout is a retryable sandbox-infra
    # failure — RAISE (never a silent completed/wrong-success node).
    # FAR-188: output.json was never read, so retain the captured
    # stdout as the raw evidence — a pr_url created before the stall
    # must not be lost either. The drain window keeps only the last
    # _MAX_DRAIN_WINDOW (512KB) tail, so the marker's raw_output is
    # a bounded tail (documented in _retain_raw_output_marker).
    _stall_source: str = agent_stdout_raw
    if cmd_result is not None:
        _sdk_stdout = str(getattr(cmd_result, "stdout", "") or "")
        if len(_sdk_stdout) > len(_stall_source):
            _stall_source = _sdk_stdout
    # FAR-811: when redacted stdout exceeds the retention cap, persist
    # the full redacted transcript to the artifact store and attach the
    # pointer to the stall marker — mirrors the success path's
    # _persist_full_stdout_artifact call so downstream consumers can
    # retrieve the full transcript instead of only the truncated tail.
    # FAR-811: when the stall/timeout fires and stdout exceeds the
    # retention cap, persist the full redacted transcript to the artifact
    # store and attach the pointer to the stall marker — mirrors the
    # success path's _persist_full_stdout_artifact call so downstream
    # consumers can retrieve the full transcript instead of only the
    # truncated tail.
    #
    # When cmd_result is None (stall/timeout), the drain window has
    # already bounded _drained_chunks to _stdout_cap bytes, so
    # agent_stdout_raw may appear under-cap even though the sandbox log
    # is larger.  A fresh read of the log file detects the true size and
    # feeds the artifact store with the full redacted content.
    _stall_stdout_artifact: dict[str, Any] | None = None
    _stall_full_stdout: str | None = None
    if cmd_result is None:
        try:
            _fresh_log = await asyncio.wait_for(
                _provider_seams._read_file_via_provider(
                    _sandbox_id,
                    _SANDBOX_LOG_PATH,
                    provider_type=_resolved_provider,
                    borrowed_provider=_dispatch_provider,
                ),
                timeout=_SANDBOX_TAIL_READ_TIMEOUT,
            )
            _fresh_text = _fresh_log if isinstance(_fresh_log, str) else bytes(_fresh_log).decode("utf-8", "replace")
            if len(_fresh_text) > _stdout_cap:
                _stall_full_stdout = _fresh_text
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug(
                "sandbox_agent.stall_fresh_log_read_failed",
                extra={"node_id": node_id},
            )
    if stdout_truncated or _stall_full_stdout is not None:
        # FAR-844: clean up the streaming writer's raw file before the
        # stall path writes its own artifact (fresh read content, not
        # the drain-window content the streaming writer captured).
        if _streaming_writer_instance is not None and not _streaming_writer_instance.finalized:
            try:
                _streaming_writer_instance.cleanup()
            except Exception:
                _log.debug(
                    "sandbox_agent.streaming_writer_cleanup_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        _redacted_for_artifact = _redact_raw_output(_stall_full_stdout if _stall_full_stdout is not None else agent_stdout_raw)
        _stall_stdout_artifact = _persist_full_stdout_artifact(
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=attempt_key,
            node_cap=_stdout_cap,
            redacted_stdout=_redacted_for_artifact,
        )
    # FAR-879: stderr parity — persist the full redacted stderr
    # transcript on the stall/timeout path too.
    _stall_stderr_artifact: dict[str, Any] | None = None
    if _stderr_len > _stdout_cap:
        _stall_stderr_artifact = _persist_full_stderr_artifact(
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=attempt_key,
            node_cap=_stdout_cap,
            redacted_stderr=_redact_raw_output(agent_stderr_raw),
        )
    await _retain_raw_output_marker(
        session_factory,
        _RawOutputMarkerRequest(
            run_id=run_id,
            org_id_raw=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
            summary=("Sandbox agent command stalled/timed out — raw stdout retained (bounded to the node's retention cap)"),
            source=_stall_source,
            parse_error=command_error,
            exit_code=exit_code,
            stdout_length=_stdout_len,
            stderr_length=_stderr_len,
            delivery_sentinel=delivery_sentinel,
            max_artifact_bytes=_stdout_cap,
            stdout_artifact=_stall_stdout_artifact,
            stderr_artifact=_stall_stderr_artifact,
        ),
    )
    return command_error, _stall_source


async def _raise_on_runner_wrapper_error(
    _state: _SandboxDispatchState,
    *,
    provider_type: str,
) -> None:
    """Consume the typed wrapper error envelope before output.json handling."""
    if _state.agent_bundle_bootstrap is None:
        return
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.bundled_runner.runner_wrapper import ERROR_FILE

    raw = ""
    try:
        raw = await asyncio.wait_for(
            _provider_seams._read_file_via_provider(
                _state.sandbox_id,
                ERROR_FILE,
                provider_type=provider_type,
                borrowed_provider=_state.dispatch_provider,
            ),
            timeout=_SANDBOX_IO_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        raw = ""
    payload: dict[str, Any] | None = None
    if raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("error_code"), str) and parsed["error_code"]:
            payload = parsed
    if payload is not None:
        code = str(payload["error_code"])
        detail = str(payload.get("detail") or code)[:500]
        raise AgentBundleGrantError(code, detail)
    if _state.exit_code == 78:
        raise AgentBundleGrantError("bootstrap.wrapper_failed", "runner wrapper exited without a typed error envelope")


async def _sandbox_read_output_json(
    _state: _SandboxDispatchState,
    *,
    cmd_result: Any,
    node_id: str,
    command_error: str,
    sandbox_timeout: int,
    start_time: float,
    _resolved_provider: str,
) -> tuple[str, str]:
    """Phase O: read and parse ``output.json`` from the sandbox.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3).
    Owns ``output_json`` (published back in ``finally``); returns the raw file
    content and the read-error detail the later phases retain as evidence.
    """
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    output_json: Any = _state.output_json
    raw_output: str = ""
    output_read_error: str = ""
    try:
        if cmd_result is not None:
            try:
                _remaining_after_cmd = max(_OUTPUT_READ_TIMEOUT, sandbox_timeout - (time.monotonic() - start_time))
                raw_output = await asyncio.wait_for(
                    _provider_seams._read_file_via_provider(
                        _sandbox_id,
                        "/home/user/output.json",
                        provider_type=_resolved_provider,
                        borrowed_provider=_dispatch_provider,
                    ),
                    timeout=_remaining_after_cmd,
                )
                output_json = json.loads(raw_output)
            except asyncio.CancelledError:
                raise
            except Exception as _read_exc:
                output_read_error = f"{type(_read_exc).__name__}: {str(_read_exc)[:_MAX_ERROR_MSG]}"
                _log.info(
                    "sandbox_agent.no_output_json",
                    extra={
                        "node_id": node_id,
                        "exit_code": exit_code,
                        "command_error": command_error,
                        "output_read_error": output_read_error,
                        "stdout_length": _stdout_len,
                        "stderr_length": _stderr_len,
                        "sandbox_id": _sandbox_id,
                    },
                )
    finally:
        _state.output_json = output_json
    return raw_output, output_read_error


async def _sandbox_reject_unusable_output(
    _state: _SandboxDispatchState,
    *,
    raw_output: str,
    output_read_error: str,
    watchdog: Any,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    sandbox_mode: str,
    delivery_sentinel: str | None,
    stdout_cap: int,
    _resolved_provider: str,
    sandbox_timeout: int,
) -> None:
    """FAR-188: retain evidence for, and reject, an unusable ``output.json``.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3).
    ``output_json is None`` (read failure / JSON null) raises the same terminal
    error the pre-split body raised; a PARSEABLE non-dict value retains the
    marker and returns so the caller can fall through to the shaping path.

    Mutates no dispatch state — every branch either raises or returns.
    """
    output_json: Any = _state.output_json
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    attempt_key: str | None = _state.attempt_key
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    _script_lease_claimed: bool = _state.script_lease_claimed
    _stdout_cap = stdout_cap

    if output_json is None or not isinstance(output_json, dict):
        # Evidence is the UNION of raw sources — the file content AND
        # the captured stdout (a pr_url echoed to stdout when output.json
        # is present-but-malformed must be found). pr_url is extracted
        # from the FULL pre-truncation source, then raw_output is
        # truncated for storage (inside the builder).
        #
        # FAR-2929: the captured STDERR is included too, as a BOUNDED tail at
        # the FRONT. The live command merges stderr into stdout (``2>&1``), so
        # the model-fallback tail normally arrives in the stdout section and the
        # separately captured stderr is usually empty — but a non-redirected
        # provider keeps its fatal lines on stderr. The marker's ``raw_output``
        # is HEAD-truncated, so a stderr tail appended LAST (after a large
        # stdout) was cut entirely; placing its bounded tail first guarantees
        # the diagnostic survives the head truncation.
        _stderr_marker_tail = _bounded_tail(agent_stderr_raw, _NO_OUTPUT_STDERR_TAIL)
        _raw_parts = [p for p in (_stderr_marker_tail, _normalize_marker_text(raw_output), agent_stdout_raw) if p]
        _raw_combined = "\n".join(_raw_parts)
        if output_json is None:
            _parse_error = output_read_error or "output.json is empty or JSON null"
            await _retain_raw_output_marker(
                session_factory,
                _RawOutputMarkerRequest(
                    run_id=run_id,
                    org_id_raw=org_id,
                    node_id=node_id,
                    attempt_key=attempt_key,
                    summary="Sandbox agent produced no parseable output.json — raw output retained",
                    source=_raw_combined,
                    parse_error=_parse_error,
                    exit_code=exit_code,
                    stdout_length=_stdout_len,
                    stderr_length=_stderr_len,
                    delivery_sentinel=delivery_sentinel,
                    max_artifact_bytes=_stdout_cap,
                ),
            )
            # FAR-197: surface WHY the agent failed. The captured
            # stdout/stderr tails plus the E2B log tail (the only place
            # the kill reason lives) are fetched BEFORE the finally-block
            # kill, while the sandbox is still alive — the logs endpoint
            # only serves live sandboxes.
            _no_output_log_tail = await _provider_seams._read_diagnostic_log_tail_via_provider(_sandbox_id, max_bytes=6000, provider_type=_resolved_provider, borrowed_provider=_dispatch_provider)
            if watchdog.budget_killed:
                # FAR-296 Phase 3b-3: the platform-side resource-cap killer
                # fired. On the REAL kill path the command handle raises an
                # e2b SandboxException (not TimeoutError), which lands here
                # with cmd_result non-None and output.json unreadable — the
                # kill REASON is known, so never misclassify as
                # script.invalid_output / script.side_effect_unknown.
                raise ScriptBudgetKilledError(_script_budget_killed_message(node_id)) from None
            if _is_script_post_claim_fault(sandbox_mode, _script_lease_claimed):
                # FAR-296 Phase 2 stage-split (2): the script PROCESS
                # started (lease claimed) and produced no parseable
                # output.json — post-claim, TERMINAL (never retryable).
                raise ScriptInvalidOutputError(
                    _build_no_output_message(
                        exit_code=exit_code,
                        stdout_raw=agent_stdout_raw,
                        stderr_raw=agent_stderr_raw,
                        sandbox_id=_sandbox_id,
                        read_raw=raw_output,
                        read_error=output_read_error,
                        log_tail=_no_output_log_tail,
                    )
                )
            # FAR-1994: no parseable output.json, but the retained raw
            # output (the FULL pre-display-slice source) still carries the
            # agent's opencode ``step_finish`` token counters. Recover them
            # as agent-reported usage so the terminal write is not a false
            # zero; a parse failure attaches nothing (fail-open).
            _no_output_failure = SandboxNodeFailedError(
                _build_no_output_message(
                    exit_code=exit_code,
                    stdout_raw=agent_stdout_raw,
                    stderr_raw=agent_stderr_raw,
                    sandbox_id=_sandbox_id,
                    read_raw=raw_output,
                    read_error=output_read_error,
                    log_tail=_no_output_log_tail,
                ),
                node_id=node_id,
            )
            _attach_recovered_token_usage(_no_output_failure, _raw_combined)
            # FAR-2929: record the raw transient evidence (one completed step?
            # how much of the node budget spent?) so the retry policy can allow
            # one extra attempt for a transient early no-output without
            # widening the deterministic two-attempt cap.
            _attach_no_output_transient_signal(
                _no_output_failure,
                stdout_raw=agent_stdout_raw,
                elapsed_seconds=_state.elapsed,
                sandbox_timeout=sandbox_timeout,
            )
            raise _no_output_failure
        # Parseable non-dict output: retain the marker, do NOT raise —
        # fall through to the shared shaping path below.
        await _retain_raw_output_marker(
            session_factory,
            _RawOutputMarkerRequest(
                run_id=run_id,
                org_id_raw=org_id,
                node_id=node_id,
                attempt_key=attempt_key,
                summary="Sandbox agent output.json parsed to a non-dict value — raw output retained",
                source=_raw_combined,
                parse_error=f"output.json parsed to non-dict type {type(output_json).__name__}",
                exit_code=exit_code,
                stdout_length=_stdout_len,
                stderr_length=_stderr_len,
                delivery_sentinel=delivery_sentinel,
                max_artifact_bytes=_stdout_cap,
            ),
        )
