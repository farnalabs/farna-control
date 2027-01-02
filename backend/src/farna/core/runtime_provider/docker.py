"""Docker RuntimeProvider — ephemeral containers via aiodocker."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import socket
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import aiodocker

from farna.core.egress_broker import assert_no_provider_credentials_in_container
from farna.core.egress_mediation import (
    EgressMediationMisconfiguredError,
    EgressUnmediatedPathError,
    MediatedEgress,
    assert_container_only_on_mediated_network,
    assert_mediator_available,
    mediated_egress_for_workspace,
)
from farna.core.runtime_provider import (
    WORKSPACE_DIR_PREFIX,
    ExecProcess,
    ExecResult,
    ExecStreamChunk,
    RuntimeProvider,
    RuntimeProviderError,
    WorkspaceSpec,
)
from farna.core.runtime_provider.endpoint_tls import (
    validate_docker_endpoint_tls as _validate_docker_endpoint_tls,
)
from farna.core.runtime_provider.enforcement_sidecar import (
    EnforcementSidecarError,
    assert_digest_pinned_runner_image,
    build_enforcement_sidecar_config,
    sidecar_container_name,
)
from farna.core.runtime_provider.workspace_layout import (
    CONTROL_HOME,
    TMPFS_TMP_PATH,
    WORKSPACE_DIR_ENV,
    WORKSPACE_MOUNT,
    InvalidManagedInputDestError,
    canonicalise_managed_input_dest,
    is_managed_input_root,
)
from farna.core.runtime_provider.workspace_path_mapping import (
    map_logical_paths_in_plain_text,
    map_logical_value,
    mapped_path,
    normalise_logical_path,
    rewrite_logical_references,
    select_logical_root,
)
from farna.core.workspace_labels import CREATED_AT, MACHINE_ID, stamp
from farna.core.workspace_paths import WorkspacePathValidationError, validate_docker_host_workspace_path, validate_host_workspace_path

_log = logging.getLogger(__name__)

_DEFAULT_IMAGE = "python:3.13-slim"
# The container-name prefix is the shared workspace prefix owned by the
# runtime_provider package (one definition for both tiers' workspace naming).
_UUID_TRUNC_LEN = 12
_CLOSE_DESTROY_TIMEOUT_S = 30
# Bound for confirming an already-initiated container removal (AutoRemove
# removes asynchronously once the container stops, so an explicit delete can
# race it with a 409 "removal already in progress").
_REMOVE_CONFIRM_TIMEOUT_S = 10
_REMOVE_CONFIRM_POLL_S = 0.1

# --- Workspace hardening defaults (FAR-590 D4 / ADR 029 config table) ------
# Per-workspace resources: 1.0 CPU / 1 GiB (fixed per ADR 029's committed
# table; per-profile overrides are a separately ticketed future effort).
_DEFAULT_HARDENING_CPU = 1.0
_DEFAULT_HARDENING_MEMORY_MB = 1024
# Read-only rootfs + tmpfs workdir. The bundled runner image's agent HOME
# (config/session/cache dirs) and /tmp are tmpfs-backed with sizing adequate
# for an opencode session (verified by the GA opencode scenario).
_TMPFS_WORKDIR = CONTROL_HOME
_TMPFS_WORKDIR_SIZE = "size=512m,mode=1777"
_TMPFS_WORKDIR_PRIVATE_SIZE = "size=512m,mode=0700,uid=1001,gid=1001"
_TMPFS_WORKDIR_PRIVATE_ROOT_SIZE = "size=512m,mode=0700,uid=0,gid=0"
_TMPFS_TMP_SIZE = "size=128m,mode=1777"
# Container-side mount point for an allowlisted host workspace folder.
# The selected folder is bound here (rw or ro) and ONLY it; /home/user stays a
# writable tmpfs for runner control files (prompt/input/output), so a read-only
# mount still lets the runner operate.
_HOST_WORKSPACE_MOUNT = WORKSPACE_MOUNT
_WORKSPACE_DIR_ENV = WORKSPACE_DIR_ENV
_WORKSPACE_OUTPUT_PATH = f"{WORKSPACE_MOUNT}/output.json"
_CONTROL_OUTPUT_PATH = f"{CONTROL_HOME}/output.json"
_OUTPUT_PREEXISTS_SCRIPT = f"if [ -e {_WORKSPACE_OUTPUT_PATH} ]; then printf 1; fi"
_OUTPUT_HARVEST_SCRIPT = f"if [ -e {_CONTROL_OUTPUT_PATH} ]; then exit 0; fi; if [ -L {_WORKSPACE_OUTPUT_PATH} ]; then exit 0; fi; if [ -f {_WORKSPACE_OUTPUT_PATH} ]; then mv {_WORKSPACE_OUTPUT_PATH} {_CONTROL_OUTPUT_PATH}; fi"
_OUTPUT_HARVEST_TIMEOUT_S = 30
# Dropped capabilities + no-new-privileges (no cap_add is granted).
_CAP_DROP = ["ALL"]
# FAR-1037: explicit confinement profiles.  Every workspace container gets
# an explicit seccomp profile (Docker's built-in default) and AppArmor
# confinement (the host default profile).  These are *assertive* defaults —
# a config that widens them (e.g. seccomp=unconfined) is rejected.
#
# ``seccomp=builtin`` is the daemon sentinel (moby's
# ``config.SeccompProfileDefault``) that selects Docker's built-in default
# profile.  It is NOT a profile name: the daemon JSON-decodes any other
# non-``unconfined`` value as an inline profile, so e.g. ``seccomp=default``
# or ``seccomp=docker/default`` fail at container start with
# "Decoding seccomp profile failed".
_SECURITY_OPT = [
    "no-new-privileges:true",
    "seccomp=builtin",
    "apparmor=docker-default",
]
# FAR-1036: non-root user for EVERY workspace container.  Images that
# genuinely cannot run as an arbitrary uid must set
# ``spec.allow_root_user = True`` — this is logged as a warning.
_RUNNER_USER = "1001:1001"
# Dedicated workspace bridge network default (compose overlay-declared).
_DEFAULT_WORKSPACE_NETWORK = "modulo-runner-workspace"
_EGRESS_ALLOWLIST_KEY = "egress_allowlist"
# Deployment-identity label (reconciler machine scoping, ADR 029): sourced
# from this env var with a hostname fallback — two Farna Control deployments
# sharing one engine must not destroy each other's workspaces.
_DEPLOYMENT_IDENTITY_ENV = "FARNA_CONTROL_RUNNER_MACHINE_ID"
_DEPLOYMENT_IDENTITY_LABEL = MACHINE_ID
_CREATED_AT_LABEL = CREATED_AT
# FAR-2693: the pre-rename keys. Stamped alongside the current ones and read
# as a fallback, so workspaces created before the dual-write release stay
# reclaimable; remove once no live workspace can predate it (see
# farna.core.workspace_labels for the removal condition).
_LEGACY_DEPLOYMENT_IDENTITY_LABEL = "modulo.machine.id"
_LEGACY_WORKSPACE_CREATED_AT_LABEL = "modulo.created_at"


# FAR-1038: remote-endpoint TLS enforcement lives in the neutral
# ``endpoint_tls`` module so both Docker consumers (this provider and the
# orphan reconciler) share ONE enforcement point without the reconciler
# importing this concrete provider module (architecture contract).
def _route_by_channel(channel: Any, data: Any) -> tuple[bytes, bytes]:
    """Route a (channel, data) pair: channel 1 -> stdout, anything else -> stderr."""
    if channel == 1:
        return (bytes(data or b""), b"")
    return (b"", bytes(data or b""))


def _split_two_element_frame(frame: Any) -> tuple[bytes, bytes]:
    """Split a 2-element tuple/list exec frame into (stdout, stderr) byte payloads."""
    first, second = frame
    if isinstance(first, int) and not isinstance(first, bool):
        # aiodocker Message / (fileno, data) shape.
        return _route_by_channel(first, second)
    # Test-double shape (stdout_bytes, stderr_bytes).
    return (first or b"", second or b"")


def _message_frame_channel_and_data(frame: Any) -> tuple[Any, Any]:
    """Extract ``(channel, data)`` from an aiodocker ``Message``-shaped frame.

    Older shapes carried ``channel``; aiodocker 0.27 uses ``stream``.
    """
    channel: Any = getattr(frame, "stream", None)
    if channel is None:
        channel = getattr(frame, "channel", None)
    data: Any = getattr(frame, "data", None)
    if data is None and isinstance(frame, (bytes, bytearray)):
        data = bytes(frame)
    return channel, data


def _split_exec_frame(frame: Any) -> tuple[bytes, bytes]:
    """Split one Docker exec stream frame into (stdout, stderr) byte payloads.

    Handles both frame shapes:
    - aiodocker's ``Message`` (a NamedTuple of ``(stream: int, data: bytes)``
      — 1 = stdout, 2 = stderr); a 2-tuple whose first element is an int.
    - the test-double shape ``(stdout_bytes, stderr_bytes)`` — a 2-tuple of
      byte-ish values (or None).
    """
    if isinstance(frame, (tuple, list)) and len(frame) == 2:
        return _split_two_element_frame(frame)
    channel, data = _message_frame_channel_and_data(frame)
    # Unknown channel/shape is treated as stderr so diagnostic output is
    # never silently dropped.
    return _route_by_channel(channel, data)


async def _open_exec_stream(exec_instance: Any) -> Any:
    """Start an exec in hijacked-stream mode and return its output stream.

    aiodocker 0.27's ``Exec.start(detach=False)`` is a plain method returning
    a :class:`Stream` (NOT awaitable); older aiodockers and AsyncMock test
    doubles return an awaitable. Accept both shapes — awaiting a Stream
    raises ``TypeError: object Stream can't be used in 'await' expression``
    against a real engine.
    """
    started = exec_instance.start(detach=False)
    if inspect.isawaitable(started):
        return await started
    return started


def _stream_error_message(exc: Exception) -> str:
    """Format an engine/proxy stream failure for ``ExecProcess.error`` (D4)."""
    return f"{type(exc).__name__}: {str(exc)[:200]}"


class DockerRuntimeProvider(RuntimeProvider):
    """RuntimeProvider backed by ephemeral Docker containers.

    Each workspace is a Docker container created from the spec's ``image_ref``.
    Containers are kept alive via ``sleep infinity`` and auto-removed when
    stopped.

    The Docker daemon URL is resolved in this order:
    1. ``docker_host`` constructor argument
    2. ``FARNA_CONTROL_DOCKER_HOST`` environment variable
    3. ``DOCKER_HOST`` environment variable
    4. ``None`` (local socket — default)

    FAR-1038: remote (non-local) TCP endpoints require TLS.  Local endpoints
    (unix sockets, loopback TCP) and the shipped compose-internal proxy are
    exempt.
    """

    provider_id = "runner_docker"
    provider_aliases = frozenset({"docker", "local_docker"})

    def __init__(
        self,
        docker_host: str | None = None,
        default_image: str = _DEFAULT_IMAGE,
        create_timeout: int = 120,
        start_timeout: int = 30,
        workspace_network: str = _DEFAULT_WORKSPACE_NETWORK,
    ) -> None:
        self._docker_host = docker_host or os.environ.get("FARNA_CONTROL_DOCKER_HOST") or os.environ.get("DOCKER_HOST")
        if docker_host is None and self._docker_host and self._docker_host.startswith("npipe:"):
            self._docker_host = None
        _validate_docker_endpoint_tls(self._docker_host)
        self._default_image = default_image
        self._create_timeout = create_timeout
        self._start_timeout = start_timeout
        self._workspace_network = workspace_network
        self._client: aiodocker.Docker | None = None
        self._client_lock = asyncio.Lock()
        self._workspaces: dict[str, str] = {}
        self._sidecars: dict[str, str] = {}
        self._host_workspaces: set[str] = set()
        self._workspace_input_roots: dict[str, dict[str, str]] = {}

    # ------------------------------------------------------------------
    # Hub integration
    # ------------------------------------------------------------------

    def supports(self, profile: Any) -> bool:
        """Best-effort auto-detection kept for the deprecated local_docker adapter.

        Deterministic hub resolution (FAR-587) no longer consults supports();
        the deprecated LocalDockerRuntimeProvider adapter still delegates here.
        """
        hint = getattr(profile, "provider_hint", None) or ""
        if hint.lower() == "docker":
            return True
        image_ref = getattr(profile, "image_ref", None) or ""
        return "docker" in image_ref.lower()

    # ------------------------------------------------------------------
    # RuntimeProvider interface
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_memory_mb(raw_memory: Any) -> int:
        """Parse and clamp the spec's ``memory_mb`` limit (D4: 4 MiB floor, 128 GiB ceiling)."""
        try:
            memory_mb = int(raw_memory)
        except (ValueError, TypeError):
            memory_mb = _DEFAULT_HARDENING_MEMORY_MB
        return max(4, min(memory_mb, 131072))

    @staticmethod
    def _build_container_env(labels: dict[str, str] | None) -> list[str]:
        """Map ``spec.labels`` to container Env entries (env-var injection).

        Docker is the ONLY provider consuming spec.labels (FAR-595 contract):
        E2B/Local ignore it — clone inputs ride the first-class
        spec.repo_url / spec.repo_ref fields, which this provider does not
        act on (the bundled runner image handles code sync).
        """
        env = []
        for k, v in (labels or {}).items():
            entry = f"{k}={v}"
            if any(c in entry for c in ("\n", "\r", "\0")):
                _log.warning("Skipping env entry with control characters: %s", k)
            else:
                env.append(entry)
        return env

    def _build_workspace_labels(self, spec: WorkspaceSpec) -> dict[str, str]:
        """Map provider-neutral workspace metadata to container Labels.

        (deployment-identity / org / run correlation, ADR 029). This is
        separate from ``spec.labels`` (Env injection) and from
        ``repo_url``/``repo_ref`` (clone semantics, unused here).

        FAR-1493: reserved identity keys are stamped AFTER applying operator
        metadata and win outright (assignment, not ``setdefault``) — the
        ordering mirror of ``KubernetesRuntimeProvider._build_metadata``
        (FAR-1051). Identity is this provider's OWN fact, never caller input:
        an operator-supplied ``workspace_metadata`` carrying the machine-id
        key (hides the container from this deployment's orphan sweep, which
        filters on it — two deployments sharing one engine would never
        reclaim it) or the creation marker (a backdated or future stamp
        defeats the 5-minute grace window AND the 24-hour max-lifetime
        backstop, or marks the container forever-new) must never re-stamp
        them — the reconciler's leak repair keys on exactly these labels, so
        a shadowed value is a permanent orphan leak. Non-reserved keys
        (``farna-control.run.id`` / ``.org.id`` / ``.node.id``, the egress
        allowlist, anything else the caller carries) still flow through
        unchanged.

        Cross-tier decision (FAR-1493): identity is provider-authoritative on
        EVERY tier that carries an identity surface — Docker stamps the two
        labels above; Kubernetes stamps the provider / creation-marker labels
        plus the provider / machine-id annotations (both assigned after
        metadata). NOTE the tiers disagree on the provider label: the
        Kubernetes tier reserves and stamps it (its list/destroy primitives
        select on it), while this Docker tier has NEVER stamped one and
        nothing on the Docker side reads one — the reconciler's Docker source
        filters on the machine-id + run-id keys only. The reserved set here
        is therefore unchanged (``setdefault`` -> assignment for the two keys
        this provider actually stamps); the discrepancy is reported, not
        silently reconciled. The E2B tier stamps the same identity/creation
        keys into sandbox metadata (its reconciler source enumerates on
        them); Local ignores ``workspace_metadata`` entirely (host-process
        workspaces carry no provider-side carrier), so no shadowing is
        possible there and no change is needed.
        """
        workspace_labels = dict(spec.workspace_metadata or {})
        # Reserved identity labels — applied last, always authoritative
        # (FAR-1493). The deployment-identity label scopes machine-scoped
        # reconciler filters (two deployments sharing one engine never
        # destroy each other's workspaces); the creation marker drives
        # reconciler grace/max-lifetime ages. FAR-2693 dual-write: both the
        # current and the legacy key carry the same value.
        stamp(
            workspace_labels,
            _DEPLOYMENT_IDENTITY_LABEL,
            _LEGACY_DEPLOYMENT_IDENTITY_LABEL,
            self._deployment_identity(),
        )
        stamp(workspace_labels, _CREATED_AT_LABEL, _LEGACY_WORKSPACE_CREATED_AT_LABEL, str(int(time.time())))
        return workspace_labels

    def _resolve_network_mode(self, spec: WorkspaceSpec) -> str:
        """Resolve the container network mode from the spec's egress policy.

        Mediated Docker jobs attach the internal mediated job network, while
        an explicit unmediated or broker-less Docker job attaches the
        dedicated workspace bridge. ``none`` is opt-in per profile; outbound
        permitted jobs use mediation when it applies and the bridge otherwise;
        never the compose/backend network that hosts the Docker endpoint.

        Defense-in-depth (FAR-1020): the network name is validated here
        even though CRUD and dispatch already validate it — a value written
        directly to the DB could bypass those gates.
        """
        from farna.util import validate_workspace_network

        if (spec.egress_policy or "").strip().lower() == "none":
            return "none"
        resolved = spec.workspace_network or self._workspace_network
        # Validate at the provider boundary — fail-closed.
        validate_workspace_network(resolved)
        return resolved

    def _mediated_egress(self, spec: WorkspaceSpec) -> MediatedEgress | None:
        return mediated_egress_for_workspace(
            broker_enabled=spec.egress_broker_enabled,
            egress_policy=spec.egress_policy,
            allowlist_json=(spec.workspace_metadata or {}).get(_EGRESS_ALLOWLIST_KEY),
            workspace_network=spec.workspace_network or self._workspace_network,
            default_workspace_network=_DEFAULT_WORKSPACE_NETWORK,
        )

    async def _verify_mediated_attachment(self, ref: str, container: Any, mediated: MediatedEgress) -> None:
        try:
            inspected = await asyncio.wait_for(container.show(), timeout=self._start_timeout)
            assert_container_only_on_mediated_network(inspected, mediated)
        except (EgressUnmediatedPathError, asyncio.CancelledError):
            await self.destroy_workspace(ref)
            raise
        except Exception as exc:
            await self.destroy_workspace(ref)
            raise EgressUnmediatedPathError("the job container's network could not be verified") from exc

    @staticmethod
    def _docker_bind_source(path: str) -> str:
        """Normalise a host path for a Docker ``HostConfig.Binds`` spec.

        Docker accepts POSIX paths and Windows drive paths; forward slashes
        avoid the ``\\\\`` separator ambiguity in the colon-delimited bind spec
        (Docker Desktop accepts ``C:/Users/...`` on Windows and the Linux daemon
        accepts it unchanged). Platform notes documented in
        docs/operations/runner-workspace-allowlist.md: Docker Desktop file
        sharing must include the folder; WSL2 engines need the ``/mnt/c/...``
        form; SELinux hosts may require an ``:z`` relabel (not applied by
        default because it mutates host labels).
        """
        return path.replace("\\", "/")

    @staticmethod
    def _build_container_config(
        image: str,
        memory_mb: int,
        env: list[str],
        network_mode: str,
        workspace_labels: dict[str, str],
        *,
        allow_root_user: bool = False,
        egress_broker_enabled: bool = False,
        host_workspace_path: str = "",
        host_workspace_read_only: bool = False,
        host_workspace_daemon_mapped: bool = False,
    ) -> dict[str, Any]:
        """Build the container create config (D4 hardening defaults, ADR 029)."""
        private_workdir_tmpfs = _TMPFS_WORKDIR_PRIVATE_ROOT_SIZE if allow_root_user else _TMPFS_WORKDIR_PRIVATE_SIZE
        workdir_tmpfs = private_workdir_tmpfs if host_workspace_path else _TMPFS_WORKDIR_SIZE
        host_config: dict[str, Any] = {
            "AutoRemove": True,
            "Memory": memory_mb * 1024 * 1024,
            # D4 hardening: 1.0 CPU default, read-only rootfs, tmpfs
            # workdir/tmp, dropped caps, no-new-privileges, seccomp, AppArmor.
            "NanoCpus": int(_DEFAULT_HARDENING_CPU * 1_000_000_000),
            "ReadonlyRootfs": True,
            "Tmpfs": {
                _TMPFS_WORKDIR: workdir_tmpfs,
                TMPFS_TMP_PATH: _TMPFS_TMP_SIZE,
            },
            "CapDrop": list(_CAP_DROP),
            "SecurityOpt": list(_SECURITY_OPT),
            "NetworkMode": network_mode,
        }
        if egress_broker_enabled:
            host_config["ExtraHosts"] = ["host.docker.internal:host-gateway"]
        config_env = list(env)
        config: dict[str, Any] = {
            "Image": image,
            "Cmd": ["sleep", "infinity"],
            "Env": config_env,
            "Labels": workspace_labels,
            "HostConfig": host_config,
        }
        if host_workspace_path:
            # Bind-mount ONLY the selected allowlisted host folder.
            # Re-validate at the provider boundary (defence in depth): a path
            # that is not an existing non-root directory is refused closed.
            # A daemon-mapped path (Compose container-to-host default) exists
            # on the Docker host, not in this app process, so only its syntax
            # is checked here and the daemon verifies existence at create.
            try:
                canonical_source = validate_docker_host_workspace_path(host_workspace_path) if host_workspace_daemon_mapped else str(validate_host_workspace_path(host_workspace_path))
            except WorkspacePathValidationError as exc:
                raise RuntimeProviderError(f"Refused host run directory for the Docker runner: {exc.code}") from None
            mode = "ro" if host_workspace_read_only else "rw"
            host_config["Binds"] = [f"{DockerRuntimeProvider._docker_bind_source(canonical_source)}:{_HOST_WORKSPACE_MOUNT}:{mode}"]
            # FAR-3546: the shared host workspace folder is group-writable
            # (setgid group 1001, mode 2770) for the app user and this runner
            # user. umask 0002 makes files this container creates group-writable
            # (0664) so the app user can edit them too; Docker's default 0022
            # would leave them 0644 and app-write fails.
            host_config["Umask"] = 0o0002
            config["WorkingDir"] = _HOST_WORKSPACE_MOUNT
            config_env.append(f"{_WORKSPACE_DIR_ENV}={_HOST_WORKSPACE_MOUNT}")
        # FAR-1036: non-root user at provision for ALL images by default.
        # Only skipped when the profile explicitly opts in to root via
        # ``allow_root_user=True`` (images that genuinely cannot run as an
        # arbitrary uid).
        if not allow_root_user:
            config["User"] = _RUNNER_USER
        return config

    async def _pull_image_best_effort(self, client: aiodocker.Docker, image: str) -> None:
        """Best-effort provision pull: ensure the image exists before create.

        POST /images/create is in the allowlist; a pull failure surfaces on
        container create for unreachable refs.
        """
        try:
            pull = client.images.pull(image)
            if asyncio.iscoroutine(pull):
                await pull
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info("workspace image pull skipped/failed (best-effort): %s", image, exc_info=True)

    async def _ensure_image_best_effort(self, client: aiodocker.Docker, image: str) -> None:
        """Inspect the local image before pulling it, retaining best-effort pull semantics."""
        try:
            inspected = client.images.inspect(image)
            if asyncio.iscoroutine(inspected):
                await inspected
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                _log.info("workspace image missing locally; pull attempted (best-effort): %s", image)
            else:
                _log.info("workspace image inspection failed; pull attempted (best-effort): %s", image, exc_info=True)
            await self._pull_image_best_effort(client, image)
        else:
            _log.info("workspace image found locally; pull skipped: %s", image)

    async def _create_and_start_container(
        self,
        client: aiodocker.Docker,
        config: dict[str, Any],
        container_name: str,
    ) -> Any:
        """Create the workspace container and start it (bounded waits)."""
        container = await asyncio.wait_for(
            client.containers.create(
                config=config,
                name=container_name,
            ),
            timeout=self._create_timeout,
        )
        await asyncio.wait_for(container.start(), timeout=self._start_timeout)
        return container

    async def create_workspace(self, spec: WorkspaceSpec) -> str:
        """Create a hardened Docker container as the workspace.

        The container runs ``sleep infinity`` so it stays alive for
        subsequent ``exec_command`` calls. Auto-removal is enabled.

        Hardening defaults (FAR-590 D4 / ADR 029 — applied at provision):
        non-root user (uid 1001, FAR-1036 default for ALL images unless
        ``spec.allow_root_user`` is set), read-only rootfs + tmpfs workdir/tmp
        with adequate sizing, dropped caps + no-new-privileges + explicit
        seccomp and AppArmor profiles (FAR-1037), 1.0 CPU / 1 GiB resources,
        the internal mediated job network by default (or the dedicated
        workspace bridge for unmediated/broker-less jobs; ``none`` opt-in per
        profile), structured labels from ``spec.workspace_metadata`` + the
        machine deployment-identity label.
        """
        mediated = self._mediated_egress(spec)
        if mediated is not None:
            await assert_mediator_available(mediated)
        client = await self._get_client()
        image = spec.image_ref.strip() if spec.image_ref else self._default_image
        if spec.enforcement_sidecar:
            assert_digest_pinned_runner_image(image)
        ref = uuid.uuid4().hex[:_UUID_TRUNC_LEN]
        memory_mb = self._resolve_memory_mb(spec.resource_limits.get("memory_mb", _DEFAULT_HARDENING_MEMORY_MB))
        container_name = f"{WORKSPACE_DIR_PREFIX}{ref}"

        env = self._build_container_env(spec.labels)
        workspace_labels = self._build_workspace_labels(spec)
        network_mode = self._resolve_network_mode(spec) if mediated is None else mediated.network
        assert_no_provider_credentials_in_container(
            environment=spec.labels,
            configuration={"labels": workspace_labels, "image": image, "network_mode": network_mode},
            secret_values=spec.secret_values,
        )

        # FAR-1036: log when root-user opt-out is used.
        if spec.allow_root_user:
            _log.warning(
                "workspace image %s running as root (allow_root_user=True) — this weakens the security boundary",
                image,
            )

        config = self._build_container_config(
            image,
            memory_mb,
            env,
            network_mode,
            workspace_labels,
            allow_root_user=spec.allow_root_user,
            egress_broker_enabled=spec.egress_broker_enabled and mediated is None,
            host_workspace_path=spec.host_workspace_path,
            host_workspace_read_only=spec.host_workspace_read_only,
            host_workspace_daemon_mapped=spec.host_workspace_daemon_mapped,
        )

        container = await self._launch_workspace_container(client, config, container_name, ref, mediated)
        self._workspaces[ref] = container.id
        if spec.enforcement_sidecar:
            try:
                sidecar_id = await self._create_enforcement_sidecar(
                    client,
                    image=image,
                    job_container_id=container.id,
                    labels=workspace_labels,
                    memory_mb=memory_mb,
                    container_name=container_name,
                )
            except asyncio.CancelledError:
                try:
                    await self._remove_container(client, container, container.id)
                except Exception:
                    _log.warning("Failed to remove job container %s after sidecar cancellation", container.id, exc_info=True)
                self._workspaces.pop(ref, None)
                self._sidecars.pop(ref, None)
                raise
            except EnforcementSidecarError:
                await self._remove_container(client, container, container.id)
                self._workspaces.pop(ref, None)
                raise
            self._sidecars[ref] = sidecar_id
        if spec.host_workspace_path:
            self._host_workspaces.add(ref)
        if mediated is not None:
            await self._verify_mediated_attachment(ref, container, mediated)
        return ref

    async def _launch_workspace_container(self, client: aiodocker.Docker, config: dict[str, Any], container_name: str, ref: str, mediated: MediatedEgress | None) -> Any:
        try:
            await self._ensure_image_best_effort(client, config["Image"])
            return await self._create_and_start_container(client, config, container_name)
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            _log.exception("Failed to reach Docker daemon for workspace %s", ref)
            raise RuntimeError(f"Unable to reach the Docker daemon (is it running?): {exc}") from exc
        except Exception as exc:
            if mediated is not None and self._is_missing_mediated_network_error(exc, mediated.network):
                _log.error(
                    "Mediated network %s is missing for workspace %s - refusing the dispatch",
                    mediated.network,
                    ref,
                )
                raise EgressMediationMisconfiguredError(f"the internal mediated network '{mediated.network}' is missing; create it before dispatching (farna-control doctor checks the mediated network)") from exc
            _log.exception("Failed to create container for workspace %s", ref)
            raise

    @staticmethod
    def _is_missing_mediated_network_error(exc: Exception, network: str) -> bool:
        if not isinstance(exc, aiodocker.exceptions.DockerError) or getattr(exc, "status", None) != 404:
            return False
        message = str(getattr(exc, "message", "") or exc).lower()
        name = re.escape(network.lower())
        return bool(re.search(rf"\bnetwork\b[^\n]*{name}[^\n]*(?:not found|does not exist|no such)", message))

    async def _create_enforcement_sidecar(
        self,
        client: aiodocker.Docker,
        *,
        image: str,
        job_container_id: str,
        labels: dict[str, str],
        memory_mb: int,
        container_name: str,
    ) -> str:
        sidecar_config = build_enforcement_sidecar_config(
            image_ref=image,
            job_container_id=job_container_id,
            labels=labels,
            memory_mb=memory_mb,
            nano_cpus=int(_DEFAULT_HARDENING_CPU * 1_000_000_000),
            user=_RUNNER_USER,
            cap_drop=_CAP_DROP,
            security_opt=_SECURITY_OPT,
            tmpfs={
                _TMPFS_WORKDIR: _TMPFS_WORKDIR_PRIVATE_SIZE,
                TMPFS_TMP_PATH: _TMPFS_TMP_SIZE,
            },
        )
        sidecar_name = sidecar_container_name(container_name)
        sidecar: Any = None
        try:
            sidecar = await asyncio.wait_for(
                client.containers.create(config=sidecar_config, name=sidecar_name),
                timeout=self._create_timeout,
            )
            await asyncio.wait_for(sidecar.start(), timeout=self._start_timeout)
        except asyncio.CancelledError:
            await self._cleanup_failed_sidecar(sidecar)
            raise
        except Exception as exc:
            await self._cleanup_failed_sidecar(sidecar)
            raise EnforcementSidecarError(f"Failed to start enforcement sidecar for workspace container {job_container_id}: {exc}") from exc
        return str(sidecar.id)

    async def _cleanup_failed_sidecar(self, sidecar: Any) -> None:
        if sidecar is None:
            return
        try:
            await sidecar.delete(force=True)
        except Exception:
            _log.warning("Failed to remove partially-created enforcement sidecar", exc_info=True)

    def enforcement_sidecar_id(self, provider_ref: str) -> str | None:
        return self._sidecars.get(provider_ref)

    @staticmethod
    def _deployment_identity() -> str:
        """Machine deployment identity for container labels (reconciler scoping)."""
        return os.environ.get(_DEPLOYMENT_IDENTITY_ENV) or socket.gethostname()

    async def exec_command(
        self,
        provider_ref: str,
        command: list[str],
        *,
        cmd_timeout: int | None = None,
    ) -> ExecResult:
        """Run a command inside the workspace container."""
        host_backed = provider_ref in self._host_workspaces
        preexisting_output = await self._workspace_output_preexists(provider_ref) if host_backed else False
        result = await self._run_container_command(provider_ref, command, cmd_timeout=cmd_timeout)
        if host_backed:
            await self._harvest_workspace_output(provider_ref, preexisting_output)
        return result

    async def _run_container_command(
        self,
        provider_ref: str,
        command: list[str],
        *,
        cmd_timeout: int | None = None,
    ) -> ExecResult:
        container_id = self._get_container_id(provider_ref)
        client = await self._get_client()
        container = await client.containers.get(container_id)
        exec_instance = await container.exec(cmd=command)

        start = time.monotonic()
        try:
            stdout_bytes, stderr_bytes, exit_code = await self._run_exec_with_timeout(exec_instance, cmd_timeout)
        except TimeoutError:
            duration = int((time.monotonic() - start) * 1000)
            _log.warning("exec_command timed out for container %s", container_id)
            return ExecResult(
                exit_code=-1,
                stdout="",
                stderr="Command timed out",
                duration_ms=duration,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("exec_command failed for container %s", container_id)
            raise

        duration = int((time.monotonic() - start) * 1000)
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr_bytes.decode("utf-8", errors="replace"),
            duration_ms=duration,
        )

    async def _run_file_io_command(self, provider_ref: str, command: list[str], *, cmd_timeout: int) -> ExecResult:
        return await self._run_container_command(provider_ref, command, cmd_timeout=cmd_timeout)

    async def _workspace_output_preexists(self, provider_ref: str) -> bool:
        try:
            result = await self._run_container_command(provider_ref, ["sh", "-c", _OUTPUT_PREEXISTS_SCRIPT], cmd_timeout=_OUTPUT_HARVEST_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("docker.host_workspace_output_preexist_check_failed", exc_info=True)
            return True
        if result.exit_code != 0:
            _log.warning("docker.host_workspace_output_preexist_check_failed exit=%s", result.exit_code)
            return True
        return result.stdout.strip() == "1"

    async def _harvest_workspace_output(self, provider_ref: str, preexisting_output: bool) -> None:
        if preexisting_output:
            return
        try:
            result = await self._run_container_command(provider_ref, ["sh", "-c", _OUTPUT_HARVEST_SCRIPT], cmd_timeout=_OUTPUT_HARVEST_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("docker.host_workspace_output_harvest_failed", exc_info=True)
            return
        if result.exit_code != 0:
            _log.warning("docker.host_workspace_output_harvest_failed exit=%s stderr=%s", result.exit_code, (result.stderr or "")[:200])

    async def _run_exec_with_timeout(
        self,
        exec_instance: Any,
        cmd_timeout: int | None,
    ) -> tuple[bytes, bytes, int]:
        """Collect exec output, applying an optional asyncio timeout."""
        if cmd_timeout is not None:
            return await asyncio.wait_for(self._collect_exec_output(exec_instance), timeout=cmd_timeout)
        return await self._collect_exec_output(exec_instance)

    async def _collect_exec_output(self, exec_instance: Any) -> tuple[bytes, bytes, int]:
        """Stream stdout/stderr from an exec instance and return decoded output."""
        stream: Any = await _open_exec_stream(exec_instance)
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        try:
            while True:
                frame = await stream.read_out()
                if frame is None:
                    break
                out, err = _split_exec_frame(frame)
                if out:
                    stdout_chunks.append(out)
                if err:
                    stderr_chunks.append(err)
            info = await exec_instance.inspect()
        finally:
            # The hijacked exec stream holds an open response/connection; the
            # engine never releases it for us. Closing it here is what keeps a
            # completed ``exec_command`` from leaking an aiodocker Stream (the
            # ``Unclosed ExecStream`` ResourceWarning the unraisable-warning
            # gate escalates to an error).
            await self._close_stream(stream)
        raw_exit = info.get("ExitCode")
        exit_code = int(raw_exit) if raw_exit is not None else -1
        return b"".join(stdout_chunks), b"".join(stderr_chunks), exit_code

    @staticmethod
    def _decoded_frame_chunks(frame: Any) -> list[tuple[str, str]]:
        """Decode one exec frame into ("stdout"|"stderr", text) chunks."""
        out, err = _split_exec_frame(frame)
        chunks: list[tuple[str, str]] = []
        if out:
            chunks.append(("stdout", out.decode("utf-8", errors="replace")))
        if err:
            chunks.append(("stderr", err.decode("utf-8", errors="replace")))
        return chunks

    async def _read_stream_frames(
        self,
        stream: Any,
        process: ExecProcess,
    ) -> AsyncIterator[tuple[str, str]]:
        """Read exec frames until the stream ends, yielding decoded chunks.

        An engine/proxy death mid-exec sets ``process.error`` (a stream
        ERROR, never a silent end with a fabricated success code) and ends
        the stream.
        """
        while True:
            try:
                frame = await stream.read_out()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                process.error = _stream_error_message(exc)
                return
            if frame is None:
                return
            for chunk in self._decoded_frame_chunks(frame):
                yield chunk

    async def _inspect_exit_code(self, exec_instance: Any, process: ExecProcess) -> int | None:
        """Inspect the exec after a healthy stream end and extract its exit code.

        The engine/proxy can also die between the stream end and the inspect
        (e.g. an engine kill right at completion) — the same stream-ERROR
        contract applies. A container/engine kill mid-exec can report
        ExitCode=None — the exec has NO inspectable exit code, which the
        dispatch layer classifies as retryable (never a fabricated success).
        """
        try:
            info = await exec_instance.inspect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            process.error = _stream_error_message(exc)
            return None
        raw_exit = info.get("ExitCode")
        return int(raw_exit) if raw_exit is not None else None

    async def _close_stream(self, stream: Any) -> None:
        """Close the exec output stream best-effort.

        aiodocker 0.27's Stream.close() is sync; older shapes may return an
        awaitable — accept both.
        """
        try:
            closed = stream.close()
            if inspect.isawaitable(closed):
                await closed
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info("workspace exec stream close failed (best-effort)", exc_info=True)

    async def exec_command_stream(
        self,
        provider_ref: str,
        command: list[str],
        *,
        environment: dict[str, str] | None = None,
    ) -> ExecProcess:
        """Stream exec output as async chunks with a kill handle (D4 primitive).

        Docker implementation of the ABC streaming primitive: an exec created
        + started in hijacked-stream mode (phase-0 spike-verified through the
        filtered socket proxy), emitting decoded :class:`ExecStreamChunk`
        values. When the stream ends naturally the exec is inspected and
        ``process.exit_code`` is populated. An engine/proxy drop mid-stream
        surfaces as a stream ERROR (never a fabricated silent end with a
        zero exit code) — the dispatch layer routes that to a retryable
        failure.
        """
        host_backed = provider_ref in self._host_workspaces
        preexisting_output = await self._workspace_output_preexists(provider_ref) if host_backed else False
        container_id = self._get_container_id(provider_ref)
        client = await self._get_client()
        container = await client.containers.get(container_id)
        exec_instance: Any = await container.exec(cmd=command, environment=environment or None)
        stream: Any = await _open_exec_stream(exec_instance)

        process = ExecProcess(chunks=None, kill=None)  # type: ignore[arg-type]

        async def _chunks() -> AsyncIterator[ExecStreamChunk]:
            exit_code: int | None = None
            stream_finished = False
            try:
                async for stream_name, data in self._read_stream_frames(stream, process):
                    yield ExecStreamChunk(stream=stream_name, data=data)
                stream_finished = True
                # Only a healthy stream end inspects the exec; a stream
                # ERROR must never be followed by an exit-code fabrication.
                if process.error is None:
                    exit_code = await self._inspect_exit_code(exec_instance, process)
            finally:
                process.exit_code = exit_code
                try:
                    if host_backed and stream_finished and process.error is None:
                        await self._harvest_workspace_output(provider_ref, preexisting_output)
                finally:
                    process.done.set()
                    await self._close_stream(stream)

        process.chunks = _chunks()

        async def _kill() -> None:
            await self._close_stream(stream)

        process._kill = _kill
        return process

    def _workspace_input_roots_for(self, provider_ref: str) -> tuple[tuple[str, str], ...]:
        if provider_ref not in self._host_workspaces:
            return ()
        return tuple((logical_root, target_root) for logical_root, target_root in self._workspace_input_roots.get(provider_ref, {}).items() if is_managed_input_root(logical_root))

    def _host_mapping_roots(self, provider_ref: str) -> tuple[tuple[str, str], ...]:
        if provider_ref not in self._host_workspaces:
            return ()
        return ((CONTROL_HOME, CONTROL_HOME), *self._workspace_input_roots_for(provider_ref))

    def map_workspace_input_dest(self, provider_ref: str, dest: str) -> str:
        self._get_container_id(provider_ref)
        try:
            canonical = canonicalise_managed_input_dest(dest)
        except InvalidManagedInputDestError as exc:
            raise RuntimeProviderError(f"Managed workspace input destination {dest!r} is not a safe run directory subdirectory: {exc.detail}") from None
        if provider_ref not in self._host_workspaces:
            return canonical
        relative = canonical[len(CONTROL_HOME) + 1 :]
        target = f"{WORKSPACE_MOUNT}/{relative}"
        self._workspace_input_roots.setdefault(provider_ref, {})[canonical] = target
        return target

    def map_agent_text(self, provider_ref: str, text: str) -> str:
        roots = self._host_mapping_roots(provider_ref)
        if not roots:
            return text
        return map_logical_paths_in_plain_text(text, roots, "linux")

    def map_agent_command(self, provider_ref: str, text: str) -> str:
        roots = self._host_mapping_roots(provider_ref)
        if not roots:
            return text
        return rewrite_logical_references(text, roots, "linux")

    def map_agent_path(self, provider_ref: str, path: str) -> str:
        roots = self._host_mapping_roots(provider_ref)
        if not roots:
            return path
        normalized = normalise_logical_path(path)
        matched = select_logical_root(normalized, roots)
        if matched is None:
            return path
        logical_root, target_root = matched
        return mapped_path(target_root, normalized[len(logical_root) :], "linux")

    def map_sandbox_env(self, provider_ref: str, env: dict[str, str]) -> dict[str, str]:
        roots = self._host_mapping_roots(provider_ref)
        if not roots:
            return dict(env)
        mapped: dict[str, str] = {}
        for key, value in env.items():
            if isinstance(value, str):
                target = map_logical_value(value, roots, "linux")
                mapped[key] = target if target is not None else value
            else:
                mapped[key] = value
        return mapped

    async def destroy_workspace(self, provider_ref: str) -> None:
        """Stop and remove the workspace container.

        ``AutoRemove`` only removes the container asynchronously once it has
        stopped, so a bare ``stop()`` can leave a stopped container behind
        (name churn, disk, and a later ``create_workspace`` racing the
        leftover name). The explicit forced delete makes the removal
        synchronous and also catches containers the daemon did not
        auto-remove.

        Best-effort: if the container is already gone (e.g. due to
        ``AutoRemove``) the error is logged and swallowed.
        """
        self._host_workspaces.discard(provider_ref)
        self._workspace_input_roots.pop(provider_ref, None)
        sidecar_id = self.enforcement_sidecar_id(provider_ref)
        if sidecar_id is not None:
            self._sidecars.pop(provider_ref, None)
            await self._destroy_tracked_container(sidecar_id, label="enforcement sidecar")
        container_id = self._workspaces.pop(provider_ref, None)
        if container_id is None:
            return
        await self._destroy_tracked_container(container_id, label="container")

    async def _destroy_tracked_container(self, container_id: str, *, label: str) -> None:
        try:
            client = await self._get_client()
            container = await client.containers.get(container_id)
        except asyncio.CancelledError:
            raise
        except aiodocker.exceptions.DockerError as exc:
            status = getattr(exc, "status", None)
            if status == 404:
                _log.warning("%s %s already removed", label.capitalize(), container_id)
            else:
                _log.warning("Failed to resolve %s %s (status %s)", label, container_id, status)
            return
        except Exception:
            _log.exception("Failed to destroy %s %s", label, container_id)
            return
        try:
            await container.stop()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("Failed to stop %s %s; deleting it anyway", label, container_id, exc_info=True)
        await self._remove_container(client, container, container_id)

    async def _remove_container(self, client: aiodocker.Docker, container: Any, container_id: str) -> None:
        """Force-delete *container* and confirm the daemon finished removing it.

        ``AutoRemove`` removes the container asynchronously as soon as it
        stops, so the explicit delete can lose the race: the daemon answers
        409 "removal ... already in progress" (or 404 when the removal already
        finished). Confirm the removal instead of reporting success while the
        container is still on disk.
        """
        try:
            await container.delete(force=True)
            return
        except asyncio.CancelledError:
            raise
        except aiodocker.exceptions.DockerError as exc:
            status = getattr(exc, "status", None)
            if status in (404, 409):
                _log.warning(
                    "Container %s removal already handled by the daemon (status %s)",
                    container_id,
                    status,
                )
            else:
                _log.warning(
                    "Failed to delete container %s (status %s); confirming removal",
                    container_id,
                    status,
                )
        except Exception:
            _log.exception("Failed to remove container %s", container_id)

        if not await self._await_container_removed(client, container_id):
            _log.warning("Container %s still present after destroy", container_id)

    async def _await_container_removed(self, client: aiodocker.Docker, container_id: str) -> bool:
        """Poll until *container_id* is gone (bounded). Returns ``True`` when gone."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _REMOVE_CONFIRM_TIMEOUT_S
        while True:
            try:
                await client.containers.get(container_id)
            except asyncio.CancelledError:
                raise
            except aiodocker.exceptions.DockerError as exc:
                if getattr(exc, "status", None) == 404:
                    return True
                _log.warning(
                    "Failed to confirm removal of container %s (status %s)",
                    container_id,
                    getattr(exc, "status", "?"),
                )
                return False
            except Exception:
                _log.exception("Failed to confirm removal of container %s", container_id)
                return False
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_REMOVE_CONFIRM_POLL_S)

    async def get_workspace_status(self, provider_ref: str) -> str:
        """Return the current container status."""
        container_id = self._workspaces.get(provider_ref)
        if container_id is None:
            return "terminated"
        try:
            client = await self._get_client()
            container = await client.containers.get(container_id)
            info = await container.show()
            status: str = info.get("State", {}).get("Status", "unknown")
            return status
        except aiodocker.exceptions.DockerError:
            return "terminated"
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to get status for container %s", container_id)
            return "unknown"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _get_client(self) -> aiodocker.Docker:
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = aiodocker.Docker(url=self._docker_host)
        return self._client

    def _get_container_id(self, provider_ref: str) -> str:
        container_id = self._workspaces.get(provider_ref)
        if container_id is None:
            raise ValueError(f"Unknown workspace: {provider_ref}")
        return container_id

    async def close(self) -> None:
        """Close the underlying Docker client connection and clean up workspaces.

        Each destroy is bounded by :meth:`asyncio.wait_for` (30s per workspace)
        so a hung Docker daemon cannot stall teardown forever; on timeout the
        workspace reference is force-dropped and teardown continues.
        """
        for provider_ref in tuple(self._workspaces):
            try:
                await asyncio.wait_for(
                    self.destroy_workspace(provider_ref),
                    timeout=_CLOSE_DESTROY_TIMEOUT_S,
                )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                # destroy_workspace already popped the reference before its
                # first await; a timeout mid-teardown means the id is now
                # untracked (by design) - log and continue.
                _log.warning(
                    "Timed out destroying workspace %s during close(); force-dropping it",
                    provider_ref,
                )
            except Exception:
                _log.exception("Failed to destroy workspace %s during close()", provider_ref)
        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.close(), timeout=_CLOSE_DESTROY_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                _log.warning("Timed out closing Docker client during close(); force-dropping it")
                self._client = None
            except Exception:
                _log.exception("Failed to close Docker client during close()")
                self._client = None
            else:
                self._client = None
