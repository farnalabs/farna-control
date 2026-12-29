"""LocalRuntimeProvider — OS-sandboxed agent execution on the host, with a concurrency cap.

FAR-3279: this provider now runs every command through an OS sandbox
(:class:`farna.core.runtime_provider.process_sandbox.ProcessSandbox`, i.e.
Microsoft Execution Containers). It is **not** an unsandboxed host-process
runner any more:

- the workspace is the read-write code grant; a host-backed run also grants its
  private per-run control directory (never the selected host folder itself);
  plus explicitly configured read-only tool paths;
- network is **denied by default** via capability-based controls (an explicit
  profile setting may allow it);
- the child receives an **explicit environment allowlist**, so it never inherits
  ``FERNET_KEY``, ``SECRET_KEY``, ``DATABASE_URL`` or connector secrets;
- there is **no unsandboxed fallback** — a missing/unusable executor fails
  closed with a typed error naming the executor and the remediation.

MXC's process backends share the host kernel: this is an OS *process* sandbox,
**not a VM boundary**. Docker and E2B remain the recommended default tiers for
untrusted agent code.

File-I/O primitives operate on the host directories **directly** (the trusted
backend writes the prompt before the grant and reads ``output.json`` after the
run). On an ephemeral workspace the container-shaped ``/home/user/...`` paths
map onto the workspace root. On a host-backed run they follow the
shared workspace/control contract: ``/home/user/...`` maps to the private
per-run control directory (prompt/input/output/log/schema/bridge artefacts,
never repository content) and ``/workspace/...`` plus relative paths map to
the selected host folder (the code workspace). A file created before the
sandbox grant is read inside the sandbox — proven against the real executor
(RISK 1, FAR-3279).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from farna.core.runtime_provider import (
    WORKSPACE_DIR_PREFIX,
    ExecProcess,
    ExecResult,
    ExecStreamChunk,
    IsolationPolicy,
    ProviderCapabilityUnsupportedError,
    RuntimeProvider,
    RuntimeProviderError,
    WorkspaceFileInfo,
    WorkspaceSpec,
)
from farna.core.runtime_provider.process_sandbox import (
    SANDBOX_HOME,
    ProcessSandbox,
    SandboxExecutorUnavailableError,
    SandboxPolicy,
    unsupported_local_control,
)
from farna.core.runtime_provider.workspace_layout import (
    CONTROL_HOME,
    WORKSPACE_DIR_ENV,
    WORKSPACE_MOUNT,
    InvalidManagedInputDestError,
    canonicalise_managed_input_dest,
    is_managed_input_root,
    is_reserved_control_path,
)
from farna.core.runtime_provider.workspace_path_mapping import (
    map_logical_paths_in_plain_text as _map_logical_paths_in_plain_text,
)
from farna.core.runtime_provider.workspace_path_mapping import (
    normalise_logical_path as _normalise_logical_path,
)
from farna.core.runtime_provider.workspace_path_mapping import (
    rewrite_logical_references as _rewrite_logical_references,
)
from farna.core.runtime_provider.workspace_path_mapping import (
    select_logical_root as _select_logical_root,
)
from farna.core.workspace_labels import NODE_ID, RUN_ID
from farna.core.workspace_paths import SelectedWorkspaceFolder, WorkspacePathValidationError, validate_host_workspace_path, validate_path_within_root
from farna.settings import effective_local_concurrency

_log = logging.getLogger(__name__)

_DEFAULT_CMD_TIMEOUT = 300
#: Bound on how long destroy_workspace waits for active commands to stop.
_DESTROY_WAIT_TIMEOUT = 30.0
_CONTROL_DIR_PREFIX = "farna-control-data-"
_SANDBOX_WORKSPACE_LABEL = "sandbox run directory"
_WORKSPACE_OUTPUT_FILENAME = "output.json"

#: Workspace-metadata keys a caller may use to tune the local sandbox.
_METADATA_READONLY_PATHS = "farna.sandbox.readonly_paths"
_METADATA_EXTRA_ENV_PREFIX = "farna.sandbox.env."

_PROCESS_CONCURRENCY_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Semaphore]] = weakref.WeakKeyDictionary()


def _positive_concurrency(source: str, raw: object) -> int | None:
    if raw is None:
        return None
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        value = 0
    if value < 1:
        _log.warning("Invalid FARNA_CONTROL_MAX_LOCAL_CONCURRENCY value %r from %s, ignoring it", raw, source)
        return None
    return value


def resolve_max_local_concurrency() -> int:
    from farna.core.runtime_config.key_bridge import get_override
    from farna.settings import get_settings

    resolved = _positive_concurrency("runtime override", get_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY"))
    if resolved is not None:
        return effective_local_concurrency(resolved)
    resolved = _positive_concurrency("environment", os.environ.get("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY"))
    if resolved is not None:
        return effective_local_concurrency(resolved)
    try:
        settings_value: object = get_settings().max_local_concurrency
    except (RuntimeError, ValueError) as exc:
        _log.warning("Could not read max_local_concurrency from settings (%s); falling back to 2", exc)
        return effective_local_concurrency(2)
    resolved = _positive_concurrency("settings", settings_value)
    return effective_local_concurrency(resolved if resolved is not None else 2)


def _process_concurrency_semaphore(max_concurrency: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    by_limit = _PROCESS_CONCURRENCY_SEMAPHORES.get(loop)
    if by_limit is None:
        by_limit = {}
        _PROCESS_CONCURRENCY_SEMAPHORES[loop] = by_limit
    semaphore = by_limit.get(max_concurrency)
    if semaphore is None:
        semaphore = asyncio.Semaphore(max_concurrency)
        by_limit[max_concurrency] = semaphore
    return semaphore


async def _acquire_semaphore_or_abort(
    semaphore: asyncio.Semaphore,
    abort_event: asyncio.Event | None,
) -> bool:
    if abort_event is None:
        await semaphore.acquire()
        return True
    if abort_event.is_set():
        return False
    held = False
    keep = False
    succeeded = False

    async def _acquire() -> None:
        nonlocal held
        await semaphore.acquire()
        held = True

    acquire_task: asyncio.Task[None] = asyncio.create_task(_acquire())
    abort_task: asyncio.Task[bool] = asyncio.create_task(abort_event.wait())
    try:
        try:
            await asyncio.wait(
                {acquire_task, abort_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            keep = held and not abort_event.is_set()
        finally:
            abort_task.cancel()
            if not acquire_task.done():
                acquire_task.cancel()
        await asyncio.gather(acquire_task, abort_task, return_exceptions=True)
        succeeded = keep
        return keep
    finally:
        if held and not succeeded:
            semaphore.release()


@dataclass(frozen=True)
class _WorkspaceSandboxConfig:
    """Per-workspace sandbox tuning captured at create time."""

    allow_network: bool = False
    readonly_paths: tuple[str, ...] = ()
    extra_env: tuple[tuple[str, str], ...] = ()
    timeout_seconds: int = _DEFAULT_CMD_TIMEOUT


class LocalWorkspaceProvisioningError(RuntimeProviderError):
    """Workspace provisioning (e.g. ``git clone``) failed on the local tier."""


def _spec_allows_network(spec: WorkspaceSpec) -> bool:
    """Consume the explicit allow/deny action resolved by dispatch (default: DENY).

    The egress resolver (``resolve_egress``) maps the effective posture into
    the WorkspaceSpec dialect via ``spec_egress_for_canonical``: ``"outbound"``
    is the explicit ALLOW action (for the local tier that means an explicit
    profile ``network_policy: outbound`` opt-in), ``"none"`` is DENY. Every
    other value (``None``, ``"selected"``, an unrecognised string) denies — an
    unknown value is never treated as allow. This is the ONE local decision
    path; there is no metadata override that could diverge from resolution.
    """
    egress = (spec.egress_policy or "").strip().lower()
    return egress == "outbound"


def _config_from_spec(spec: WorkspaceSpec) -> _WorkspaceSandboxConfig:
    metadata = spec.workspace_metadata or {}
    readonly = tuple(p for p in (metadata.get(_METADATA_READONLY_PATHS) or "").split(os.pathsep) if p.strip())
    extra_env = tuple((key[len(_METADATA_EXTRA_ENV_PREFIX) :], value) for key, value in metadata.items() if key.startswith(_METADATA_EXTRA_ENV_PREFIX))
    return _WorkspaceSandboxConfig(
        allow_network=_spec_allows_network(spec),
        readonly_paths=readonly,
        extra_env=extra_env,
        timeout_seconds=int(spec.timeout_seconds or _DEFAULT_CMD_TIMEOUT),
    )


async def _resolve_workspace_selection(
    pending: Any | None,
    *,
    org_id: str,
    session_factory: Any | None,
    run_id: str,
    node_id: str,
    profile_id: str,
) -> SelectedWorkspaceFolder | None:
    """Resolve the route-attached selection against the current allowlist."""
    if pending is None:
        return None
    selected: SelectedWorkspaceFolder | None = await pending.resolve(
        org_id=org_id,
        session_factory=session_factory,
        run_id=run_id,
        node_id=node_id,
        profile_id=profile_id,
    )
    return selected


async def _audit_selected_workspace(
    pending: Any | None,
    selected: SelectedWorkspaceFolder | None,
    *,
    event_type: str,
    run_id: str,
    node_id: str,
    profile_id: str,
    code: str | None = None,
) -> None:
    """Emit a path-free workspace audit when this dispatch selected a folder."""
    if pending is None or selected is None:
        return
    audit_kwargs: dict[str, Any] = {
        "event_type": event_type,
        "folder": selected,
        "run_id": run_id,
        "node_id": node_id,
        "profile_id": profile_id,
    }
    if code is not None:
        audit_kwargs["code"] = code
    await pending.audit(**audit_kwargs)


def _resolve_workspace_directory(
    spec: WorkspaceSpec,
    selected: SelectedWorkspaceFolder | None,
    host_workspace_path: str,
    host_workspace_read_only: bool,
) -> tuple[str, bool]:
    """Return ``(workspace_dir, host_backed)`` for the local tier."""
    if not host_workspace_path:
        try:
            return tempfile.mkdtemp(prefix=f"{WORKSPACE_DIR_PREFIX}{spec.environment_profile_id}-"), False
        except OSError as exc:
            raise RuntimeError(f"Failed to create workspace temp directory for profile {spec.environment_profile_id}: {exc}") from exc
    if host_workspace_read_only:
        raise ProviderCapabilityUnsupportedError("The OS-sandboxed local runner cannot mount a selected host run directory read-only; select it read-write or use the Docker runner for a read-only bind mount.")
    try:
        workspace_dir = str(validate_host_workspace_path(host_workspace_path))
    except WorkspacePathValidationError as exc:
        raise RuntimeProviderError(f"Refused host run directory for the local runner: {exc.code}") from None
    if selected is not None and workspace_dir != selected.path:
        raise RuntimeProviderError(f"Allowlisted run directory {selected.id} no longer resolves to its selected path; refusing the local mount.")
    return workspace_dir, True


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _is_logical_path_value(value: str, *, host_backed: bool) -> bool:
    if value == SANDBOX_HOME or value.startswith(SANDBOX_HOME + "/"):
        return True
    return bool(host_backed and (value == WORKSPACE_MOUNT or value.startswith(WORKSPACE_MOUNT + "/")))


def _is_logical_env_path(value: str, normalized: str, *, host_backed: bool) -> bool:
    return _is_logical_path_value(normalized, host_backed=host_backed) or _is_logical_path_value(value.replace("\\", "/"), host_backed=host_backed)


def _map_sandbox_env_value(
    value: str,
    *,
    workspace_dir: str,
    control_dir: str | None,
    input_roots: dict[str, str],
) -> str:
    normalized = _normalise_logical_path(value)
    if _is_logical_env_path(value, normalized, host_backed=control_dir is not None):
        input_mapped = _map_registered_input_value(normalized, workspace_dir, input_roots)
        if input_mapped is not None:
            return input_mapped
        return _resolve_workspace_path(workspace_dir, normalized, control_dir=control_dir)
    if normalized != value and _is_logical_path_value(normalized, host_backed=True):
        return normalized
    return value


def _map_registered_input_value(value: str, workspace_dir: str, input_roots: dict[str, str]) -> str | None:
    normalized = _normalise_logical_path(value)
    if is_reserved_control_path(normalized):
        return None
    matched = _select_logical_root(normalized, tuple(input_roots.items()))
    if matched is None:
        return None
    logical_root, host_root = matched
    workspace = Path(workspace_dir).resolve()
    host_relative = Path(host_root).resolve().relative_to(workspace)
    suffix = normalized[len(logical_root) :].lstrip("/")
    relative = host_relative / suffix if suffix else host_relative
    return _resolve_relative_within_root(workspace, relative, value, label=_SANDBOX_WORKSPACE_LABEL)


def _require_control_root(control_dir: str) -> Path:
    path = Path(control_dir)
    try:
        status = os.lstat(path)
    except OSError as exc:
        raise RuntimeProviderError("Private control directory is unavailable") from exc
    if stat.S_ISLNK(status.st_mode) or path.is_junction() or not stat.S_ISDIR(status.st_mode):
        raise RuntimeProviderError("Private control directory is not a real directory")
    return path


def _resolve_relative_within_root(root: Path, relative: Path, original_path: str, *, label: str) -> str:
    candidate = root / relative
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise RuntimeProviderError(f"Path {original_path!r} could not be resolved inside the run directory: {exc}") from exc
    try:
        if resolved.exists() or resolved.is_symlink():
            return str(validate_path_within_root(resolved, root))
    except WorkspacePathValidationError as exc:
        raise RuntimeProviderError(f"Path {original_path!r} escapes the {label}") from exc
    if resolved != root and root not in resolved.parents:
        raise RuntimeProviderError(f"Path {original_path!r} escapes the {label}")
    return str(resolved)


def _resolve_logical_root_path(normalized: str, original_path: str, workspace: Path, control: Path | None) -> str | None:
    if control is not None:
        if normalized == CONTROL_HOME:
            return _resolve_relative_within_root(control, Path(), original_path, label="control directory")
        if normalized.startswith(CONTROL_HOME + "/"):
            return _resolve_relative_within_root(control, Path(normalized[len(CONTROL_HOME) + 1 :]), original_path, label="control directory")
        if normalized == WORKSPACE_MOUNT:
            return _resolve_relative_within_root(workspace, Path(), original_path, label=_SANDBOX_WORKSPACE_LABEL)
        if normalized.startswith(WORKSPACE_MOUNT + "/"):
            return _resolve_relative_within_root(workspace, Path(normalized[len(WORKSPACE_MOUNT) + 1 :]), original_path, label=_SANDBOX_WORKSPACE_LABEL)
        return None
    if normalized == SANDBOX_HOME:
        return _resolve_relative_within_root(workspace, Path(), original_path, label=_SANDBOX_WORKSPACE_LABEL)
    if normalized.startswith(SANDBOX_HOME + "/"):
        return _resolve_relative_within_root(workspace, Path(normalized[len(SANDBOX_HOME) + 1 :]), original_path, label=_SANDBOX_WORKSPACE_LABEL)
    return None


def _resolve_workspace_path(workspace_dir: str, path: str, *, control_dir: str | None = None) -> str:
    if not isinstance(path, str) or "\x00" in path:
        raise RuntimeProviderError(f"Invalid run directory path {path!r}")
    normalized = path.replace("\\", "/")
    workspace = Path(workspace_dir).resolve()
    control = _require_control_root(control_dir) if control_dir is not None else None
    logical = _resolve_logical_root_path(normalized, path, workspace, control)
    if logical is not None:
        return logical
    if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized) or Path(path).is_absolute():
        allowed = f"{CONTROL_HOME}/..., {WORKSPACE_MOUNT}/... or run-directory-relative" if control is not None else f"{SANDBOX_HOME}/... or run-directory-relative"
        raise RuntimeProviderError(f"Path {path!r} is outside the sandbox run directory; only {allowed} paths are allowed")
    return _resolve_relative_within_root(workspace, Path(path), path, label=_SANDBOX_WORKSPACE_LABEL)


def _map_logical_paths_in_text(
    workspace_dir: str,
    text: str,
    *,
    platform: str | None = None,
    control_dir: str | None = None,
    extra_roots: tuple[tuple[str, str], ...] = (),
) -> str:
    workspace_path = str(Path(workspace_dir).resolve())
    roots = ((SANDBOX_HOME, workspace_path),) if control_dir is None else ((CONTROL_HOME, str(_require_control_root(control_dir))), (WORKSPACE_MOUNT, workspace_path))
    target_platform = sys.platform if platform is None else platform
    return _rewrite_logical_references(text, roots + extra_roots, target_platform)


def _create_private_control_dir(profile_id: str, workspace_dir: str) -> str:
    try:
        created = tempfile.mkdtemp(prefix=f"{_CONTROL_DIR_PREFIX}{profile_id}-")
    except OSError as exc:
        raise RuntimeError(f"Failed to create private control directory for profile {profile_id}: {type(exc).__name__}") from exc
    control = Path(created).resolve()
    workspace = Path(workspace_dir).resolve()
    if control == workspace or workspace in control.parents or control in workspace.parents:
        if workspace in control.parents:
            with contextlib.suppress(OSError):
                control.rmdir()
        raise RuntimeProviderError("Refused to create a private control directory inside the selected host run directory; choose a run directory outside the temp root or configure TMPDIR outside it.")
    try:
        control.chmod(0o700)
    except OSError as exc:
        shutil.rmtree(control, ignore_errors=True)
        raise RuntimeError(f"Failed to secure private control directory for profile {profile_id}: {type(exc).__name__}") from exc
    return str(control)


def _remove_control_link(path: Path, status: os.stat_result) -> bool:
    if stat.S_ISLNK(status.st_mode):
        try:
            path.unlink()
        except OSError:
            _log.warning("Private control directory link cleanup failed; leaving it in place")
        return True
    if path.is_junction():
        try:
            path.rmdir()
        except OSError:
            _log.warning("Private control directory junction cleanup failed; leaving it in place")
        return True
    return False


def _resolve_control_cleanup_paths(path: Path, workspace_dir: str) -> tuple[Path, Path | None] | None:
    try:
        resolved_control = path.resolve()
        resolved_workspace = Path(workspace_dir).resolve() if workspace_dir else None
    except OSError:
        _log.warning("Private control directory could not be resolved during cleanup; leaving it in place")
        return None
    return resolved_control, resolved_workspace


def _remove_private_control_dir(control_dir: str, workspace_dir: str) -> None:
    path = Path(control_dir)
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        _log.warning("Private control directory could not be inspected during cleanup; leaving it in place")
        return
    if _remove_control_link(path, status):
        return
    resolved = _resolve_control_cleanup_paths(path, workspace_dir)
    if resolved is None:
        return
    resolved_control, resolved_workspace = resolved
    if resolved_workspace is not None and (resolved_control == resolved_workspace or resolved_control in resolved_workspace.parents or resolved_workspace in resolved_control.parents):
        _log.warning("Refusing to clean a private control directory that overlaps the selected host workspace")
        return
    if not stat.S_ISDIR(status.st_mode):
        try:
            path.unlink()
        except OSError:
            _log.warning("Private control directory cleanup failed; leaving it in place")
        return
    try:
        shutil.rmtree(resolved_control)
    except OSError:
        _log.warning("Private control directory cleanup failed; leaving it in place")


def _workspace_output_exists(workspace_dir: str) -> bool:
    return (Path(workspace_dir).resolve() / _WORKSPACE_OUTPUT_FILENAME).exists()


def _workspace_output_preexists_best_effort(workspace_dir: str) -> bool:
    try:
        return _workspace_output_exists(workspace_dir)
    except Exception:
        _log.warning("local.host_workspace_output_preexist_check_failed", exc_info=True)
        return True


def _harvest_workspace_output(workspace_dir: str, control_dir: str, preexisting: bool) -> None:
    if preexisting:
        return
    target = _require_control_root(control_dir) / _WORKSPACE_OUTPUT_FILENAME
    if target.exists():
        return
    source = Path(workspace_dir).resolve() / _WORKSPACE_OUTPUT_FILENAME
    if not source.exists():
        return
    if source.is_symlink() or not source.is_file():
        return
    shutil.move(str(source), str(target))


async def _harvest_workspace_output_best_effort(workspace_dir: str, control_dir: str, preexisting: bool) -> None:
    try:
        await asyncio.to_thread(_harvest_workspace_output, workspace_dir, control_dir, preexisting)
    except Exception:
        _log.warning("local.host_workspace_output_harvest_failed", exc_info=True)


def _workspace_run_context(spec: WorkspaceSpec) -> tuple[str, str, str]:
    metadata = spec.workspace_metadata or {}
    run_id = str(metadata.get(RUN_ID) or (spec.run_id if spec.run_id is not None else ""))
    node_id = str(metadata.get(NODE_ID) or "")
    profile_id = str(spec.environment_profile_id) if spec.environment_profile_id is not None else ""
    return run_id, node_id, profile_id


def _workspace_selection_context(spec: WorkspaceSpec, pending: Any | None) -> tuple[str, Any | None]:
    if pending is None:
        return str(spec.organisation_id), None
    org_id = pending.org_id if pending.org_id is not None else str(spec.organisation_id)
    return org_id, pending.session_factory


def _host_workspace_target(spec: WorkspaceSpec, selected: SelectedWorkspaceFolder | None) -> tuple[str, bool]:
    if selected is not None:
        return selected.path, selected.read_only
    return (spec.host_workspace_path or "").strip(), spec.host_workspace_read_only


class LocalRuntimeProvider(RuntimeProvider):
    """Run agent commands under the OS sandbox, with a concurrency cap."""

    provider_id = "local"

    #: Tells node_runner this provider's streaming exec accepts ``cmd_timeout``.
    supports_command_timeout = True

    def __init__(self, max_concurrency: int = 2, *, sandbox: ProcessSandbox | None = None, platform: str | None = None) -> None:
        self._max_concurrency = max_concurrency
        self._workspaces: dict[str, str] = {}
        self._configs: dict[str, _WorkspaceSandboxConfig] = {}
        self._host_workspaces: set[str] = set()
        self._control_dirs: dict[str, str] = {}
        self._workspace_input_roots: dict[str, dict[str, str]] = {}

        self._exec_tasks: set[asyncio.Task[None]] = set()
        # Active sandboxed commands per workspace ref: (abort event, finished
        # event). destroy_workspace aborts and waits for these before deleting
        # the workspace, so a stalled writer can never race directory removal.
        self._active_runs: dict[str, set[tuple[asyncio.Event, asyncio.Event]]] = {}
        # Production construction uses the real executor; a test injects a
        # ProcessSandbox with a fake executor_argv (the only test-only seam).
        self._sandbox: ProcessSandbox = sandbox or ProcessSandbox(platform=platform)
        #: Injectable OS-name seam (default ``sys.platform``). Production never
        #: sets it; tests inject ``win32``/``linux`` so the host-shell argv
        #: builder is exercised for both branch families on either host.
        self._platform = platform

    def _platform_name(self) -> str:
        return sys.platform if self._platform is None else self._platform

    def supports(self, profile: Any) -> bool:
        """Best-effort auto-detection — no longer consulted by the hub (FAR-587)."""
        hint = getattr(profile, "provider_hint", None) or ""
        if hint.lower() == "local":
            return True
        if hint.lower() == "e2b":
            return False
        image_ref = getattr(profile, "image_ref", None) or ""
        return "e2b" not in image_ref.lower()

    async def discover(self) -> Any:
        """Discover the executor (raises SandboxExecutorUnavailableError)."""
        return await self._sandbox.discover()

    async def create_workspace(self, spec: WorkspaceSpec) -> str:
        """Create an ephemeral workspace, or use the selected allowlisted host folder.

        Without a selected host folder this creates a temp directory on the
        host as the workspace root (the historical behaviour). With a selected
        host folder the folder itself is the run workspace: the sandbox works
        directly in the allowlisted folder, so writes are live on the host
        (never copied back), and ``destroy_workspace`` never deletes it. A
        private per-run control directory (mode 0700, outside the selected
        folder) holds prompt/input/output/log/schema/bridge control artefacts,
        matching the Docker runner's workspace/control split;
        ``destroy_workspace`` removes only that control directory.

        The route-applied profile selection is resolved against the
        organisation's CURRENT allowlist and the folder revalidated immediately
        before creation (an admin removing the folder after route resolution
        makes creation fail closed). A read-only selection is refused on this
        tier during resolution with the typed refusal (the OS sandbox grants
        the workspace read-write; Docker bind mounts support ``:ro``).

        A first-class ``spec.repo_url`` is cloned into the workspace through the
        sandbox; that single provisioning step is granted network access because
        the operator asked to clone a repository (it is not agent execution).
        """
        run_id, node_id, profile_id = _workspace_run_context(spec)
        pending = spec.pending_workspace_selection
        org_id, session_factory = _workspace_selection_context(spec, pending)
        selected = await _resolve_workspace_selection(
            pending,
            org_id=org_id,
            session_factory=session_factory,
            run_id=run_id,
            node_id=node_id,
            profile_id=profile_id,
        )
        host_workspace_path, host_workspace_read_only = _host_workspace_target(spec, selected)
        workspace_dir = ""
        control_dir: str | None = None
        try:
            workspace_dir, host_backed = _resolve_workspace_directory(
                spec,
                selected,
                host_workspace_path,
                host_workspace_read_only,
            )
            if host_backed:
                control_dir = _create_private_control_dir(str(spec.environment_profile_id), workspace_dir)
            ref = str(uuid.uuid4())
            config = _config_from_spec(spec)
            await self._clone_repo_if_requested(spec, workspace_dir, config, host_backed=host_backed)
            self._workspaces[ref] = workspace_dir
            self._configs[ref] = config
            if host_backed:
                self._host_workspaces.add(ref)
                self._control_dirs[ref] = cast(str, control_dir)
        except BaseException as exc:
            if control_dir is not None:
                _remove_private_control_dir(control_dir, workspace_dir)
            if isinstance(exc, asyncio.CancelledError):
                raise
            await _audit_selected_workspace(
                pending,
                selected,
                event_type="runner_workspace_mount_refused",
                run_id=run_id,
                node_id=node_id,
                profile_id=profile_id,
                code="workspace_provision_failed",
            )
            raise
        await _audit_selected_workspace(
            pending,
            selected,
            event_type="runner_workspace_mounted",
            run_id=run_id,
            node_id=node_id,
            profile_id=profile_id,
        )
        return ref

    async def _clone_repo_if_requested(
        self,
        spec: WorkspaceSpec,
        workspace_dir: str,
        config: _WorkspaceSandboxConfig,
        *,
        host_backed: bool,
    ) -> None:
        """Clone ``spec.repo_url`` into the workspace; clean up an ephemeral dir on failure."""
        repo_url = spec.repo_url
        if not repo_url:
            return
        try:
            provisioning = _WorkspaceSandboxConfig(
                allow_network=True,
                readonly_paths=config.readonly_paths,
                extra_env=config.extra_env,
                timeout_seconds=config.timeout_seconds,
            )
            clone_result = await self._run_in_sandbox(
                workspace_dir,
                ["git", "clone", repo_url, "."],
                config=provisioning,
                cmd_timeout=spec.timeout_seconds,
            )
            if clone_result.exit_code != 0:
                detail = (clone_result.stderr or clone_result.stdout or "").strip()[:500]
                raise LocalWorkspaceProvisioningError(f"git clone of {repo_url!r} into the local run directory failed (exit {clone_result.exit_code})" + (f": {detail}" if detail else ""))
        except (asyncio.CancelledError, Exception):
            # Cleanup safety: NEVER delete a selected host folder on failure.
            if not host_backed:
                await asyncio.to_thread(shutil.rmtree, workspace_dir, ignore_errors=True)
            raise

    async def exec_command(
        self,
        provider_ref: str,
        command: list[str],
        *,
        cmd_timeout: int | None = None,
    ) -> ExecResult:
        workspace_dir = self._workspaces.get(provider_ref)
        if workspace_dir is None:
            raise ValueError(f"Unknown workspace: {provider_ref}")
        control_dir = self._control_dirs.get(provider_ref)
        preexisting_output = control_dir is not None and _workspace_output_preexists_best_effort(workspace_dir)
        abort, finished = self._register_active_run(provider_ref)
        try:
            result = await self._run_in_sandbox(
                workspace_dir,
                command,
                config=self._configs.get(provider_ref, _WorkspaceSandboxConfig()),
                cmd_timeout=cmd_timeout,
                abort_event=abort,
                control_dir=control_dir,
            )
            if control_dir is not None:
                await _harvest_workspace_output_best_effort(workspace_dir, control_dir, preexisting_output)
            return result
        finally:
            finished.set()
            self._unregister_active_run(provider_ref, abort, finished)

    async def exec_command_stream(
        self,
        provider_ref: str,
        command: list[str],
        *,
        environment: dict[str, str] | None = None,
        cmd_timeout: int | None = None,
    ) -> ExecProcess:
        """Buffered streaming exec through the OS sandbox.

        MXC is a fire-and-forget runner with passthrough stdio; live chunk
        streaming is not exposed here. The contract is satisfied by running to
        completion and yielding the captured stdout/stderr as chunks, then the
        exit code — never a fabricated success.

        ``cmd_timeout`` (the node timeout threaded by node_runner) bounds the
        sandboxed command itself. ``ExecProcess.kill`` aborts the command and
        WAITS for the process tree to be terminated before returning, so a
        stalled node cannot keep writing after the watchdog fails it.
        """
        workspace_dir = self._workspaces.get(provider_ref)
        if workspace_dir is None:
            raise ValueError(f"Unknown workspace: {provider_ref}")
        config = self._configs.get(provider_ref, _WorkspaceSandboxConfig())
        if environment:
            merged = dict(config.extra_env)
            merged.update(environment)
            config = replace(config, extra_env=tuple(merged.items()))

        channels: asyncio.Queue[ExecStreamChunk | None] = asyncio.Queue()
        abort, finished = self._register_active_run(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        preexisting_output = control_dir is not None and _workspace_output_preexists_best_effort(workspace_dir)

        async def _kill() -> None:
            """Abort the streaming command and wait for its process tree to exit."""
            abort.set()
            await finished.wait()

        process = ExecProcess(self._drain(channels), _kill)
        task = asyncio.create_task(
            self._run_stream(
                process,
                channels,
                abort,
                finished,
                provider_ref,
                workspace_dir,
                command,
                config,
                cmd_timeout,
                control_dir,
                preexisting_output,
            )
        )
        self._exec_tasks.add(task)
        task.add_done_callback(self._exec_tasks.discard)
        return process

    async def _run_stream(
        self,
        process: ExecProcess,
        channels: asyncio.Queue[ExecStreamChunk | None],
        abort: asyncio.Event,
        finished: asyncio.Event,
        provider_ref: str,
        workspace_dir: str,
        command: list[str],
        config: _WorkspaceSandboxConfig,
        cmd_timeout: int | None,
        control_dir: str | None,
        preexisting_output: bool,
    ) -> None:
        try:
            result = await self._run_in_sandbox(workspace_dir, command, config=config, cmd_timeout=cmd_timeout, abort_event=abort, control_dir=control_dir)
            if control_dir is not None:
                await _harvest_workspace_output_best_effort(workspace_dir, control_dir, preexisting_output)
        except RuntimeProviderError as exc:
            process.error = str(exc)
        except Exception as exc:
            process.error = f"{type(exc).__name__}: {exc}"
        else:
            if result.stdout:
                await channels.put(ExecStreamChunk(stream="stdout", data=result.stdout))
            if result.stderr:
                await channels.put(ExecStreamChunk(stream="stderr", data=result.stderr))
            process.exit_code = result.exit_code
        finally:
            await channels.put(None)
            process.done.set()
            finished.set()
            self._unregister_active_run(provider_ref, abort, finished)

    def _register_active_run(self, provider_ref: str) -> tuple[asyncio.Event, asyncio.Event]:
        abort = asyncio.Event()
        finished = asyncio.Event()
        self._active_runs.setdefault(provider_ref, set()).add((abort, finished))
        return abort, finished

    def _unregister_active_run(self, provider_ref: str, abort: asyncio.Event, finished: asyncio.Event) -> None:
        self._active_runs.get(provider_ref, set()).discard((abort, finished))

    async def _drain(self, channels: asyncio.Queue[ExecStreamChunk | None]) -> AsyncIterator[ExecStreamChunk]:
        while True:
            item = await channels.get()
            if item is None:
                return
            yield item

    async def destroy_workspace(self, provider_ref: str) -> None:
        """Stop any live command for the workspace, then remove private state.

        A workspace backed by an allowlisted host folder is detached only — the
        host folder is NEVER deleted (it belongs to the host operator, not the
        sandbox). Only its private per-run control directory is removed.
        Ephemeral mkdtemp workspaces are removed in full.

        State is only forgotten after the wait succeeds: on timeout the
        registration (workspace path, config, control dir and active runs) is
        kept intact so a retry or ``close()`` can still find and remove it.
        """
        workspace_dir = self._workspaces.get(provider_ref)
        if workspace_dir is None:
            self._workspace_input_roots.pop(provider_ref, None)
            control_dir = self._control_dirs.pop(provider_ref, None)
            self._configs.pop(provider_ref, None)
            self._active_runs.pop(provider_ref, None)
            self._host_workspaces.discard(provider_ref)
            if control_dir is not None:
                await asyncio.to_thread(_remove_private_control_dir, control_dir, "")
            return
        active = list(self._active_runs.get(provider_ref, set()))
        for abort, _finished in active:
            abort.set()
        if active:
            try:
                await asyncio.wait_for(asyncio.gather(*(finished.wait() for _abort, finished in active)), timeout=_DESTROY_WAIT_TIMEOUT)
            except TimeoutError as exc:
                raise RuntimeProviderError(f"Refusing to delete workspace {provider_ref}: an active command has not terminated") from exc
        host_backed = provider_ref in self._host_workspaces
        self._workspace_input_roots.pop(provider_ref, None)
        control_dir = self._control_dirs.pop(provider_ref, None)
        self._workspaces.pop(provider_ref, None)
        self._configs.pop(provider_ref, None)
        self._active_runs.pop(provider_ref, None)
        self._host_workspaces.discard(provider_ref)
        if host_backed:
            if control_dir is not None:
                await asyncio.to_thread(_remove_private_control_dir, control_dir, workspace_dir)
            _log.info("Local workspace %s is host-folder backed; detached control data without touching the host folder", provider_ref)
            return
        try:
            await asyncio.to_thread(shutil.rmtree, workspace_dir, ignore_errors=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to remove workspace %s", provider_ref)

    async def get_workspace_status(self, provider_ref: str) -> str:
        return "running" if provider_ref in self._workspaces else "terminated"

    async def apply_isolation(
        self,
        provider_ref: str,
        spec: WorkspaceSpec,
        policy: IsolationPolicy,
    ) -> str | None:
        """Enforce the local sandbox's isolation controls, or refuse honestly.

        The OS sandbox enforces the workspace/filesystem grants and
        capability-based network denial. Controls it cannot express are refused
        with the typed :class:`ProviderCapabilityUnsupportedError` — never a
        silent drop. The refusal rule is the ONE shared owner
        :func:`unsupported_local_control` (also used by the profile guard and
        dispatch routing), so the refusal vocabularies cannot drift.
        """
        unsupported = unsupported_local_control(
            read_only=policy.read_only,
            egress_allowlist=policy.egress_allowlist,
            git_credentials=policy.git_credentials,
        )
        if unsupported is not None:
            raise ProviderCapabilityUnsupportedError(
                f"The OS-sandboxed local runner cannot enforce {unsupported} on this host. Run directories are read-write and network control is capability-based deny/outbound only. Use Docker or E2B for read-only, selected-allowlist or git-credential-scoped controls."
            )
        return None

    async def close(self) -> None:
        for provider_ref in tuple(self._workspaces.keys()):
            try:
                await self.destroy_workspace(provider_ref)
            except Exception:
                _log.exception("Failed to remove workspace %s during close()", provider_ref)

    # ------------------------------------------------------------------
    # File-I/O primitives — operate on the host workspace directly.
    # ------------------------------------------------------------------

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path, control_dir=self._control_dirs.get(provider_ref))
        try:
            return await asyncio.to_thread(_read_bytes, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"read_file failed for {path!r}: {exc}") from exc

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path, control_dir=self._control_dirs.get(provider_ref))
        try:
            await asyncio.to_thread(_write_bytes, resolved, data)
        except OSError as exc:
            raise RuntimeProviderError(f"write_file failed for {path!r}: {exc}") from exc

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path, control_dir=self._control_dirs.get(provider_ref))
        try:
            names = await asyncio.to_thread(os.listdir, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"list_files failed for {path!r}: {exc}") from exc
        base = path.rstrip("/") or "/"
        return sorted(f"{base}/{name}" if base != "/" else f"/{name}" for name in names)

    async def get_info(self, provider_ref: str, path: str) -> WorkspaceFileInfo:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path, control_dir=self._control_dirs.get(provider_ref))
        try:
            file_stat = await asyncio.to_thread(os.stat, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"get_info failed for {path!r}: {exc}") from exc
        return WorkspaceFileInfo(path=path, size=int(file_stat.st_size), is_dir=stat.S_ISDIR(file_stat.st_mode))

    async def read_log_tail(self, provider_ref: str, *, max_bytes: int) -> bytes:
        """Return the newest ``max_bytes`` characters of the run's agent log.

        On a host-backed run ``/home/user/agent.log`` resolves into the private
        per-run control directory; on an ephemeral workspace it resolves into
        the workspace root (historical behaviour).
        """
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, "/home/user/agent.log", control_dir=self._control_dirs.get(provider_ref))
        try:
            data = await asyncio.to_thread(_read_bytes, resolved)
        except FileNotFoundError:
            return b""
        except OSError as exc:
            raise RuntimeProviderError(f"read_log_tail failed: {exc}") from exc
        text = bytes(data).decode("utf-8", errors="replace")
        if max_bytes <= 0:
            return b""
        return text[-max_bytes:].encode("utf-8")

    # ------------------------------------------------------------------
    # Node-runner command/env contract for the OS-sandboxed local tier
    # ------------------------------------------------------------------

    def map_sandbox_env(self, provider_ref: str, env: dict[str, str]) -> dict[str, str]:
        """Map logical control/workspace env VALUES to host paths.

        On an ephemeral workspace only ``/home/user/...`` values are mapped
        (onto the workspace root, historical behaviour). On a host-backed run
        ``/home/user/...`` values map to the private control directory and
        ``/workspace/...`` values map to the selected host workspace folder;
        registered managed workspace-input destinations resolve to their
        selected host-folder subdirectories before the control-root mapping
        applies, and ``FARNA_CONTROL_WORKSPACE_DIR`` is injected when absent so
        the run environment carries the workspace root like the Docker runner.
        String values are normalised before the logical-prefix check, so
        backslash-separated and dot-segment forms match their canonical
        forward-slash spellings.
        """
        workspace_dir = self._require_workspace(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        input_roots = dict(self._registered_input_roots(provider_ref)) if control_dir is not None else {}
        mapped: dict[str, str] = {}
        for key, value in env.items():
            mapped[key] = _map_sandbox_env_value(value, workspace_dir=workspace_dir, control_dir=control_dir, input_roots=input_roots) if isinstance(value, str) else value
        if control_dir is not None:
            mapped.setdefault(WORKSPACE_DIR_ENV, str(Path(workspace_dir).resolve()))
        return mapped

    def map_agent_path(self, provider_ref: str, path: str) -> str:
        workspace_dir = self._require_workspace(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        input_roots = dict(self._registered_input_roots(provider_ref)) if control_dir is not None else {}
        if input_roots:
            mapped = _map_registered_input_value(path, workspace_dir, input_roots)
            if mapped is not None:
                return mapped
        return _resolve_workspace_path(workspace_dir, path, control_dir=control_dir)

    def _registered_input_roots(self, provider_ref: str) -> tuple[tuple[str, str], ...]:
        return tuple((logical_root, target_root) for logical_root, target_root in self._workspace_input_roots.get(provider_ref, {}).items() if is_managed_input_root(logical_root))

    def _logical_roots(self, provider_ref: str, workspace_path: str, control_dir: str | None) -> tuple[tuple[str, str], ...]:
        roots = ((SANDBOX_HOME, workspace_path),) if control_dir is None else ((CONTROL_HOME, str(_require_control_root(control_dir))), (WORKSPACE_MOUNT, workspace_path))
        return roots + self._registered_input_roots(provider_ref)

    def map_agent_text(self, provider_ref: str, text: str) -> str:
        workspace_dir = self._require_workspace(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        workspace_path = str(Path(workspace_dir).resolve())
        roots = self._logical_roots(provider_ref, workspace_path, control_dir)
        return _map_logical_paths_in_plain_text(text, roots, self._platform_name())

    def map_agent_command(self, provider_ref: str, text: str) -> str:
        workspace_dir = self._require_workspace(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        return _map_logical_paths_in_text(
            workspace_dir,
            text,
            platform=self._platform_name(),
            control_dir=control_dir,
            extra_roots=self._registered_input_roots(provider_ref),
        )

    def map_workspace_input_dest(self, provider_ref: str, dest: str) -> str:
        workspace_dir = self._require_workspace(provider_ref)
        try:
            canonical = canonicalise_managed_input_dest(dest)
        except InvalidManagedInputDestError as exc:
            raise RuntimeProviderError(f"Managed workspace input destination {dest!r} is not a safe run directory subdirectory: {exc.detail}") from None
        relative = canonical[len(CONTROL_HOME) + 1 :]
        if any(_WINDOWS_DRIVE_RE.match(part) for part in relative.split("/")):
            raise RuntimeProviderError(f"Managed workspace input destination {dest!r} is not a safe run directory subdirectory")
        if self._control_dirs.get(provider_ref) is None:
            return canonical
        workspace = Path(workspace_dir).resolve()
        target = _resolve_relative_within_root(workspace, Path(relative), dest, label=_SANDBOX_WORKSPACE_LABEL)
        self._workspace_input_roots.setdefault(provider_ref, {})[canonical] = target
        return f"{WORKSPACE_MOUNT}/{relative}"

    def sandbox_shell_argv(self, provider_ref: str, command: str, *, log_path: str | None = None) -> list[str]:
        """Build the host-shell argv for *command*, optionally redirecting to a log.

        This is the provider half of the node-runner command contract:
        node_runner asks the provider how to wrap the command and where its log
        goes instead of hardcoding ``bash -c`` and a ``/home/user`` redirect.
        The log path (when supplied) is mapped INSIDE the run's control
        directory on a host-backed workspace (never the selected host folder)
        or the workspace grant on an ephemeral one. Logical path references in
        the command are mapped accordingly: ``/home/user`` to the control
        directory and ``/workspace`` to the workspace on host-backed runs (the
        whole ``/home/user`` root maps to the workspace on ephemeral runs). The
        shell is one the platform actually ships:

        - Windows: the mapped command line is passed directly to
          ``cmd.exe /d /s /c`` (no wrapper file is written anywhere — not in
          the agent-writable workspace, so a pre-seeded reparse point or a
          concurrent command has nothing to redirect or collide with);
        - POSIX: ``bash -c`` when available, else ``/bin/sh -c``.
        """
        platform = self._platform_name()
        workspace_dir = self._require_workspace(provider_ref)
        control_dir = self._control_dirs.get(provider_ref)
        host_log = _resolve_workspace_path(workspace_dir, log_path, control_dir=control_dir) if log_path is not None else None
        mapped_command = self.map_agent_command(provider_ref, command)
        if platform == "win32":
            return _build_windows_shell_argv(workspace_dir, mapped_command, host_log)
        return _build_posix_shell_argv(mapped_command, host_log)

    def _require_workspace(self, provider_ref: str) -> str:
        workspace_dir = self._workspaces.get(provider_ref)
        if workspace_dir is None:
            raise ValueError(f"Unknown workspace: {provider_ref}")
        return workspace_dir

    # ------------------------------------------------------------------
    # Sandbox execution
    # ------------------------------------------------------------------

    async def _run_in_sandbox(
        self,
        workspace_dir: str,
        command: list[str],
        *,
        config: _WorkspaceSandboxConfig,
        cmd_timeout: int | None = None,
        abort_event: asyncio.Event | None = None,
        control_dir: str | None = None,
    ) -> ExecResult:
        effective_timeout = cmd_timeout if cmd_timeout is not None else config.timeout_seconds
        if control_dir is not None:
            _require_control_root(control_dir)
        policy = SandboxPolicy(
            workspace_dir=workspace_dir,
            control_dir=control_dir,
            readonly_paths=config.readonly_paths,
            allow_network=config.allow_network,
            command_timeout_seconds=float(effective_timeout),
            extra_env=config.extra_env,
        )
        container_id = f"farna-control-{uuid.uuid4().hex[:16]}"
        semaphore = _process_concurrency_semaphore(self._max_concurrency)
        if not await _acquire_semaphore_or_abort(semaphore, abort_event):
            return ExecResult(exit_code=-1, stdout="", stderr="Command cancelled before start (sandbox torn down)", duration_ms=0)
        start = time.monotonic()
        try:
            if abort_event is not None and getattr(self._sandbox, "supports_abort", False):
                return await self._sandbox.run(policy, command, container_id=container_id, abort_event=abort_event)
            return await self._sandbox.run(policy, command, container_id=container_id)
        except SandboxExecutorUnavailableError:
            raise
        except RuntimeProviderError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.exception("LocalRuntimeProvider sandbox exec failed")
            duration = int((time.monotonic() - start) * 1000)
            return ExecResult(exit_code=-1, stdout="", stderr=f"Command execution failed: {type(exc).__name__}: {exc}", duration_ms=duration)
        finally:
            semaphore.release()


def _read_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def _write_bytes(path: str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _build_posix_shell_argv(command: str, host_log: str | None) -> list[str]:
    """POSIX argv: run the command in bash (or /bin/sh) with output to the mapped log."""
    shell = shutil.which("bash") or ("/bin/bash" if Path("/bin/bash").exists() else "/bin/sh")
    from farna.core.runtime_provider.process_sandbox import _quote_posix_arg

    script = command if host_log is None else f"(\n{command}\n) > {_quote_posix_arg(host_log)} 2>&1"
    return [shell, "-c", script]


def _build_windows_shell_argv(workspace_dir: str, command: str, host_log: str | None) -> list[str]:
    """Windows argv: pass the mapped command line directly to ``cmd.exe /d /s /c``.

    No file is written: the direct ``cmd.exe /d /s /c`` command line avoids the
    agent-writable workspace entirely (so there is no fixed wrapper path to
    follow a reparse point, collide between concurrent commands, or leak when a
    run fails). The executor sets the process cwd to the workspace, so no
    ``cd`` step is needed (and ``cd`` inside an AppContainer can itself be
    denied). Output is redirected via cmd's parenthesized grouping so the
    command's exit code is preserved.
    """
    _ = workspace_dir
    from farna.core.runtime_provider.process_sandbox import _quote_windows_arg

    script = command.rstrip("\n")
    if host_log is not None:
        script = f"({script}) > {_quote_windows_arg(host_log)} 2>&1"
    return ["cmd.exe", "/d", "/s", "/c", script]


def create_local_provider_from_env(*, sandbox: ProcessSandbox | None = None) -> LocalRuntimeProvider:
    """Build a LocalRuntimeProvider configured from the runtime store / environment."""
    return LocalRuntimeProvider(max_concurrency=resolve_max_local_concurrency(), sandbox=sandbox)
