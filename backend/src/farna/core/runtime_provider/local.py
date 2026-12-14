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

Concurrency is capped by a module-level ``asyncio.Semaphore`` (default 2)
configurable via ``FARNA_CONTROL_MAX_LOCAL_CONCURRENCY``.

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
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from farna.core.runtime_provider import (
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
    ProcessSandbox,
    SandboxExecutorUnavailableError,
    SandboxPolicy,
)

_log = logging.getLogger(__name__)

_DEFAULT_CMD_TIMEOUT = 300

#: The container-shaped ``$HOME`` the node runner writes prompt/input/output
#: under. Mapped onto the host workspace for the file-I/O primitives.
_SANDBOX_HOME = "/home/user"

#: Workspace-metadata keys a caller may use to tune the local sandbox.
_METADATA_ALLOW_NETWORK = "modulo.sandbox.allow_network"
_METADATA_READONLY_PATHS = "modulo.sandbox.readonly_paths"
_METADATA_EXTRA_ENV_PREFIX = "modulo.sandbox.env."


@dataclass(frozen=True)
class _WorkspaceSandboxConfig:
    """Per-workspace sandbox tuning captured at create time."""

    allow_network: bool = False
    readonly_paths: tuple[str, ...] = ()
    extra_env: tuple[tuple[str, str], ...] = ()
    timeout_seconds: int = _DEFAULT_CMD_TIMEOUT


def _spec_allows_network(spec: WorkspaceSpec) -> bool:
    """Resolve whether this workspace may egress (default: deny).

    An explicit ``modulo.sandbox.allow_network`` metadata flag wins; otherwise a
    non-empty, non-deny egress policy (e.g. ``outbound``) is the profile's
    explicit opt-in. ``None`` / ``none`` / ``deny_all`` mean deny.
    """
    metadata = spec.workspace_metadata or {}
    explicit = metadata.get(_METADATA_ALLOW_NETWORK)
    if explicit is not None:
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    egress = (spec.egress_policy or "").strip().lower()
    return bool(egress) and egress not in {"none", "deny_all", "deny"}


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


def _resolve_workspace_path(workspace_dir: str, path: str) -> str:
    """Map a workspace path (container-shaped or relative) onto the host dir.

    ``/home/user/foo`` -> ``<workspace>/foo``; a relative path is joined onto the
    workspace; an existing absolute path outside ``/home/user`` is used as-is.
    """
    normalized = path.replace("\\", "/")
    workspace = Path(workspace_dir)
    if normalized == _SANDBOX_HOME:
        return str(workspace)
    if normalized.startswith(_SANDBOX_HOME + "/"):
        return str(workspace / normalized[len(_SANDBOX_HOME) + 1 :])
    candidate = Path(path)
    if candidate.is_absolute() and candidate.exists():
        return str(candidate)
    return str(workspace / path.lstrip("/\\"))


class LocalRuntimeProvider(RuntimeProvider):
    """Run agent commands under the OS sandbox, with a concurrency cap."""

    provider_id = "local"

    def __init__(self, max_concurrency: int = 2, *, sandbox: ProcessSandbox | None = None) -> None:
        self._max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._workspaces: dict[str, str] = {}
        self._configs: dict[str, _WorkspaceSandboxConfig] = {}
        self._exec_tasks: set[asyncio.Task[None]] = set()
        # Production construction uses the real executor; a test injects a
        # ProcessSandbox with a fake executor_argv (the only test-only seam).
        self._sandbox: ProcessSandbox = sandbox or ProcessSandbox()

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
        """Create a temp directory on the host as the workspace root.

        A first-class ``spec.repo_url`` is cloned into the workspace through the
        sandbox; that single provisioning step is granted network access because
        the operator asked to clone a repository (it is not agent execution).
        """
        try:
            workspace_dir = tempfile.mkdtemp(prefix=f"modulo-workspace-{spec.environment_profile_id}-")
        except OSError as exc:
            raise RuntimeError(f"Failed to create workspace temp directory for profile {spec.environment_profile_id}: {exc}") from exc
        ref = str(uuid.uuid4())
        config = _config_from_spec(spec)

        try:
            repo_url = spec.repo_url
            if repo_url:
                provisioning = replace(config, allow_network=True)
                await self._run_in_sandbox(
                    workspace_dir,
                    ["git", "clone", repo_url, "."],
                    config=provisioning,
                    cmd_timeout=spec.timeout_seconds,
                )
        except (asyncio.CancelledError, Exception):
            await asyncio.to_thread(shutil.rmtree, workspace_dir, ignore_errors=True)
            raise

        self._workspaces[ref] = workspace_dir
        self._configs[ref] = config
        return ref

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
        return await self._run_in_sandbox(
            workspace_dir,
            command,
            config=self._configs.get(provider_ref, _WorkspaceSandboxConfig()),
            cmd_timeout=cmd_timeout,
        )

    async def exec_command_stream(
        self,
        provider_ref: str,
        command: list[str],
        *,
        environment: dict[str, str] | None = None,
    ) -> ExecProcess:
        """Buffered streaming exec through the OS sandbox.

        MXC is a fire-and-forget runner with passthrough stdio; live chunk
        streaming is not exposed here. The contract is satisfied by running to
        completion and yielding the captured stdout/stderr as chunks, then the
        exit code — never a fabricated success.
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
        process = ExecProcess(self._drain(channels), self._noop_kill)

        async def _run() -> None:
            try:
                result = await self._run_in_sandbox(workspace_dir, command, config=config)
            except (SandboxExecutorUnavailableError, RuntimeProviderError) as exc:
                process.error = str(exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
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

        task = asyncio.create_task(_run())
        self._exec_tasks.add(task)
        task.add_done_callback(self._exec_tasks.discard)
        return process

    async def _drain(self, channels: asyncio.Queue[ExecStreamChunk | None]) -> AsyncIterator[ExecStreamChunk]:
        while True:
            item = await channels.get()
            if item is None:
                return
            yield item

    async def _noop_kill(self) -> None:
        return

    async def destroy_workspace(self, provider_ref: str) -> None:
        """Remove the workspace temp directory."""
        workspace_dir = self._workspaces.pop(provider_ref, None)
        self._configs.pop(provider_ref, None)
        if workspace_dir is None:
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
        silent drop: a selective egress allowlist (``selected``), a read-only
        workspace seal, or git-credential scoping.
        """
        if policy.read_only:
            raise ProviderCapabilityUnsupportedError("The OS-sandboxed local runner cannot enforce a read-only workspace seal: the workspace is read-write for the agent. Use Docker or E2B for a read-only rootfs.")
        if policy.egress_allowlist:
            raise ProviderCapabilityUnsupportedError("The OS-sandboxed local runner cannot enforce a selective egress allowlist on this host (capability-based network denial only). Use a network policy of none/outbound, or Docker/Kubernetes for a selected allowlist.")
        if policy.git_credentials:
            raise ProviderCapabilityUnsupportedError("The OS-sandboxed local runner does not scope git credentials per workspace. Use Docker or E2B for git-credential scoping.")
        return None

    async def close(self) -> None:
        for provider_ref in tuple(self._workspaces.keys()):
            try:
                await self.destroy_workspace(provider_ref)
            except asyncio.CancelledError:
                raise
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
    ) -> ExecResult:
        effective_timeout = cmd_timeout if cmd_timeout is not None else config.timeout_seconds
        policy = SandboxPolicy(
            workspace_dir=workspace_dir,
            readonly_paths=config.readonly_paths,
            allow_network=config.allow_network,
            command_timeout_seconds=float(effective_timeout),
            extra_env=config.extra_env,
        )
        container_id = f"modulo-{uuid.uuid4().hex[:16]}"
        async with self._semaphore:
            start = time.monotonic()
            try:
                return await self._sandbox.run(policy, command, container_id=container_id)
            except SandboxExecutorUnavailableError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                _log.exception("LocalRuntimeProvider sandbox exec failed")
                duration = int((time.monotonic() - start) * 1000)
                return ExecResult(exit_code=-1, stdout="", stderr=f"Command execution failed: {type(exc).__name__}: {exc}", duration_ms=duration)


def _read_bytes(path: str) -> bytes:
    return Path(path).read_bytes()


def _write_bytes(path: str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def create_local_provider_from_env(*, sandbox: ProcessSandbox | None = None) -> LocalRuntimeProvider:
    """Build a LocalRuntimeProvider configured from the runtime store / environment."""
    from farna.core.runtime_config.key_bridge import override_or

    raw = override_or("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", os.environ.get("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "2"))
    try:
        max_concurrency = max(1, int(raw))
    except ValueError:
        _log.warning("Invalid FARNA_CONTROL_MAX_LOCAL_CONCURRENCY value '%s', falling back to 2", raw)
        max_concurrency = 2
    return LocalRuntimeProvider(max_concurrency=max_concurrency, sandbox=sandbox)
