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
- **Host/backend discovery** — the real discovery surface each platform
  executor implements (Windows ``--probe``, Linux ``--available-backends`` plus
  a trivial sandboxed execution probe, macOS a trivial sandboxed execution
  probe), so a dispatch can discover support *before* the first run and fail
  closed with a typed error instead of silently dropping a control the host
  cannot enforce.
- **Request construction** — workspace read-write, an optional private
  per-run control directory read-write (host-backed runs), an explicit temp
  read-write, explicit read-only tool paths, and **capability-based network
  deny by default** (empty ``processContainer.capabilities``; no
  ``internetClient``).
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
import shutil
import signal
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from farna.core.runtime_provider import ExecResult, RuntimeProviderError
from farna.core.runtime_provider import mxc_request as _mxc_contract
from farna.launcher.env_contract import INSTALL_ROOT_ENV, default_install_root

_log = logging.getLogger(__name__)

#: Env var naming an explicit executor path (highest-priority resolution step).
MXC_EXECUTOR_ENV = "FARNA_CONTROL_MXC_EXECUTOR"

#: Prefix of the temp dir and container id the executor discovery probe uses.
#: The native matrix excludes this prefix from its execution evidence: probes
#: are not node executions.
MXC_PROBE_CONTAINER_PREFIX = "farna-control-mxc-probe-"

#: The ONE shared stdlib-only contract module: the pure
#: request builder, per-platform quoting, environment allowlists and probe
#: argv/parse helpers live there and are re-exported here under the adapter's
#: existing names, so the product adapter and the CI smoke cannot drift.
MXC_SCHEMA_VERSION = _mxc_contract.MXC_SCHEMA_VERSION
_MXC_PROBE_MARKER = _mxc_contract.EXECUTION_PROBE_MARKER
_CHILD_ENV_ALLOWLIST = _mxc_contract.CHILD_ENV_ALLOWLIST
_EXECUTOR_ENV_ALLOWLIST = _mxc_contract.EXECUTOR_ENV_ALLOWLIST
_CONTAINMENT_BY_PLATFORM = _mxc_contract.CONTAINMENT_BY_PLATFORM
_EXECUTOR_NAME_BY_PLATFORM = _mxc_contract.EXECUTOR_NAME_BY_PLATFORM
_is_windows_cmd_shell_script = _mxc_contract.is_windows_cmd_shell_script
_join_command_windows = _mxc_contract.join_command_windows
_join_command_posix = _mxc_contract.join_command_posix
_join_command = _mxc_contract.join_command
_quote_windows_arg = _mxc_contract.quote_windows_arg
_quote_posix_arg = _mxc_contract.quote_posix_arg

#: The container-shaped home directory inside a sandbox workspace. Defined once
#: here and imported by the local runtime provider (logical -> host path
#: mapping) and the sandbox-mode validator (managed-input destination checks).
SANDBOX_HOME = "/home/user"

_DEFAULT_COMMAND_TIMEOUT_SECONDS = 300
_GRACE_KILL_TIMEOUT = 5
_WAIT_FOR_EXIT_SECONDS = 10.0
#: Bound on draining an executor's already-terminated communicate() task before
#: the run gives up on its stdio and returns empty buffers.
_COMMUNICATE_DRAIN_TIMEOUT = 2.0
_PROBE_TIMEOUT_SECONDS = 60
_DISCOVERY_CACHE_TTL_SECONDS = 30.0
#: Extra wall-clock headroom over ``policy.command_timeout_seconds`` so the
#: executor's own timeout can fire first, with a hard outer kill as the bound.
_COMMAND_TIMEOUT_GRACE_SECONDS = 15.0
#: Prefix of the stderr line ProcessSandbox appends when its own timeout fires.
COMMAND_TIMEOUT_STDERR_PREFIX = "Command timed out after "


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

    - ``workspace_dir``: the code workspace directory granted read-write (the
      command cwd).
    - ``control_dir``: an optional per-run private control directory granted
      read-write (host-backed runs separate control artefacts from the
      selected host workspace).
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
    control_dir: str | None = None
    temp_dir: str | None = None
    readonly_paths: tuple[str, ...] = ()
    allow_network: bool = False
    command_timeout_seconds: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS
    extra_env: tuple[tuple[str, str], ...] = ()


def platform_executor_name(platform: str | None = None) -> str | None:
    """Return the platform executor binary name, or ``None`` if unsupported."""
    return _EXECUTOR_NAME_BY_PLATFORM.get(sys.platform if platform is None else platform)


def _platform_containment(platform: str | None = None) -> str:
    """Return the concrete ``containment`` backend for this platform."""
    target = sys.platform if platform is None else platform
    containment = _CONTAINMENT_BY_PLATFORM.get(target)
    if containment is None:
        raise SandboxExecutorUnavailableError(f"The OS sandbox is not supported on platform '{target}'. Supported platforms are Windows (wxc-exec.exe), Linux (lxc-exec) and macOS (mxc-exec-mac). Use the Docker or E2B runner tier instead.", reason="unusable")
    return containment


def _default_install_root() -> str:
    """Return the launcher's install root (the single install-root contract)."""
    return str(default_install_root())


def _validate_executor_path(candidate: str, *, source: str) -> str:
    """Validate an executor candidate exists and is executable, or raise typed."""
    path = Path(candidate)
    if not path.exists():
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor named by {source} does not exist at '{candidate}'. Correct the path or reinstall the MXC executor.", reason="missing")
    try:
        is_file = path.is_file()
    except OSError as exc:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor named by {source} at '{candidate}' cannot be inspected ({exc}); it is unusable on this host.", reason="unusable") from exc
    if not is_file:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor named by {source} at '{candidate}' is not a regular file; it is unusable on this host.", reason="unusable")
    if not os.access(path, os.X_OK):
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor named by {source} at '{candidate}' is not executable; it is unusable on this host.", reason="unusable")
    return str(path)


def resolve_mxc_executor(*, install_root: str | None = None, platform: str | None = None) -> str | None:
    """Resolve and validate the executor path, or ``None`` when none is present.

    Resolution order (shared with FAR-3318):

    1. ``FARNA_CONTROL_MXC_EXECUTOR`` — an explicit path (wins outright; must
       exist and be executable or resolution fails typed rather than silently
       falling through to a different binary).
    2. ``<install_root>/mxc/<platform binary>`` — the packaged install layout,
       where ``install_root`` comes from the launcher contract
       (:func:`farna.launcher.upgrade.default_install_root`, i.e.
       ``FARNA_CONTROL_INSTALL_ROOT`` or the launcher default).
    3. ``PATH`` — a system-installed executor.

    ``platform`` (an OS name, default ``sys.platform``) is the injectable seam.
    """
    explicit = (os.environ.get(MXC_EXECUTOR_ENV) or "").strip()
    if explicit:
        return _validate_executor_path(explicit, source=MXC_EXECUTOR_ENV)

    binary = platform_executor_name(platform)
    if binary is None:
        return None
    root = install_root if install_root is not None else _default_install_root()
    candidate = Path(root) / "mxc" / binary
    if candidate.exists():
        return _validate_executor_path(str(candidate), source=f"{INSTALL_ROOT_ENV} install layout")
    found = shutil.which(binary)
    if found is not None:
        return _validate_executor_path(found, source="PATH")
    return None


def _executor_resolution_trail(*, install_root: str | None = None, platform: str | None = None) -> str:
    binary = platform_executor_name(platform) or "<unsupported platform>"
    root = install_root if install_root is not None else _default_install_root()
    steps = [
        f"set {MXC_EXECUTOR_ENV} to the executor path",
        f"place the executor at {Path(root) / 'mxc' / binary} (install root from {INSTALL_ROOT_ENV} or the launcher default)",
        f"put {binary} on PATH",
    ]
    return f"No OS-sandbox executor found on this host (looked for {binary}). Tried: " + "; ".join(steps) + ". Install the MXC executor (packaged with the native install) or bind a Docker or E2B runner profile."


async def _capture_executor_command(executor: str, args: list[str], *, context: str, platform: str | None = None) -> tuple[int, bytes, bytes]:
    """Run the executor with *args* under the scrubbed launcher environment.

    The executor process receives ONLY :func:`_executor_environment` (the same
    scrubbed launcher environment used for execution), never the backend's
    ``FERNET_KEY`` / ``DATABASE_URL``. A start failure or timeout is a typed
    :class:`SandboxExecutorUnavailableError`; a non-zero exit is returned to the
    caller so it can surface the executor's own stderr.

    ``platform`` (an OS name, default ``sys.platform``) is the injectable seam
    tests use to exercise the Windows and POSIX branch families on any host.
    """
    target = sys.platform if platform is None else platform
    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": _executor_environment(),
    }
    if target != "win32":
        spawn_kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_exec(executor, *args, **spawn_kwargs)
    except OSError as exc:
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{executor}' could not be started ({exc}). It is missing, not executable, or blocked by the OS. Reinstall the MXC executor or correct {MXC_EXECUTOR_ENV}.", reason="unusable") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        await _terminate_process_tree(proc)
        raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{executor}' did not answer {context} within {_PROBE_TIMEOUT_SECONDS}s. The executor is unusable on this host.", reason="unusable") from exc
    return (proc.returncode if proc.returncode is not None else -1), stdout, stderr


async def _probe_trivial_execution(executor: str, *, platform_label: str, platform: str | None = None) -> None:
    """Prove the executor can actually run a trivial sandboxed command.

    Used on platforms whose executor has no standalone capability flag (macOS,
    and Linux after ``--available-backends``): a request document is written to
    a temporary workspace and executed through ``--config``. A non-zero exit or
    missing marker is a typed failure - support is never claimed from a flag the
    binary rejects or from a config it cannot run. The command and parse rule
    come from the shared stdlib-only MXC contract module.
    """
    with tempfile.TemporaryDirectory(prefix=MXC_PROBE_CONTAINER_PREFIX) as probe_dir:
        request = build_sandbox_request(
            SandboxPolicy(workspace_dir=probe_dir, command_timeout_seconds=_PROBE_TIMEOUT_SECONDS),
            _mxc_contract.execution_probe_command(),
            container_id=f"{MXC_PROBE_CONTAINER_PREFIX}{uuid.uuid4().hex[:8]}",
            platform=platform,
        )
        config_path = str(Path(probe_dir) / "probe-request.json")
        await asyncio.to_thread(Path(config_path).write_text, json.dumps(request), encoding="utf-8")
        returncode, stdout, stderr = await _capture_executor_command(executor, ["--config", config_path], context=f"'{platform_label}' execution probe", platform=platform)
        try:
            _mxc_contract.validate_execution_probe(executor, platform_label, returncode, stdout, stderr)
        except _mxc_contract.ProbeError as exc:
            raise SandboxExecutorUnavailableError(str(exc), reason="unusable") from exc


async def _probe_windows(executor: str, *, platform: str | None = None) -> dict[str, Any]:
    """Windows ``wxc-exec --probe`` emits the AppContainer capability object."""
    args = _mxc_contract.capability_probe_argv("win32")
    returncode, stdout, stderr = await _capture_executor_command(executor, args, context="'--probe'", platform=platform)
    try:
        return _mxc_contract.parse_windows_probe(executor, returncode, stdout, stderr)
    except _mxc_contract.ProbeError as exc:
        raise SandboxExecutorUnavailableError(str(exc), reason="unusable") from exc


async def _probe_linux(executor: str, *, platform: str | None = None) -> dict[str, Any]:
    """Linux ``lxc-exec --available-backends`` plus a trivial execution probe."""
    args = _mxc_contract.capability_probe_argv("linux")
    returncode, stdout, stderr = await _capture_executor_command(executor, args, context="'--available-backends'", platform=platform)
    try:
        parsed, bubblewrap = _mxc_contract.parse_linux_backends(executor, returncode, stdout, stderr)
    except _mxc_contract.ProbeError as exc:
        raise SandboxExecutorUnavailableError(str(exc), reason="unusable") from exc
    await _probe_trivial_execution(executor, platform_label=_mxc_contract.execution_probe_label("linux"), platform=platform)
    warnings = bubblewrap.get("warnings") or []
    tier = bubblewrap.get("tier") or bubblewrap.get("backend") or "bubblewrap"
    return {
        "tier": str(tier),
        "needsDaclAugmentation": False,
        "warnings": [str(warning) for warning in warnings],
        "probes": {"availableBackends": parsed, "executionProbe": "ok"},
    }


async def _probe_macos(executor: str, *, platform: str | None = None) -> dict[str, Any]:
    """macOS ``mxc-exec-mac`` has no probe flag; prove via a trivial execution."""
    await _probe_trivial_execution(executor, platform_label=_mxc_contract.execution_probe_label("darwin"), platform=platform)
    return {
        "tier": "seatbelt",
        "needsDaclAugmentation": False,
        "warnings": [],
        "probes": {"executionProbe": "ok"},
    }


async def _run_probe(executor: str, *, platform: str | None = None) -> dict[str, Any]:
    """Run the platform's real discovery probe and return capability evidence.

    Each platform uses the CLI its pinned executor actually implements:

    - Windows: ``wxc-exec --probe`` emits the AppContainer capability JSON;
    - Linux: ``lxc-exec --available-backends`` (JSON array) plus a trivial
      sandboxed execution probe through ``--config``;
    - macOS: no probe flag exists on ``mxc-exec-mac``, so a trivial sandboxed
      execution probe through ``--config`` is the evidence.

    ``platform`` (an OS name, default ``sys.platform``) is the injectable seam
    so a test on any host exercises every platform's probe path.
    """
    target = sys.platform if platform is None else platform
    if target == "win32":
        return await _probe_windows(executor, platform=target)
    if target == "linux":
        return await _probe_linux(executor, platform=target)
    if target == "darwin":
        return await _probe_macos(executor, platform=target)
    raise SandboxExecutorUnavailableError(f"The OS sandbox is not supported on platform '{target}'. Supported platforms are Windows (wxc-exec.exe), Linux (lxc-exec) and macOS (mxc-exec-mac). Use the Docker or E2B runner tier instead.", reason="unusable")


@dataclass(frozen=True)
class _DiscoveryCacheEntry:
    """One cached successful platform-probe result and when it was stored."""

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
    platform: str | None = None,
) -> SandboxExecutorInfo:
    """Resolve and probe the executor, returning its host/backend capabilities.

    Raises :class:`SandboxExecutorUnavailableError` when the executor is
    missing or unusable, so callers fail closed. The platform's real discovery
    probe establishes what the host can enforce (see :func:`_run_probe`).

    Caching is keyed by the executor's **resolved path, mtime and size** (so a
    replaced binary is never served a stale capability record) and entries
    expire after :data:`_DISCOVERY_CACHE_TTL_SECONDS`. Only a successful probe
    is cached.
    """
    executor = resolve_mxc_executor(install_root=install_root, platform=platform)
    if not executor:
        raise SandboxExecutorUnavailableError(_executor_resolution_trail(install_root=install_root, platform=platform), reason="missing")
    if use_cache:
        # peek_discovery_cache keys by the CURRENT executor's resolved path +
        # mtime + size and enforces the TTL; only a fresh successful probe is
        # returned, so a replaced/expired executor is re-probed here.
        cached = peek_discovery_cache(executor)
        if cached is not None:
            return cached
    cache_key, resolved_path = await asyncio.to_thread(_cache_key_for, executor)

    try:
        probe = await _run_probe(executor, platform=platform)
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


def peek_discovery_cache(executor: str | None = None, *, install_root: str | None = None, platform: str | None = None) -> SandboxExecutorInfo | None:
    """Return the fresh cached probe result for the CURRENTLY resolved executor.

    Never probes. Looks up the cache entry keyed by the current executor's
    resolved path + mtime + size and returns it only when fresh (within the
    TTL). A cached result for a DIFFERENT or replaced executor, or an expired
    entry, yields ``None`` — so a status surface can never report "proven" from
    another executor's or an expired probe.
    """
    try:
        target = executor if executor is not None else resolve_mxc_executor(install_root=install_root, platform=platform)
    except SandboxExecutorUnavailableError:
        return None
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


async def local_runner_status(*, use_cache: bool = True, platform: str | None = None) -> LocalRunnerStatus:
    """Resolve and classify the local runner (never raises).

    The ONE shared status function for doctor and the Runners route. Doctor
    calls it with ``use_cache=False`` (always a live probe); the route calls it
    with the default TTL cache, which probes when no fresh result exists for
    THIS executor. "available" is only ever returned after a successful probe
    of the current executor's resolved path + mtime + size; no other process's
    cache is visible here (the cache is process-local).
    """
    try:
        info = await discover_executor(use_cache=use_cache, platform=platform)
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


def _build_environment(policy: SandboxPolicy, *, platform: str | None = None) -> list[str]:
    """Build the child ``process.env`` as ``KEY=VALUE`` strings (the scrub allowlist).

    Delegates to the ONE shared stdlib-only MXC contract module
    (:mod:`farna.core.runtime_provider.mxc_request`), which the CI build smoke
    also uses. Only names in :data:`_CHILD_ENV_ALLOWLIST` (present in this
    process) plus the policy's explicit ``extra_env`` are included. On Windows
    the process-container backend requires ``SYSTEMROOT`` and ``LOCALAPPDATA``
    present - they are added (presence-only) when the host omits them.

    ``platform`` (an OS name, default ``sys.platform``) is the injectable seam.
    """
    return _mxc_contract.build_environment(policy.extra_env, platform=platform)


def _executor_environment() -> dict[str, str]:
    """The minimal environment for the executor process itself (not the child)."""
    return {name: os.environ[name] for name in _EXECUTOR_ENV_ALLOWLIST if name in os.environ}


def build_sandbox_request(policy: SandboxPolicy, command: list[str], *, container_id: str, platform: str | None = None) -> dict[str, Any]:
    """Build the MXC ``1.0.0`` request JSON for one command (pure, testable).

    The request body is built by the ONE shared stdlib-only MXC contract module
    (:mod:`farna.core.runtime_provider.mxc_request`), which the CI build smoke
    also uses - there is no second implementation of the schema, command
    quoting or environment scrub.

    Network is **denied by default** via an empty capability set.
    ``allow_network`` adds the ``internetClient`` capability - the only
    enforceable egress control on the AppContainer fallback (schema 0.8
    explicit rules need PSEC/25H2+).

    ``platform`` (an OS name, default ``sys.platform``) selects the containment
    backend, command-line serializer and child-environment defaults, so a test
    on any host can exercise both the Windows and the POSIX request shapes.
    """
    if not command:
        raise ValueError("build_sandbox_request requires a non-empty command")
    target = sys.platform if platform is None else platform
    containment = _platform_containment(target)
    return _mxc_contract.build_request(
        containment=containment,
        platform=target,
        workspace_dir=policy.workspace_dir,
        control_dir=policy.control_dir,
        temp_dir=policy.temp_dir,
        command=command,
        container_id=container_id,
        timeout_seconds=policy.command_timeout_seconds,
        allow_network=policy.allow_network,
        readonly_paths=policy.readonly_paths,
        extra_env=policy.extra_env,
        child_env=_build_environment(policy, platform=target),
    )


async def _spawn_executor(executor_argv: list[str], config_path: str, log_path: str, *, platform: str | None = None) -> asyncio.subprocess.Process:
    target = sys.platform if platform is None else platform
    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": _executor_environment(),
    }
    if target != "win32":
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


def _snapshot_process_tree(pid: int) -> list[tuple[int, float]]:
    """Snapshot the executor PID and its recursive descendants (sync).

    Captured BEFORE the kill so confirmation can check the same processes
    afterwards even if the parent exits and its children are reparented. A
    missing process is an empty snapshot; an inspection failure raises typed
    rather than pretending there was nothing to confirm.
    """
    import psutil  # type: ignore[import-untyped]

    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []
    except psutil.Error as exc:
        raise RuntimeProviderError(f"Cannot inspect the process tree for executor PID {pid}: {exc}") from exc
    entries: list[tuple[int, float]] = []
    with contextlib.suppress(psutil.Error):
        entries.append((parent.pid, parent.create_time()))
    try:
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    except psutil.Error as exc:
        raise RuntimeProviderError(f"Cannot enumerate the descendant tree for executor PID {pid}: {exc}") from exc
    for child in children:
        with contextlib.suppress(psutil.Error):
            entries.append((child.pid, child.create_time()))
    return entries


def _alive_tracked_pids(tracked: list[tuple[int, float]]) -> list[int]:
    """Return PIDs from *tracked* that are still alive (create_time-pinned)."""
    import psutil

    alive: list[int] = []
    for pid, create_time in tracked:
        try:
            proc = psutil.Process(pid)
            if abs(proc.create_time() - create_time) > 0.01:
                continue
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
            alive.append(pid)
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            alive.append(pid)
    return alive


def _probe_posix_group_alive(pgid: int, *, platform: str | None = None) -> bool:
    """Return True while any process in *pgid* exists (POSIX only)."""
    target = sys.platform if platform is None else platform
    if target == "win32":
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


async def _run_taskkill(pid: int) -> str | None:
    """Run ``taskkill /PID <pid> /T /F`` and return an issue string or None.

    Captures the exit code AND stderr so a failed tree kill is diagnosed, never
    ignored.
    """
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return f"taskkill could not be started: {exc}"
    try:
        out, err = await asyncio.wait_for(killer.communicate(), timeout=_GRACE_KILL_TIMEOUT)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            killer.kill()
        with contextlib.suppress(Exception):
            await killer.wait()
        return f"taskkill timed out after {_GRACE_KILL_TIMEOUT}s"
    if killer.returncode != 0:
        detail = (err or out or b"").decode("utf-8", errors="replace").strip()[:300]
        return f"taskkill exited {killer.returncode}" + (f": {detail}" if detail else "")
    return None


def _kill_posix_group(pid: int) -> int | None:
    """SIGKILL *pid*'s process group and return its pgid, or None when gone."""
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return None
    except OSError as exc:
        raise RuntimeProviderError(f"Cannot determine the process group for executor PID {pid}: {exc}") from exc
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return pgid
    except OSError as exc:
        raise RuntimeProviderError(f"Failed to kill the process group {pgid} for executor PID {pid}: {exc}") from exc
    return pgid


async def _reap_executor(proc: asyncio.subprocess.Process, pid: int, taskkill_issue: str | None) -> None:
    """Reap the executor process, escalating with a direct kill on timeout."""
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
        detail = f" ({taskkill_issue})" if taskkill_issue else ""
        raise RuntimeProviderError(f"The sandboxed command (executor PID {pid}) did not exit after termination was requested{detail}; refusing to report it as torn down.") from exc


async def _wait_for_tracked_descendants_dead(tracked: list[tuple[int, float]], pid: int, taskkill_issue: str | None) -> None:
    """Confirm every tracked descendant PID is gone, or raise typed."""
    deadline = time.monotonic() + _GRACE_KILL_TIMEOUT
    alive = await asyncio.to_thread(_alive_tracked_pids, tracked)
    while alive and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        alive = await asyncio.to_thread(_alive_tracked_pids, tracked)
    if alive:
        detail = f" (taskkill: {taskkill_issue})" if taskkill_issue else ""
        raise RuntimeProviderError(f"The sandboxed command tree for executor PID {pid} is still alive after termination (PIDs {alive}){detail}; refusing to report it as torn down.")


async def _wait_for_posix_group_dead(pgid: int, pid: int, target: str) -> None:
    """Confirm the POSIX process group is empty, or raise typed."""
    group_deadline = time.monotonic() + _GRACE_KILL_TIMEOUT
    while _probe_posix_group_alive(pgid, platform=target) and time.monotonic() < group_deadline:  # noqa: ASYNC110 - bounded poll of a process-group existence probe
        await asyncio.sleep(0.05)
    if _probe_posix_group_alive(pgid, platform=target):
        raise RuntimeProviderError(f"The sandboxed command process group {pgid} (executor PID {pid}) is still alive after termination; refusing to report it as torn down.")


async def _terminate_process_tree(proc: asyncio.subprocess.Process, *, platform: str | None = None) -> None:
    """Terminate *proc* AND its descendant process tree, then CONFIRM it is gone.

    POSIX: the executor is started in its own session/process group, so
    ``SIGKILL`` to the group terminates the executor and every child; the group
    is probed with ``killpg(pgid, 0)`` until it is empty. A ``killpg`` error
    other than "group already gone" raises typed.

    Windows: ``taskkill /PID <pid> /T /F`` targets the exact executor PID and
    its tree (never an image-name kill); its return code and stderr are read.

    On both platforms the executor is reaped and the tracked descendants are
    verified dead (psutil, pinned by create_time). If the tree cannot be
    confirmed gone a typed :class:`RuntimeProviderError` is raised — never a
    "torn down" claim while a child may still run.

    ``platform`` (an OS name, default ``sys.platform``) is the injectable seam.
    """
    target = sys.platform if platform is None else platform
    pid = proc.pid
    if pid is None:
        return
    tracked = await asyncio.to_thread(_snapshot_process_tree, pid)
    taskkill_issue: str | None = None
    pgid: int | None = None
    if target == "win32":
        taskkill_issue = await _run_taskkill(pid)
        if taskkill_issue is not None:
            _log.warning("ProcessSandbox taskkill issue for pid %s: %s", pid, taskkill_issue)
    else:
        pgid = _kill_posix_group(pid)

    await _reap_executor(proc, pid, taskkill_issue)
    await _wait_for_tracked_descendants_dead(tracked, pid, taskkill_issue)
    if pgid is not None:
        await _wait_for_posix_group_dead(pgid, pid, target)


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
        platform: str | None = None,
    ) -> None:
        self._install_root = install_root
        self._executor_argv_override = executor_argv
        #: Injectable OS-name seam (default ``sys.platform``). Production never
        #: sets it; tests inject ``win32``/``linux``/``darwin`` so both branch
        #: families run on either host.
        self._platform = platform

    async def discover(self) -> SandboxExecutorInfo:
        """Discover and probe the executor (raises when unavailable)."""
        if self._executor_argv_override is not None:
            return SandboxExecutorInfo(path=self._executor_argv_override[0], tier="fake", needs_dacl_augmentation=False)
        return await discover_executor(install_root=self._install_root, platform=self._platform)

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
        request = build_sandbox_request(policy, command, container_id=container_id, platform=self._platform)
        start = time.monotonic()

        fd, config_path = tempfile.mkstemp(prefix="mxc-req-", suffix=".json")
        try:
            await asyncio.to_thread(_write_request_file, fd, request)
            log_path = config_path + ".log"
            try:
                proc = await _spawn_executor(self._executor_argv(info), config_path, log_path, platform=self._platform)
            except OSError as exc:
                raise SandboxExecutorUnavailableError(f"The OS-sandbox executor at '{info.path}' could not be started ({exc}). It is missing, not executable, or blocked by the OS. Reinstall the MXC executor or correct {MXC_EXECUTOR_ENV}.") from exc

            effective_timeout = max(1.0, float(policy.command_timeout_seconds) + _COMMAND_TIMEOUT_GRACE_SECONDS)
            stdout_b, stderr_b, timed_out, aborted = await _await_execution(
                proc,
                abort_event,
                effective_timeout,
                self._platform,
            )
            duration_ms = int((time.monotonic() - start) * 1000)
            stdout = stdout_b.decode("utf-8", errors="replace") if stdout_b else ""
            stderr = stderr_b.decode("utf-8", errors="replace") if stderr_b else ""
            if timed_out:
                return ExecResult(
                    exit_code=-1,
                    stdout=stdout,
                    stderr=(stderr + "\n" if stderr else "") + f"{COMMAND_TIMEOUT_STDERR_PREFIX}{policy.command_timeout_seconds:.0f}s (sandbox torn down)",
                    duration_ms=duration_ms,
                    timed_out=True,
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


def _write_request_file(fd: int, request: dict[str, Any]) -> None:
    """Write *request* JSON to the mkstemp *fd* in a worker thread."""
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(request, handle)


async def _cancel_pending_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel *task* when still running and await its settlement."""
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _drain_communicate(comm_task: asyncio.Task[tuple[bytes, bytes]]) -> tuple[bytes, bytes]:
    """Drain an executor's communicate task after its tree was terminated."""
    if comm_task.done():
        return comm_task.result()
    try:
        return await asyncio.wait_for(asyncio.shield(comm_task), timeout=_COMMUNICATE_DRAIN_TIMEOUT)
    except (TimeoutError, asyncio.CancelledError):
        comm_task.cancel()
        await asyncio.gather(comm_task, return_exceptions=True)
        return b"", b""


async def _cleanup_after_cancel(
    proc: asyncio.subprocess.Process,
    abort_task: asyncio.Task[Any] | None,
    comm_task: asyncio.Task[tuple[bytes, bytes]] | None,
    platform: str | None,
) -> None:
    """Tear down the executor tree when the awaiting task is cancelled."""
    await _cancel_pending_task(abort_task)
    await _cancel_pending_task(comm_task)
    try:
        await _terminate_process_tree(proc, platform=platform)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("ProcessSandbox failed to terminate the executor tree after cancellation for PID %s", proc.pid)


async def _await_execution(
    proc: asyncio.subprocess.Process,
    abort_event: asyncio.Event | None,
    effective_timeout: float,
    platform: str | None,
) -> tuple[bytes, bytes, bool, bool]:
    """Wait for *proc*, returning ``(stdout, stderr, timed_out, aborted)``."""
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
            return stdout_b, stderr_b, False, False
        aborted = False
        if abort_event is not None and abort_task is not None and abort_task in done:
            # An abort event that fired wins over the timeout classification.
            aborted = abort_event.is_set()
        await _terminate_process_tree(proc, platform=platform)
        stdout_b, stderr_b = await _drain_communicate(comm_task)
        return stdout_b, stderr_b, not aborted, aborted
    except asyncio.CancelledError:
        # A cancelled run (e.g. node_runner cancels the dispatch task)
        # must still tear down the executor AND its descendants before
        # the cancellation propagates — otherwise the executor tree
        # leaks as an orphan.
        await _cleanup_after_cancel(proc, abort_task, comm_task, platform)
        raise
    finally:
        await _cancel_pending_task(abort_task)
        await _cancel_pending_task(comm_task)


def _cleanup_temp(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        return
