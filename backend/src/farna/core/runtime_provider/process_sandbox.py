"""ProcessSandbox — OS-sandboxed command execution via Microsoft Execution Containers (MXC).

FAR-3279: a Docker-less native install must be able to run a ``sandbox_agent``
node without a container engine. MXC (MIT, v1.0.0) is a cross-platform *OS*
sandbox (Windows ProcessContainer, Linux Bubblewrap, macOS Seatbelt) with no VM
boundary. The Python backend invokes the platform executor binaries
(``wxc-exec.exe`` / ``lxc-exec`` / ``mxc-exec-mac``) with a JSON request against
the stable ``1.0.0`` schema — rather than embedding an SDK.

What this module owns
---------------------
- **Executor resolution** (the contract shared with FAR-3318):
  ``FARNA_CONTROL_MXC_EXECUTOR`` → ``<install_root>/mxc/<platform binary>`` →
  ``PATH``. Packaging the binaries is FAR-3318; this module never downloads.
- **Host/backend discovery** — ``<executor> --probe`` with no sandbox spawn, so
  a dispatch can discover support *before* the first run and fail closed with a
  typed error instead of silently dropping a control the host cannot enforce.
- **Request construction** — workspace read-write, an explicit temp read-write,
  explicit read-only tool paths, and **capability-based network deny by
  default** (empty ``processContainer.capabilities``; no ``internetClient``).
  Schema 0.8 explicit egress rules do not work on the AppContainer fallback, so
  the enforceable control here is the absence of the ``internetClient``
  capability. A profile may opt in to network via an explicit setting.
- **Command execution** — spawn the executor, capture stdout/stderr/exit code,
  and map start failures to a typed :class:`SandboxExecutorUnavailableError`
  (never swallowed).

Environment scrubbing
---------------------
The child process gets an **explicit allowlist** (``process.env`` in the request
is used verbatim with ``inheritDefaultEnv`` false), so a running agent never
inherits ``FERNET_KEY``, ``SECRET_KEY``, ``DATABASE_URL`` or connector secrets
from the backend process. ``ProcessSandbox._build_environment`` is the single
owner of that allowlist. On Windows the MXC process-container backend *rejects*
a supplied ``process.env`` that omits ``SYSTEMROOT`` and ``LOCALAPPDATA``
(presence-only requirement), so those are always included there.

Not a VM boundary
-----------------
MXC's process backends isolate the process (filesystem grants, capability-based
network denial, UI-lockdown job objects) but share the host kernel. This is
stated explicitly wherever a runner tier is described.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from farna.core.runtime_provider import ExecResult, RuntimeProviderError

_log = logging.getLogger(__name__)

#: Env var naming an explicit executor path (highest-priority resolution step).
MXC_EXECUTOR_ENV = "FARNA_CONTROL_MXC_EXECUTOR"
#: Env var naming the install root whose ``mxc/`` subdir holds the executor.
MXC_INSTALL_ROOT_ENV = "FARNA_CONTROL_MXC_INSTALL_ROOT"

#: The exact MXC request schema this adapter authors. ``1.0.0`` is the first
#: stable contract; a spelling mismatch is rejected by the executor.
MXC_SCHEMA_VERSION = "1.0.0"

#: The ``containment`` value per platform (the concrete process backend).
_CONTAINMENT_BY_PLATFORM: dict[str, str] = {
    "win32": "processcontainer",
    "linux": "bubblewrap",
    "darwin": "seatbelt",
}

#: The executor binary name per platform (packaging contract).
_EXECUTOR_NAME_BY_PLATFORM: dict[str, str] = {
    "win32": "wxc-exec.exe",
    "linux": "lxc-exec",
    "darwin": "mxc-exec-mac",
}

_DEFAULT_COMMAND_TIMEOUT_SECONDS = 300
_GRACE_KILL_TIMEOUT = 5
_WAIT_FOR_EXIT_SECONDS = 10.0
_PROBE_TIMEOUT_SECONDS = 60
_DISCOVERY_CACHE_TTL_SECONDS = 30.0
#: Extra wall-clock headroom over ``policy.command_timeout_seconds`` so the
#: executor's own timeout can fire first, with a hard outer kill as the bound.
_COMMAND_TIMEOUT_GRACE_SECONDS = 15.0

#: Environment variables passed through to the *executor* process itself (its
#: own launcher environment — never the sandboxed child's). Kept minimal so the
#: executor cannot observe backend secrets either.
_EXECUTOR_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "SystemRoot",
    "WINDIR",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)

#: Environment variables the sandboxed *child* receives, when present in the
#: backend process. This is the whole scrub allowlist: anything not named here
#: is dropped, so ``FERNET_KEY`` / ``SECRET_KEY`` / ``DATABASE_URL`` and every
#: connector/model secret never cross into the agent.
_CHILD_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    # Windows process-container presence-only requirements.
    "SYSTEMROOT",
    "SystemRoot",
    "LOCALAPPDATA",
    "WINDIR",
    "PATHEXT",
    "COMSPEC",
)


class SandboxExecutorUnavailableError(RuntimeProviderError):
    """The MXC executor could not be resolved — dispatch must fail closed.

    Carries the resolution steps that were tried and the remediation, so a
    caller (dispatch, doctor, Runners status) can name the missing binary
    rather than surfacing an opaque process-start error. ``reason`` is a typed
    discriminator (``"missing"`` = no executor resolved; ``"unusable"`` = an
    executor resolved but failed to start/probe), so every status surface
    classifies the same host state with one vocabulary instead of parsing
    message text.
    """

    def __init__(self, message: str, *, reason: Literal["missing", "unusable"] = "unusable") -> None:
        super().__init__(message)
        self.reason: Literal["missing", "unusable"] = reason


#: The only supported OS-sandbox engine for a ``local`` profile.
LOCAL_SANDBOX_ENGINE = "mxc"


class LocalSandboxConfigError(ValueError):
    """A ``local`` profile is missing (or mis-declares) its required sandbox setting.

    A ``local`` profile is OS-sandboxed only; it cannot be created, saved or
    dispatched without an explicit ``config_json.sandbox.engine = "mxc"``. This
    is a :class:`ValueError` so the environment-profile create/update routes
    already map it to a 422 (a user-input refusal), and dispatch wraps it in its
    own typed config error.
    """


def require_local_sandbox_setting(config_json: dict[str, Any] | None) -> str:
    """Return the declared sandbox engine, or raise :class:`LocalSandboxConfigError`.

    Accepts either ``config_json.sandbox.engine`` (canonical) or a bare
    ``config_json.sandbox`` string.
    """
    cfg = config_json or {}
    sandbox = cfg.get("sandbox")
    engine: Any = None
    if isinstance(sandbox, str):
        engine = sandbox
    elif isinstance(sandbox, dict):
        engine = sandbox.get("engine")
    if not engine:
        raise LocalSandboxConfigError(
            "A 'local' environment profile must declare an OS sandbox: set config_json.sandbox.engine = 'mxc'. The local runner is OS-sandboxed only and will not run without an explicit sandbox setting. If no OS sandbox is available on this host, use a Docker or E2B runner profile instead."
        )
    normalized = str(engine).strip().lower()
    if normalized != LOCAL_SANDBOX_ENGINE:
        raise LocalSandboxConfigError(f"Unsupported local sandbox engine '{engine}'. The only supported engine is '{LOCAL_SANDBOX_ENGINE}'. The local runner is OS-sandboxed only.")
    return LOCAL_SANDBOX_ENGINE


#: The single refusal rule for a control the OS-sandboxed local runner cannot
#: enforce. Every caller (profile create/save guard, local dispatch routing and
#: ``LocalRuntimeProvider.apply_isolation``) routes through
#: :func:`unsupported_local_control`, so the two vocabularies can never drift.
def unsupported_local_control(
    *,
    read_only: bool = False,
    egress_allowlist: object | None = None,
    git_credentials: object | None = None,
    network_policy: str | None = None,
) -> str | None:
    """Return a description of a requested control the OS sandbox cannot enforce.

    Returns ``None`` when every requested control is enforceable: workspace
    read-write, capability-based network deny (``none``) and the explicit
    ``outbound`` opt-in.
    """
    if read_only:
        return "a read-only workspace seal"
    if egress_allowlist:
        return "a selective egress allowlist"
    if (network_policy or "").strip().lower() == "selected":
        return "a selective egress allowlist (network_policy='selected')"
    if git_credentials:
        return "git credential scoping"
    return None


def local_unsupported_controls(config_json: dict[str, Any] | None, network_policy: str | None) -> str | None:
    """Profile-level wrapper over :func:`unsupported_local_control`.

    Reads the supported control keys out of ``config_json.sandbox`` (read_only,
    egress_allowlist, git_credentials) and the profile's ``network_policy``,
    then delegates the refusal decision to the ONE owner above.
    """
    sandbox = (config_json or {}).get("sandbox")
    sandbox_dict = sandbox if isinstance(sandbox, dict) else {}
    return unsupported_local_control(
        read_only=bool(sandbox_dict.get("read_only")),
        egress_allowlist=sandbox_dict.get("egress_allowlist"),
        git_credentials=sandbox_dict.get("git_credentials"),
        network_policy=network_policy,
    )


@dataclass(frozen=True)
class SandboxExecutorInfo:
    """The discovered executor and its host/backend capabilities."""

    path: str
    tier: str | None
    needs_dacl_augmentation: bool
    warnings: tuple[str, ...] = ()
    probes: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        """One-line human summary for doctor / Runners status surfaces."""
        tier = self.tier or "unknown"
        detail = f"executor={self.path}; tier={tier}"
        if self.needs_dacl_augmentation:
            detail += "; needs DACL augmentation (host-prep recommended)"
        return detail


@dataclass(frozen=True)
class SandboxPolicy:
    """The enforceable policy for one sandboxed command.

    - ``workspace_dir``: the one directory granted read-write.
    - ``temp_dir``: a scratch directory granted read-write (defaults to the
      workspace when not supplied).
    - ``readonly_paths``: explicit tool directories granted read-only.
    - ``allow_network``: capability-based deny is the default; ``True`` adds the
      ``internetClient`` capability (an explicit profile opt-in).
    - ``command_timeout_seconds``: wall-clock cap mapped to ``process.timeout``.
    - ``extra_env``: explicitly configured variables (the only additions beyond
      the fixed scrub allowlist).
    """

    workspace_dir: str
    temp_dir: str | None = None
    readonly_paths: tuple[str, ...] = ()
    allow_network: bool = False
    command_timeout_seconds: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS
    extra_env: tuple[tuple[str, str], ...] = ()


def platform_executor_name() -> str | None:
    """Return the platform executor binary name, or ``None`` if unsupported."""
    return _EXECUTOR_NAME_BY_PLATFORM.get(sys.platform)


def _platform_containment() -> str:
    """Return the concrete ``containment`` backend for this platform."""
    containment = _CONTAINMENT_BY_PLATFORM.get(sys.platform)
    if containment is None:
        raise SandboxExecutorUnavailableError(f"The OS sandbox is not supported on platform '{sys.platform}'. Supported platforms are Windows (wxc-exec.exe), Linux (lxc-exec) and macOS (mxc-exec-mac). Use the Docker or E2B runner tier instead.", reason="unusable")
    return containment


def _default_install_root() -> str | None:
    """Return the configured install root, if any (packaging is FAR-3318)."""
    explicit = (os.environ.get(MXC_INSTALL_ROOT_ENV) or "").strip()
    return explicit or None


def resolve_mxc_executor(*, install_root: str | None = None) -> str | None:
    """Resolve the executor path, or ``None`` when it cannot be found.

    Resolution order (shared with FAR-3318):

    1. ``FARNA_CONTROL_MXC_EXECUTOR`` — an explicit path (wins outright).
    2. ``<install_root>/mxc/<platform binary>`` — the packaged install layout.
    3. ``PATH`` — a system-installed executor.
    """
    explicit = (os.environ.get(MXC_EXECUTOR_ENV) or "").strip()
    if explicit:
        return explicit

    binary = platform_executor_name()
    if binary is None:
        return None
    root = install_root or _default_install_root()
    if root:
        candidate = Path(root) / "mxc" / binary
        if candidate.exists():
            return str(candidate)
    return shutil.which(binary)


def _executor_resolution_trail(*, install_root: str | None = None) -> str:
    binary = platform_executor_name() or "<unsupported platform>"
    root = install_root or _default_install_root()
    steps = [f"set {MXC_EXECUTOR_ENV} to the executor path"]
    if root:
        steps.append(f"place the executor at {Path(root) / 'mxc' / binary}")
    else:
        steps.append(f"place the executor at <install_root>/mxc/{binary} (or set {MXC_INSTALL_ROOT_ENV})")
    steps.append(f"put {binary} on PATH")
    return f"No OS-sandbox executor found on this host (looked for {binary}). Tried: " + "; ".join(steps) + ". Install the MXC executor (packaged with the native install) or bind a Docker or E2B runner profile."


async def _run_probe(executor: str) -> dict[str, Any]:
    """Run ``<executor> --probe`` and return the parsed JSON (raises on failure).

    The executor process receives ONLY :func:`_executor_environment` (the same
    scrubbed launcher environment used for execution), never the backend's
    ``FERNET_KEY`` / ``DATABASE_URL``.
    """
    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": _executor_environment(),
    }
    if sys.platform != "win32":
        spawn_kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_exec(executor, "--probe", **spawn_kwargs)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{executor}' could not be started ({exc}). It is missing, not executable, or blocked by the OS. Reinstall the MXC executor or correct {MXC_EXECUTOR_ENV}.", reason="unusable") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        await _terminate_process_tree(proc)
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{executor}' did not answer '--probe' within {_PROBE_TIMEOUT_SECONDS}s. The executor is unusable on this host.", reason="unusable") from exc
    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", errors="replace").strip()[:300]
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor '{executor} --probe' exited {proc.returncode}" + (f": {detail}" if detail else "") + ". The executor is unusable on this host; the OS sandbox controls cannot be confirmed.", reason="unusable")
    try:
        parsed: Any = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor '{executor} --probe' did not emit valid JSON; the host cannot be inspected: {exc}", reason="unusable") from exc
    if not isinstance(parsed, dict):
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor '{executor} --probe' emitted an unexpected probe shape (not a JSON object).", reason="unusable")
    return parsed


@dataclass(frozen=True)
class _DiscoveryCacheEntry:
    """One cached successful ``--probe`` result and when it was stored."""

    info: SandboxExecutorInfo
    stored_at: float


# Process-wide discovery cache keyed by (resolved path, mtime, size).
_DISCOVERY_CACHE: dict[tuple[str, float, int], _DiscoveryCacheEntry] = {}


def _cache_key_for(executor: str) -> tuple[tuple[str, float, int], str]:
    """Return ``((resolved path, mtime, size), resolved path)`` for *executor*."""
    resolved_path, mtime, size = _stat_executor(executor)
    return (resolved_path, mtime, size), resolved_path


async def discover_executor(
    *,
    install_root: str | None = None,
    use_cache: bool = True,
) -> SandboxExecutorInfo:
    """Resolve and probe the executor, returning its host/backend capabilities.

    Raises :class:`SandboxExecutorUnavailableError` when the executor is
    missing or unusable, so callers fail closed. A ``--probe`` run is the
    documented, sandbox-free way to learn what a host can enforce.

    Caching is keyed by the executor's **resolved path, mtime and size** (so a
    replaced binary is never served a stale capability record) and entries
    expire after :data:`_DISCOVERY_CACHE_TTL_SECONDS`. Only a successful probe
    is cached.
    """
    executor = resolve_mxc_executor(install_root=install_root)
    if not executor:
        raise SandboxExecutorUnavailableError(_executor_resolution_trail(install_root=install_root), reason="missing")
    if use_cache:
        # peek_discovery_cache keys by the CURRENT executor's resolved path +
        # mtime + size and enforces the TTL; only a fresh successful probe is
        # returned, so a replaced/expired executor is re-probed here.
        cached = peek_discovery_cache(executor)
        if cached is not None:
            return cached
    cache_key, resolved_path = await asyncio.to_thread(_cache_key_for, executor)

    try:
        probe = await _run_probe(executor)
    except SandboxExecutorUnavailableError:
        _DISCOVERY_CACHE.pop(cache_key, None)
        raise
    tier = probe.get("tier")
    warnings = probe.get("warnings") or []
    info = SandboxExecutorInfo(
        path=resolved_path,
        tier=str(tier) if tier is not None else None,
        needs_dacl_augmentation=bool(probe.get("needsDaclAugmentation", False)),
        warnings=tuple(str(w) for w in warnings),
        probes=dict(probe.get("probes") or {}),
    )
    if use_cache:
        _DISCOVERY_CACHE[cache_key] = _DiscoveryCacheEntry(info=info, stored_at=time.monotonic())
    return info


def peek_discovery_cache(executor: str | None = None, *, install_root: str | None = None) -> SandboxExecutorInfo | None:
    """Return the fresh cached probe result for the CURRENTLY resolved executor.

    Never probes. Looks up the cache entry keyed by the current executor's
    resolved path + mtime + size and returns it only when fresh (within the
    TTL). A cached result for a DIFFERENT or replaced executor, or an expired
    entry, yields ``None`` — so a status surface can never report "proven" from
    another executor's or an expired probe.
    """
    target = executor if executor is not None else resolve_mxc_executor(install_root=install_root)
    if not target:
        return None
    try:
        cache_key, _ = _cache_key_for(target)
    except SandboxExecutorUnavailableError:
        return None
    entry = _DISCOVERY_CACHE.get(cache_key)
    if entry is None:
        return None
    if time.monotonic() - entry.stored_at > _DISCOVERY_CACHE_TTL_SECONDS:
        _DISCOVERY_CACHE.pop(cache_key, None)
        return None
    return entry.info


@dataclass(frozen=True)
class LocalRunnerStatus:
    """The OS-sandboxed local runner's availability, for doctor / Runners status.

    ONE shared vocabulary used by both surfaces:

    - ``"available"`` — an executor resolved and its probe succeeded for the
      current executor within the cache TTL (the ONLY state that means
      available/proven);
    - ``"executor_missing"`` — no executor resolves on this host;
    - ``"executor_unusable"`` — an executor resolved but could not start or
      its probe failed.
    """

    state: str  # "available" | "executor_missing" | "executor_unusable"
    detail: str
    executor: str | None = None
    tier: str | None = None


async def local_runner_status(*, use_cache: bool = True) -> LocalRunnerStatus:
    """Resolve and classify the local runner (never raises).

    The ONE shared status function for doctor and the Runners route. Doctor
    calls it with ``use_cache=False`` (always a live probe); the route calls it
    with the default TTL cache, which probes when no fresh result exists for
    THIS executor. "available" is only ever returned after a successful probe
    of the current executor's resolved path + mtime + size; no other process's
    cache is visible here (the cache is process-local).
    """
    try:
        info = await discover_executor(use_cache=use_cache)
    except SandboxExecutorUnavailableError as exc:
        state = "executor_missing" if exc.reason == "missing" else "executor_unusable"
        return LocalRunnerStatus(state=state, detail=str(exc))
    return LocalRunnerStatus(
        state="available",
        detail=info.summary(),
        executor=info.path,
        tier=info.tier,
    )


def _stat_executor(executor: str) -> tuple[str, float, int]:
    """Return ``(resolved path, mtime, size)`` for the executor (sync; run off-loop).

    Raises :class:`SandboxExecutorUnavailableError` when the executor is absent
    or cannot be stat'd, so the async caller never blocks the event loop on a
    filesystem stat.
    """
    exec_path = Path(executor)
    if not exec_path.exists():
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor named by {MXC_EXECUTOR_ENV} does not exist at '{executor}'. Correct the path or reinstall the MXC executor.", reason="missing")
    try:
        stat = exec_path.stat()
    except OSError as exc:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{executor}' cannot be stat'd ({exc}); it is unusable on this host.", reason="unusable") from exc
    return str(exec_path.resolve()), stat.st_mtime, int(stat.st_size)


# ---------------------------------------------------------------------------
# Environment + request construction
# ---------------------------------------------------------------------------


def _build_environment(policy: SandboxPolicy) -> list[str]:
    """Build the child ``process.env`` as ``KEY=VALUE`` strings (the scrub allowlist).

    Only names in :data:`_CHILD_ENV_ALLOWLIST` (present in this process) plus
    the policy's explicit ``extra_env`` are included. On Windows the
    process-container backend requires ``SYSTEMROOT`` and ``LOCALAPPDATA``
    present — they are added (presence-only) when the host omits them.
    """
    env: dict[str, str] = {}
    for name in _CHILD_ENV_ALLOWLIST:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    if sys.platform == "win32":
        # Presence-only requirement: any value satisfies the OS launch check.
        env.setdefault("SYSTEMROOT", os.environ.get("SYSTEMROOT") or "C:\\Windows")
        env.setdefault("LOCALAPPDATA", os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    env.update(dict(policy.extra_env))
    return [f"{key}={value}" for key, value in env.items()]


def _executor_environment() -> dict[str, str]:
    """The minimal environment for the executor process itself (not the child)."""
    return {name: os.environ[name] for name in _EXECUTOR_ENV_ALLOWLIST if name in os.environ}


def _quote_windows_arg(token: str) -> str:
    """Quote one token per ``CommandLineToArgvW`` (Windows CreateProcess) rules.

    Backslashes are doubled only before an embedded quote and at the end of a
    quoted token; an embedded quote is escaped with ``\\"``. Mirrors the MXC
    SDK's own ``WindowsCreateProcess`` serializer.
    """
    needs_quoting = not token or any(ch in token for ch in ' \t\n\x0b"')
    if not needs_quoting:
        return token
    parts: list[str] = ['"']
    backslashes = 0
    for ch in token:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            parts.append("\\" * (backslashes * 2 + 1) + '"')
            backslashes = 0
        else:
            parts.append("\\" * backslashes + ch)
            backslashes = 0
    parts.append("\\" * (backslashes * 2) + '"')
    return "".join(parts)


#: Characters safe unquoted in a POSIX shell word (same set the MXC SDK's
#: ``PosixShell`` serializer treats as safe).
_POSIX_SAFE_WORD_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")


def _quote_posix_arg(token: str) -> str:
    """Quote one token for ``/bin/sh -c``: safe word verbatim, else single-quoted."""
    if token and _POSIX_SAFE_WORD_RE.fullmatch(token):
        return token
    return "'" + token.replace("'", "'\\''") + "'"


def _join_command_windows(command: list[str]) -> str:
    """Join an argv list for the Windows ProcessContainer backend (CreateProcess)."""
    return " ".join(_quote_windows_arg(token) for token in command)


def _join_command_posix(command: list[str]) -> str:
    """Join an argv list for the POSIX shell-backed backends (``/bin/sh -c``)."""
    return " ".join(_quote_posix_arg(token) for token in command)


def _join_command(command: list[str], *, platform: str | None = None) -> str:
    """Join an argv list into a single ``process.commandLine`` for this platform.

    The MXC request schema accepts only a command-line string; the correct
    quoting depends on the process-creation context the backend feeds it into
    (Windows CreateProcess vs POSIX ``/bin/sh -c``). Delegates to the two
    platform serializers above so every token survives spaces, quotes, trailing
    backslashes and shell metacharacters.
    """
    target = sys.platform if platform is None else platform
    if target == "win32":
        return _join_command_windows(command)
    return _join_command_posix(command)


def build_sandbox_request(policy: SandboxPolicy, command: list[str], *, container_id: str) -> dict[str, Any]:
    """Build the MXC ``1.0.0`` request JSON for one command (pure, testable).

    Network is **denied by default** via an empty capability set. ``allow_network``
    adds the ``internetClient`` capability — the only enforceable egress control
    on the AppContainer fallback (schema 0.8 explicit rules need PSEC/25H2+).
    """
    if not command:
        raise ValueError("build_sandbox_request requires a non-empty command")
    containment = _platform_containment()
    timeout_ms = max(0, int(policy.command_timeout_seconds * 1000))
    workspace_abs = str(Path(policy.workspace_dir).resolve())
    readwrite = [workspace_abs]
    temp_dir = policy.temp_dir or policy.workspace_dir
    abs_temp = str(Path(temp_dir).resolve())
    if abs_temp not in readwrite:
        readwrite.append(abs_temp)
    readonly = [str(Path(p).resolve()) for p in policy.readonly_paths]

    request: dict[str, Any] = {
        "version": MXC_SCHEMA_VERSION,
        "containerId": container_id,
        "containment": containment,
        "process": {
            "commandLine": _join_command(command),
            "cwd": workspace_abs,
            "timeout": timeout_ms,
            "env": _build_environment(policy),
            # Explicit allowlist only: never layer the backend's default env.
            "inheritDefaultEnv": False,
        },
        "filesystem": {
            "readwritePaths": readwrite,
            "readonlyPaths": readonly,
        },
        "fallback": {"allowDaclMutation": True},
    }
    if containment == "processcontainer":
        # Capability-based network control (works on every Windows release).
        request["processContainer"] = {
            "capabilities": ["internetClient"] if policy.allow_network else [],
        }
    else:
        # Linux/macOS: express the same posture directionally. Deny is the
        # default; an explicit opt-in allows egress.
        request["network"] = {
            "egress": {"default": "allow" if policy.allow_network else "deny"},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        }
    return request


async def _spawn_executor(executor_argv: list[str], config_path: str, log_path: str) -> asyncio.subprocess.Process:
    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": _executor_environment(),
    }
    if sys.platform != "win32":
        # New session => its own process group, so a kill can terminate the
        # executor AND every descendant it spawned.
        spawn_kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(
        *executor_argv,
        "--config",
        config_path,
        "--log-file",
        log_path,
        **spawn_kwargs,
    )


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Terminate *proc* AND its descendant process tree, then WAIT for exit.

    POSIX: the executor is started in its own session/process group, so
    ``SIGKILL`` to the group terminates the executor and every child.
    Windows: ``taskkill /PID <pid> /T /F`` targets the exact executor PID and
    its tree (never an image-name kill). Waits for the executor process to be
    reaped; raises :class:`RuntimeProviderError` rather than returning while
    the tree may still be alive.
    """
    pid = proc.pid
    if pid is None:
        return
    if sys.platform == "win32":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(pid),
                "/T",
                "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (FileNotFoundError, OSError) as exc:
            _log.warning("ProcessSandbox taskkill spawn failed for pid %s: %s", pid, exc)
        else:
            try:
                await asyncio.wait_for(asyncio.shield(killer.wait()), timeout=_GRACE_KILL_TIMEOUT)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    killer.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)

    # Wait for the executor itself to exit; if it did not, escalate with a
    # direct kill on the exact PID we spawned and wait again.
    try:
        await asyncio.wait_for(proc.wait(), timeout=_WAIT_FOR_EXIT_SECONDS)
        return
    except TimeoutError:
        pass
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=_GRACE_KILL_TIMEOUT)
    except TimeoutError as exc:
        raise RuntimeProviderError(f"The sandboxed command (executor PID {pid}) did not exit after termination was requested; refusing to report it as torn down.") from exc


class ProcessSandbox:
    """Run commands inside the OS sandbox for a fixed workspace.

    One instance per :class:`LocalRuntimeProvider`; stateless across runs apart
    from the shared discovery cache. Tests may inject a fake ``executor_argv``
    (a contract double) instead of the real binary.
    """

    def __init__(
        self,
        *,
        install_root: str | None = None,
        executor_argv: list[str] | None = None,
    ) -> None:
        self._install_root = install_root
        self._executor_argv_override = executor_argv

    async def discover(self) -> SandboxExecutorInfo:
        """Discover and probe the executor (raises when unavailable)."""
        if self._executor_argv_override is not None:
            return SandboxExecutorInfo(path=self._executor_argv_override[0], tier="fake", needs_dacl_augmentation=False)
        return await discover_executor(install_root=self._install_root)

    def _executor_argv(self, info: SandboxExecutorInfo) -> list[str]:
        if self._executor_argv_override is not None:
            return list(self._executor_argv_override)
        return [info.path]

    #: Advertises that ``run`` accepts the optional ``abort_event`` kwarg.
    supports_abort = True

    async def run(
        self,
        policy: SandboxPolicy,
        command: list[str],
        *,
        container_id: str,
        abort_event: asyncio.Event | None = None,
    ) -> ExecResult:
        """Execute *command* under the OS sandbox and return the captured result.

        A start failure (missing/unusable executor) raises
        :class:`SandboxExecutorUnavailableError` — never a silent empty result.
        A non-zero command exit is returned as an :class:`ExecResult` (the
        command failed; that is not an adapter failure).

        On timeout OR when ``abort_event`` is set, the ENTIRE process tree is
        terminated and waited for before returning (no "torn down" claim while
        a child may still run). If the tree cannot be confirmed dead, a typed
        :class:`RuntimeProviderError` is raised instead.
        """
        if abort_event is not None and abort_event.is_set():
            return ExecResult(exit_code=-1, stdout="", stderr="Command cancelled before start (sandbox torn down)", duration_ms=0)
        info = await self.discover()
        request = build_sandbox_request(policy, command, container_id=container_id)
        start = time.monotonic()

        fd, config_path = tempfile.mkstemp(prefix="mxc-req-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(request, handle)
            log_path = config_path + ".log"
            try:
                proc = await _spawn_executor(self._executor_argv(info), config_path, log_path)
            except (FileNotFoundError, PermissionError, OSError) as exc:
                raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{info.path}' could not be started ({exc}). It is missing, not executable, or blocked by the OS. Reinstall the MXC executor or correct {MXC_EXECUTOR_ENV}.") from exc

            effective_timeout = max(1.0, float(policy.command_timeout_seconds) + _COMMAND_TIMEOUT_GRACE_SECONDS)
            timed_out = False
            aborted = False
            stdout_b = b""
            stderr_b = b""
            comm_task: asyncio.Task[tuple[bytes, bytes]] | None = None
            abort_task: asyncio.Task[object] | None = None
            try:
                comm_task = asyncio.ensure_future(proc.communicate())
                wait_set: set[asyncio.Task[Any]] = {comm_task}
                if abort_event is not None:
                    abort_task = asyncio.ensure_future(abort_event.wait())
                    wait_set.add(abort_task)
                done, _pending = await asyncio.wait(wait_set, timeout=effective_timeout, return_when=asyncio.FIRST_COMPLETED)
                if comm_task in done:
                    stdout_b, stderr_b = comm_task.result()
                else:
                    if abort_event is not None and (abort_task is not None and abort_task in done) and abort_event.is_set():
                        aborted = True
                    else:
                        timed_out = True
                    await _terminate_process_tree(proc)
                    if comm_task.done():
                        stdout_b, stderr_b = comm_task.result()
                    else:
                        try:
                            stdout_b, stderr_b = await asyncio.wait_for(asyncio.shield(comm_task), timeout=2.0)
                        except (TimeoutError, asyncio.CancelledError):
                            comm_task.cancel()
                            await asyncio.gather(comm_task, return_exceptions=True)
                            stdout_b, stderr_b = b"", b""
            finally:
                if abort_task is not None and not abort_task.done():
                    abort_task.cancel()
                    await asyncio.gather(abort_task, return_exceptions=True)
                if comm_task is not None and not comm_task.done():
                    comm_task.cancel()
                    await asyncio.gather(comm_task, return_exceptions=True)

            duration_ms = int((time.monotonic() - start) * 1000)
            stdout = stdout_b.decode("utf-8", errors="replace") if stdout_b else ""
            stderr = stderr_b.decode("utf-8", errors="replace") if stderr_b else ""
            if timed_out:
                return ExecResult(
                    exit_code=-1,
                    stdout=stdout,
                    stderr=(stderr + "\n" if stderr else "") + f"Command timed out after {policy.command_timeout_seconds:.0f}s (sandbox torn down)",
                    duration_ms=duration_ms,
                )
            if aborted:
                return ExecResult(
                    exit_code=-1,
                    stdout=stdout,
                    stderr=(stderr + "\n" if stderr else "") + "Command cancelled (sandbox torn down)",
                    duration_ms=duration_ms,
                )
            exit_code = proc.returncode if proc.returncode is not None else -1
            return ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr, duration_ms=duration_ms)
        finally:
            _cleanup_temp(config_path)
            _cleanup_temp(config_path + ".log")


def _cleanup_temp(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        return
