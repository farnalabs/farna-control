"""LocalRuntimeProvider — OS-sandboxed agent execution on the host, with a concurrency cap.

FAR-3279: this provider now runs every command through an OS sandbox
(:class:`farna.core.runtime_provider.process_sandbox.ProcessSandbox`, i.e.
Microsoft Execution Containers). It is **not** an unsandboxed host-process
runner any more:

- the workspace is the only read-write grant; a temp dir is the only other one,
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

File-I/O primitives are overridden to operate on the workspace directory
**directly** (the trusted backend writes the prompt before the grant and reads
``output.json`` after the run), mapping the container-shaped ``/home/user/...``
paths the node runner uses onto the workspace. A file created before the
sandbox grant is read inside the sandbox — proven against the real executor
(RISK 1, FAR-3279).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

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
from farna.core.workspace_labels import NODE_ID, RUN_ID
from farna.core.workspace_paths import SelectedWorkspaceFolder, WorkspacePathValidationError, validate_host_workspace_path, validate_path_within_root
from farna.settings import effective_local_concurrency

_log = logging.getLogger(__name__)

_DEFAULT_CMD_TIMEOUT = 300
#: Bound on how long destroy_workspace waits for active commands to stop.
_DESTROY_WAIT_TIMEOUT = 30.0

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
        raise ProviderCapabilityUnsupportedError("The OS-sandboxed local runner cannot mount a selected host workspace read-only; select it read-write or use the Docker runner for a read-only bind mount.")
    try:
        workspace_dir = str(validate_host_workspace_path(host_workspace_path))
    except WorkspacePathValidationError as exc:
        raise RuntimeProviderError(f"Refused host workspace for the local runner: {exc.code}") from None
    if selected is not None and workspace_dir != selected.path:
        raise RuntimeProviderError(f"Allowlisted workspace folder {selected.id} no longer resolves to its selected path; refusing the local mount.")
    return workspace_dir, True


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _resolve_workspace_path(workspace_dir: str, path: str) -> str:
    """Resolve a workspace path (``/home/user/...`` or relative) INSIDE the workspace.

    Every file primitive (read/write/list/stat) and the command wrapper route
    through here. The rules:

    - ``/home/user`` and ``/home/user/<rest>`` map under the workspace root;
    - a relative path is joined onto the workspace root;
    - any OTHER absolute path (POSIX ``/etc/...``, Windows ``C:\\...``, UNC) is
      rejected — an existing host path is never returned as-is;
    - the resolved path (with ``..`` collapsed and symlinks/junctions followed)
      MUST equal the workspace root or sit inside it. A traversal that escapes
      or a symlink whose target leaves the workspace raises
      :class:`RuntimeProviderError`.
    """
    if not isinstance(path, str) or "\x00" in path:
        raise RuntimeProviderError(f"Invalid workspace path {path!r}")
    workspace = Path(workspace_dir).resolve()
    normalized = path.replace("\\", "/")
    if normalized == SANDBOX_HOME:
        relative = Path()
    elif normalized.startswith(SANDBOX_HOME + "/"):
        relative = Path(normalized[len(SANDBOX_HOME) + 1 :])
    else:
        if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized) or Path(path).is_absolute():
            raise RuntimeProviderError(f"Path {path!r} is outside the sandbox workspace; only /home/user/... or workspace-relative paths are allowed")
        relative = Path(path)
    candidate = workspace / relative
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise RuntimeProviderError(f"Path {path!r} could not be resolved inside the workspace: {exc}") from exc
    try:
        if resolved.exists() or resolved.is_symlink():
            # The shared containment primitive: resolves symlinks so a link
            # inside the workspace cannot escape it.
            return str(validate_path_within_root(resolved, workspace))
    except WorkspacePathValidationError as exc:
        raise RuntimeProviderError(f"Path {path!r} escapes the sandbox workspace") from exc
    if resolved != workspace and workspace not in resolved.parents:
        raise RuntimeProviderError(f"Path {path!r} escapes the sandbox workspace")
    return str(resolved)


_HOME_FOLLOW_CHARS = frozenset("/\\ \t\r\n\"'`;|&()<>")
_WINDOWS_TOKEN_DELIMITERS = frozenset(" \t\r\n\"'`;|&()<>")
_POSIX_TOKEN_DELIMITERS = frozenset(" \t\r\n\"'`;|&()<>")


def _home_reference_boundary_ok(text: str, index: int) -> bool:
    """True when ``/home/user`` at *index* is a standalone path reference."""
    if index > 0 and (text[index - 1].isalnum() or text[index - 1] in "_/.-"):
        return False
    end = index + len(SANDBOX_HOME)
    return end >= len(text) or text[end] in _HOME_FOLLOW_CHARS


def _home_token_end(text: str, start: int, delimiters: frozenset[str]) -> int:
    end = start
    while end < len(text) and text[end] not in delimiters:
        end += 1
    return end


def _mapped_home_path(workspace_path: str, suffix: str, platform: str) -> str:
    if not suffix:
        return workspace_path
    if platform == "win32":
        return workspace_path.rstrip("\\/") + suffix.replace("/", "\\")
    return workspace_path.rstrip("/") + suffix


def _escape_posix_double_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def _advance_posix_quote_state(text: str, index: int, quote: str | None) -> tuple[str | None, int]:
    """Advance POSIX quote parsing at *index*, returning ``(quote, next_index)``."""
    char = text[index]
    if quote == "'":
        return (None if char == "'" else quote), index + 1
    if quote == '"':
        if char == "\\" and index + 1 < len(text):
            return quote, index + 2
        return (None if char == '"' else quote), index + 1
    if char in ("'", '"'):
        return char, index + 1
    return quote, index + 1


def _advance_quote_state(text: str, index: int, quote: str | None, platform: str) -> tuple[str | None, int]:
    """Advance shell quote parsing at *index* for the target platform."""
    if platform == "win32":
        char = text[index]
        if char == '"':
            return (None if quote == '"' else '"'), index + 1
        return quote, index + 1
    return _advance_posix_quote_state(text, index, quote)


def _replace_home_reference(text: str, index: int, workspace_path: str, platform: str, quote: str | None) -> tuple[str, int]:
    """Map one ``/home/user`` reference at *index* for the active shell quote."""
    suffix_start = index + len(SANDBOX_HOME)
    if platform == "win32":
        token_end = _home_token_end(text, suffix_start, _WINDOWS_TOKEN_DELIMITERS)
        mapped = _mapped_home_path(workspace_path, text[suffix_start:token_end], platform)
        return (mapped if quote == '"' else f'"{mapped}"'), token_end
    token_end = _home_token_end(text, suffix_start, _POSIX_TOKEN_DELIMITERS)
    mapped = _mapped_home_path(workspace_path, text[suffix_start:token_end], platform)
    if quote == '"':
        replaced = _escape_posix_double_quoted(mapped)
    elif quote == "'":
        replaced = mapped.replace("'", "'\\''")
    else:
        replaced = shlex.quote(mapped)
    return replaced, token_end


def _rewrite_home_references(text: str, workspace_path: str, platform: str) -> str:
    """Rewrite ``/home/user`` references with quote-aware path quoting.

    A reference inside an existing quote is replaced by the mapped path (with
    the appropriate in-quote escaping); an unquoted reference consumes the
    whole path token and is emitted quoted so spaces and shell metacharacters
    in the workspace path cannot split the token.
    """
    result: list[str] = []
    index = 0
    length = len(text)
    quote: str | None = None
    while index < length:
        new_quote, new_index = _advance_quote_state(text, index, quote, platform)
        quote = new_quote
        if new_index > index + 1:
            result.append(text[index:new_index])
            index = new_index
            continue
        if text.startswith(SANDBOX_HOME, index) and _home_reference_boundary_ok(text, index):
            replaced, index = _replace_home_reference(text, index, workspace_path, platform, quote)
            result.append(replaced)
            continue
        result.append(text[index])
        index += 1
    return "".join(result)


def _map_logical_paths_in_text(workspace_dir: str, text: str, *, platform: str | None = None) -> str:
    """Rewrite ``/home/user`` path references in a command string to the host workspace.

    Used by the local shell wrapper so an agent command authored against the
    container-shaped home (``/home/user/prompt.md``) addresses the real
    workspace on this host. The workspace path is emitted natively (POSIX
    forward slashes, Windows backslashes), quoted for the target shell so a
    workspace path containing spaces (or non-ASCII) survives intact.
    """
    if SANDBOX_HOME not in text:
        return text
    workspace_path = str(Path(workspace_dir).resolve())
    target_platform = sys.platform if platform is None else platform
    return _rewrite_home_references(text, workspace_path, target_platform)


class LocalRuntimeProvider(RuntimeProvider):
    """Run agent commands under the OS sandbox, with a concurrency cap."""

    provider_id = "local"

    #: Tells node_runner this provider's streaming exec accepts ``cmd_timeout``.
    supports_command_timeout = True

    def __init__(self, max_concurrency: int = 2, *, sandbox: ProcessSandbox | None = None, platform: str | None = None) -> None:
        self._max_concurrency = max_concurrency
        self._workspaces: dict[str, str] = {}
        self._configs: dict[str, _WorkspaceSandboxConfig] = {}
        # Refs backed by an allowlisted host folder. destroy_workspace
        # NEVER deletes these paths; only ephemeral mkdtemp workspaces are removed.
        self._host_workspaces: set[str] = set()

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
        (never copied back), and ``destroy_workspace`` never deletes it.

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
        metadata = spec.workspace_metadata or {}
        run_id = str(metadata.get(RUN_ID) or (spec.run_id if spec.run_id is not None else ""))
        node_id = str(metadata.get(NODE_ID) or "")
        profile_id = str(spec.environment_profile_id) if spec.environment_profile_id is not None else ""
        pending = spec.pending_workspace_selection
        org_id = pending.org_id if pending is not None and pending.org_id is not None else str(spec.organisation_id)
        session_factory = pending.session_factory if pending is not None else None
        selected = await _resolve_workspace_selection(
            pending,
            org_id=org_id,
            session_factory=session_factory,
            run_id=run_id,
            node_id=node_id,
            profile_id=profile_id,
        )
        host_workspace_path = (spec.host_workspace_path or "").strip()
        host_workspace_read_only = spec.host_workspace_read_only
        if selected is not None:
            host_workspace_path = selected.path
            host_workspace_read_only = selected.read_only
        try:
            workspace_dir, host_backed = _resolve_workspace_directory(
                spec,
                selected,
                host_workspace_path,
                host_workspace_read_only,
            )
            ref = str(uuid.uuid4())
            config = _config_from_spec(spec)
            await self._clone_repo_if_requested(spec, workspace_dir, config, host_backed=host_backed)
            self._workspaces[ref] = workspace_dir
            self._configs[ref] = config
            if host_backed:
                self._host_workspaces.add(ref)
        except Exception:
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
                raise LocalWorkspaceProvisioningError(f"git clone of {repo_url!r} into the local workspace failed (exit {clone_result.exit_code})" + (f": {detail}" if detail else ""))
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
        abort, finished = self._register_active_run(provider_ref)
        try:
            return await self._run_in_sandbox(
                workspace_dir,
                command,
                config=self._configs.get(provider_ref, _WorkspaceSandboxConfig()),
                cmd_timeout=cmd_timeout,
                abort_event=abort,
            )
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

        async def _kill() -> None:
            """Abort the streaming command and wait for its process tree to exit."""
            abort.set()
            await finished.wait()

        process = ExecProcess(self._drain(channels), _kill)

        async def _run() -> None:
            try:
                result = await self._run_in_sandbox(workspace_dir, command, config=config, cmd_timeout=cmd_timeout, abort_event=abort)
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

        task = asyncio.create_task(_run())
        self._exec_tasks.add(task)
        task.add_done_callback(self._exec_tasks.discard)
        return process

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
        """Stop any live command for the workspace, then remove its temp dir.

        A workspace backed by an allowlisted host folder is detached
        only — its directory is NEVER deleted (the folder belongs to the host
        operator, not the sandbox). Ephemeral mkdtemp workspaces are removed.

        State is only forgotten after the wait succeeds: on timeout the
        registration (workspace path, config and active runs) is kept intact so
        a retry or ``close()`` can still find and remove the temp directory.
        """
        workspace_dir = self._workspaces.get(provider_ref)
        if workspace_dir is None:
            self._configs.pop(provider_ref, None)
            self._active_runs.pop(provider_ref, None)
            self._host_workspaces.discard(provider_ref)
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
        self._workspaces.pop(provider_ref, None)
        self._configs.pop(provider_ref, None)
        self._active_runs.pop(provider_ref, None)
        self._host_workspaces.discard(provider_ref)
        if host_backed:
            _log.info("Local workspace %s is host-folder backed; detaching without deleting the host folder", provider_ref)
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
                f"The OS-sandboxed local runner cannot enforce {unsupported} on this host. The workspace is read-write and network control is capability-based deny/outbound only. Use Docker or E2B for read-only, selected-allowlist or git-credential-scoped controls."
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
        resolved = _resolve_workspace_path(workspace_dir, path)
        try:
            return await asyncio.to_thread(_read_bytes, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"read_file failed for {path!r}: {exc}") from exc

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path)
        try:
            await asyncio.to_thread(_write_bytes, resolved, data)
        except OSError as exc:
            raise RuntimeProviderError(f"write_file failed for {path!r}: {exc}") from exc

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path)
        try:
            names = await asyncio.to_thread(os.listdir, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"list_files failed for {path!r}: {exc}") from exc
        base = path.rstrip("/") or "/"
        return sorted(f"{base}/{name}" if base != "/" else f"/{name}" for name in names)

    async def get_info(self, provider_ref: str, path: str) -> WorkspaceFileInfo:
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, path)
        try:
            stat = await asyncio.to_thread(os.stat, resolved)
        except OSError as exc:
            raise RuntimeProviderError(f"get_info failed for {path!r}: {exc}") from exc
        import stat as stat_module

        return WorkspaceFileInfo(path=path, size=int(stat.st_size), is_dir=stat_module.S_ISDIR(stat.st_mode))

    async def read_log_tail(self, provider_ref: str, *, max_bytes: int) -> bytes:
        """Return the newest ``max_bytes`` characters of the workspace agent log."""
        workspace_dir = self._require_workspace(provider_ref)
        resolved = _resolve_workspace_path(workspace_dir, "/home/user/agent.log")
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
        """Map container-shaped ``/home/user/...`` env VALUES to host workspace paths."""
        workspace_dir = self._require_workspace(provider_ref)
        mapped: dict[str, str] = {}
        for key, value in env.items():
            if isinstance(value, str) and (value == SANDBOX_HOME or value.startswith(SANDBOX_HOME + "/")):
                mapped[key] = _resolve_workspace_path(workspace_dir, value)
            else:
                mapped[key] = value
        return mapped

    def sandbox_shell_argv(self, provider_ref: str, command: str, *, log_path: str | None = None) -> list[str]:
        """Build the host-shell argv for *command*, optionally redirecting to a log.

        This is the provider half of the node-runner command contract:
        node_runner asks the provider how to wrap the command and where its log
        goes instead of hardcoding ``bash -c`` and a ``/home/user`` redirect.
        The log path (when supplied) is mapped INSIDE the workspace grant,
        ``/home/user`` references in the command are mapped to the workspace,
        and the shell is one the platform actually ships:

        - Windows: the mapped command line is passed directly to
          ``cmd.exe /d /s /c`` (no wrapper file is written anywhere — not in
          the agent-writable workspace, so a pre-seeded reparse point or a
          concurrent command has nothing to redirect or collide with);
        - POSIX: ``bash -c`` when available, else ``/bin/sh -c``.
        """
        platform = self._platform_name()
        workspace_dir = self._require_workspace(provider_ref)
        host_log = _resolve_workspace_path(workspace_dir, log_path) if log_path is not None else None
        mapped_command = _map_logical_paths_in_text(workspace_dir, command, platform=platform)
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
    ) -> ExecResult:
        effective_timeout = cmd_timeout if cmd_timeout is not None else config.timeout_seconds
        policy = SandboxPolicy(
            workspace_dir=workspace_dir,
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
