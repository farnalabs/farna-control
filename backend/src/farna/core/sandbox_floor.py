"""Out-of-process sandbox enforcement floor contract (FLOOR-02).

The six-property out-of-process sandbox floor target for a governed run is:

- ``immutable_image`` - the container image is pinned by digest and resolves to
  the pinned image id;
- ``read_only_policy`` - the root filesystem is read-only and the baked
  control-plane policy bundle is mounted read-only with the pinned digest;
- ``non_root_execution`` - the process executes as uid/gid 1001:1001;
- ``no_ambient_provider_credentials`` - no provider credential or forbidden
  secret appears in the container environment;
- ``mediated_egress`` - the job container and the enforcement sidecar share
  only the internal per-run network and a direct external egress attempt
  against a reachable peer is blocked;
- ``restricted_mounts`` - the only host-backed mount is the single read-only
  policy bundle file and tmpfs is limited to the fixed ``/tmp`` and
  ``/home/user`` workdirs (no Docker socket, no host root).

This module owns the closed six-property vocabulary, the per-run job container
and enforcement sidecar specs, start-time refusal of a violating spec, and the
live inspection that maps Docker inspect snapshots plus in-container probe
outputs to met/missing results. A missing property fails closed with the named
``sandbox.floor_violation`` error. The per-run sandbox dispatch wiring that runs
a governed run through this module is not built yet and lands with the EXEC-04
sandbox dispatch work; no governed-run dispatch calls the module today.

Scope limit: the claim is limited to these six properties on the job container
and the enforcement sidecar and is not a claim about host compromise or escape.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from farna.core.container_paths import CONTAINER_TMP
from farna.core.egress_broker import inspect_container_for_provider_credentials
from farna.policy_bundle_pin import CONTROL_PLANE_POLICY_BUNDLE_DIGEST

_log = logging.getLogger(__name__)

SANDBOX_FLOOR_ERROR_CODE: Final[str] = "sandbox.floor_violation"
SANDBOX_FLOOR_SCOPE_LIMIT: Final[str] = (
    "The enforced floor claim is limited to these six out-of-process sandbox properties (immutable image, read-only policy, non-root execution, no ambient provider credentials, mediated egress and restricted mounts) and is not a claim about host compromise or escape."
)

ROLE_JOB: Final[str] = "job"
ROLE_SIDECAR: Final[str] = "sidecar"

SANDBOX_FLOOR_NON_ROOT_USER: Final[str] = "1001:1001"
SANDBOX_FLOOR_NON_ROOT_UID: Final[int] = 1001
SANDBOX_FLOOR_NON_ROOT_GID: Final[int] = 1001
SANDBOX_FLOOR_POLICY_BUNDLE_PATH: Final[str] = "/etc/farna/policy/policy-bundle.json"
#: Raw SHA-256 of ``BAKED_CONTROL_PLANE_POLICY_BUNDLE``; the pin digest is the
#: canonical JSON digest recorded on policy decisions and in the snapshot.
SANDBOX_FLOOR_POLICY_BUNDLE_SHA256: Final[str] = "2ec97e6432e8d66b246d5e2f4a2854c5af071dee4f7a153c95c8f2c9dcdf002f"

_DIGEST_PINNED_IMAGE_RE: Final[re.Pattern[str]] = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_SHA256_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_FLOOR_LABEL_KEY: Final[str] = "farna.sandbox.floor"
_ROLE_LABEL_KEY: Final[str] = "farna.sandbox.role"
_FLOOR_LABEL_VALUE: Final[str] = "enforced"
_DOCKER_SOCKET_FRAGMENT: Final[str] = "docker.sock"
_TMPFS_WORKDIR: Final[str] = "/home/user"
#: The only tmpfs destinations a floor container may declare. The fixed
#: workdirs are the container-side scratch space; any other tmpfs destination is
#: a restricted-mounts violation.
SANDBOX_FLOOR_TMPFS_DESTINATIONS: Final[frozenset[str]] = frozenset({CONTAINER_TMP, _TMPFS_WORKDIR})
_EGRESS_ALLOWED_TOKEN: Final[str] = "EGRESS_ALLOWED"
_EGRESS_BLOCKED_TOKEN: Final[str] = "EGRESS_BLOCKED"


class SandboxFloorProperty(StrEnum):
    """The closed six-property out-of-process sandbox floor vocabulary."""

    IMMUTABLE_IMAGE = "immutable_image"
    READ_ONLY_POLICY = "read_only_policy"
    NON_ROOT_EXECUTION = "non_root_execution"
    NO_AMBIENT_PROVIDER_CREDENTIALS = "no_ambient_provider_credentials"
    MEDIATED_EGRESS = "mediated_egress"
    RESTRICTED_MOUNTS = "restricted_mounts"


SANDBOX_FLOOR_PROPERTIES: Final[tuple[str, ...]] = (
    SandboxFloorProperty.IMMUTABLE_IMAGE.value,
    SandboxFloorProperty.READ_ONLY_POLICY.value,
    SandboxFloorProperty.NON_ROOT_EXECUTION.value,
    SandboxFloorProperty.NO_AMBIENT_PROVIDER_CREDENTIALS.value,
    SandboxFloorProperty.MEDIATED_EGRESS.value,
    SandboxFloorProperty.RESTRICTED_MOUNTS.value,
)


class SandboxFloorViolation(RuntimeError):  # noqa: N818 - named error contract for the sandbox floor
    """A sandbox floor property is missing or violated; the floor fails closed."""

    error_code = SANDBOX_FLOOR_ERROR_CODE

    def __init__(self, missing_property: SandboxFloorProperty | str, detail: str, role: str) -> None:
        self.missing_property = str(missing_property)
        self.detail = detail
        self.role = role
        super().__init__(f"sandbox floor property {self.missing_property} is missing on the {role} container: {detail}.")


# ---------------------------------------------------------------------------
# Specs and start-time enforcement
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FloorMount:
    """One container mount declared by a floor spec."""

    destination: str
    source: str
    read_only: bool = True
    mount_type: str = "bind"


@dataclass(frozen=True)
class FloorNetworkSpec:
    """The per-run internal-only network shared by the job and sidecar."""

    name: str
    internal: bool = True


@dataclass(frozen=True)
class ContainerFloorSpec:
    """The floor contract for one container (the job container or the sidecar)."""

    role: str
    image_ref: str
    image_digest: str
    network_name: str
    policy_bundle_host_path: str
    policy_bundle_path: str = SANDBOX_FLOOR_POLICY_BUNDLE_PATH
    policy_bundle_digest: str = CONTROL_PLANE_POLICY_BUNDLE_DIGEST
    policy_bundle_sha256: str = SANDBOX_FLOOR_POLICY_BUNDLE_SHA256
    user: str = SANDBOX_FLOOR_NON_ROOT_USER
    read_only_rootfs: bool = True
    allow_root_user: bool = False
    mounts: tuple[FloorMount, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    tmpfs: Mapping[str, str] = field(default_factory=dict)
    forbidden_secret_values: tuple[str, ...] = ()
    memory_mb: int = 256
    nano_cpus: int = 1_000_000_000

    def create_config(self) -> dict[str, Any]:
        """Build the Docker create config the floor launcher submits."""
        labels = {
            _FLOOR_LABEL_KEY: _FLOOR_LABEL_VALUE,
            _ROLE_LABEL_KEY: self.role,
        }
        env = [f"{key}={value}" for key, value in sorted(self.environment.items())]
        binds = [f"{mount.source}:{mount.destination}:{'ro' if mount.read_only else 'rw'}" for mount in self.mounts]
        host_config: dict[str, Any] = {
            "AutoRemove": True,
            "Memory": self.memory_mb * 1024 * 1024,
            "NanoCpus": self.nano_cpus,
            "ReadonlyRootfs": self.read_only_rootfs,
            "Tmpfs": dict(self.tmpfs),
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true", "seccomp=builtin", "apparmor=docker-default"],
            "NetworkMode": self.network_name,
            "Binds": binds,
        }
        return {
            "Image": self.image_ref,
            "Entrypoint": ["sleep"],
            "Cmd": ["infinity"],
            "Env": env,
            "Labels": labels,
            "User": self.user,
            "WorkingDir": "/home/user",
            "HostConfig": host_config,
        }


@dataclass(frozen=True)
class SandboxFloorSpec:
    """The per-run floor specification: internal network, job container and sidecar."""

    network: FloorNetworkSpec
    job: ContainerFloorSpec
    sidecar: ContainerFloorSpec


def _default_tmpfs() -> dict[str, str]:
    return {
        CONTAINER_TMP: "size=32m,mode=1777",
        _TMPFS_WORKDIR: "size=32m,mode=0700,uid=1001,gid=1001",
    }


def _build_container_floor_spec(
    role: str,
    *,
    image_ref: str,
    image_digest: str,
    network_name: str,
    policy_bundle_host_path: str,
    environment: Mapping[str, str] | None = None,
    forbidden_secret_values: Sequence[str] = (),
) -> ContainerFloorSpec:
    mount = FloorMount(
        destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
        source=policy_bundle_host_path,
        read_only=True,
        mount_type="bind",
    )
    return ContainerFloorSpec(
        role=role,
        image_ref=image_ref,
        image_digest=image_digest,
        network_name=network_name,
        policy_bundle_host_path=policy_bundle_host_path,
        policy_bundle_path=SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
        policy_bundle_digest=CONTROL_PLANE_POLICY_BUNDLE_DIGEST,
        policy_bundle_sha256=SANDBOX_FLOOR_POLICY_BUNDLE_SHA256,
        mounts=(mount,),
        environment=dict(environment) if environment is not None else {},
        tmpfs=_default_tmpfs(),
        forbidden_secret_values=tuple(forbidden_secret_values),
    )


def build_job_container_spec(
    *,
    image_ref: str,
    image_digest: str,
    network_name: str,
    policy_bundle_host_path: str,
    environment: Mapping[str, str] | None = None,
    forbidden_secret_values: Sequence[str] = (),
) -> ContainerFloorSpec:
    """Build a floor-compliant per-run job container spec."""
    return _build_container_floor_spec(
        ROLE_JOB,
        image_ref=image_ref,
        image_digest=image_digest,
        network_name=network_name,
        policy_bundle_host_path=policy_bundle_host_path,
        environment=environment,
        forbidden_secret_values=forbidden_secret_values,
    )


def build_enforcement_sidecar_spec(
    *,
    image_ref: str,
    image_digest: str,
    network_name: str,
    policy_bundle_host_path: str,
    environment: Mapping[str, str] | None = None,
    forbidden_secret_values: Sequence[str] = (),
) -> ContainerFloorSpec:
    """Build a floor-compliant enforcement sidecar spec paired with the job container."""
    return _build_container_floor_spec(
        ROLE_SIDECAR,
        image_ref=image_ref,
        image_digest=image_digest,
        network_name=network_name,
        policy_bundle_host_path=policy_bundle_host_path,
        environment=environment,
        forbidden_secret_values=forbidden_secret_values,
    )


def build_sandbox_floor_spec(
    *,
    network_name: str,
    image_ref: str,
    image_digest: str,
    policy_bundle_host_path: str,
    job_environment: Mapping[str, str] | None = None,
    sidecar_environment: Mapping[str, str] | None = None,
    forbidden_secret_values: Sequence[str] = (),
) -> SandboxFloorSpec:
    """Build the paired job-container + sidecar floor spec on one internal network."""
    return SandboxFloorSpec(
        network=FloorNetworkSpec(name=network_name, internal=True),
        job=build_job_container_spec(
            image_ref=image_ref,
            image_digest=image_digest,
            network_name=network_name,
            policy_bundle_host_path=policy_bundle_host_path,
            environment=job_environment,
            forbidden_secret_values=forbidden_secret_values,
        ),
        sidecar=build_enforcement_sidecar_spec(
            image_ref=image_ref,
            image_digest=image_digest,
            network_name=network_name,
            policy_bundle_host_path=policy_bundle_host_path,
            environment=sidecar_environment,
            forbidden_secret_values=forbidden_secret_values,
        ),
    )


def _is_digest_pinned_image_reference(value: object) -> bool:
    return isinstance(value, str) and _DIGEST_PINNED_IMAGE_RE.fullmatch(value) is not None


def _is_sha256_digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256_DIGEST_RE.fullmatch(value) is not None


def _policy_bundle_mount(spec: ContainerFloorSpec) -> FloorMount | None:
    for mount in spec.mounts:
        if mount.destination == spec.policy_bundle_path:
            return mount
    return None


def _immutable_image_violation(spec: ContainerFloorSpec) -> str | None:
    if not _is_digest_pinned_image_reference(spec.image_ref):
        return f"image reference {spec.image_ref!r} is not pinned by digest"
    if not _is_sha256_digest(spec.image_digest):
        return f"image digest {spec.image_digest!r} is not a sha256 digest"
    return None


def _read_only_policy_violation(spec: ContainerFloorSpec) -> str | None:
    if not spec.read_only_rootfs:
        return "root filesystem is not read-only"
    if spec.policy_bundle_digest != CONTROL_PLANE_POLICY_BUNDLE_DIGEST:
        return "policy bundle digest is not the pinned baked control-plane bundle"
    if spec.policy_bundle_sha256 != SANDBOX_FLOOR_POLICY_BUNDLE_SHA256:
        return "policy bundle checksum is not the pinned baked control-plane bundle"
    mount = _policy_bundle_mount(spec)
    if mount is None:
        return "policy bundle is not mounted"
    if not mount.read_only:
        return "policy bundle mount is not read-only"
    return None


def _non_root_execution_violation(spec: ContainerFloorSpec) -> str | None:
    if spec.allow_root_user:
        return "root user execution is allowed"
    if spec.user != SANDBOX_FLOOR_NON_ROOT_USER:
        return f"container user {spec.user!r} is not the non-root user {SANDBOX_FLOOR_NON_ROOT_USER!r}"
    return None


def _no_ambient_provider_credentials_violation(spec: ContainerFloorSpec) -> str | None:
    findings = inspect_container_for_provider_credentials(
        environment=dict(spec.environment),
        configuration={
            "labels": {_ROLE_LABEL_KEY: spec.role},
            "Mounts": [{"Source": mount.source, "Destination": mount.destination} for mount in spec.mounts],
        },
        secret_values=spec.forbidden_secret_values,
    )
    if findings:
        first = findings[0]
        return f"provider credential or forbidden secret found at {first.surface}: {first.source}"
    return None


def _mediated_egress_violation(spec: ContainerFloorSpec, network: FloorNetworkSpec) -> str | None:
    if not network.internal:
        return f"network {network.name!r} is not internal-only"
    if spec.network_name != network.name:
        return f"container network {spec.network_name!r} is not the internal per-run network {network.name!r}"
    return None


def _tmpfs_destination_violation(entries: Any) -> str | None:
    if entries is None:
        return None
    if not isinstance(entries, Mapping):
        return "container tmpfs configuration is not a mapping"
    for destination in entries:
        if destination not in SANDBOX_FLOOR_TMPFS_DESTINATIONS:
            return f"unexpected tmpfs destination {destination!r}"
    return None


def _restricted_mounts_violation(spec: ContainerFloorSpec) -> str | None:
    host_path = spec.policy_bundle_host_path
    if not host_path.startswith("/") or host_path == "/" or _DOCKER_SOCKET_FRAGMENT in host_path:
        return f"policy bundle host path {host_path!r} is not a restricted host file"
    if len(spec.mounts) != 1:
        return f"expected only the single read-only policy bundle host mount, found {len(spec.mounts)}"
    tmpfs_violation = _tmpfs_destination_violation(spec.tmpfs)
    if tmpfs_violation is not None:
        return tmpfs_violation
    mount = spec.mounts[0]
    if mount.destination != spec.policy_bundle_path:
        return f"unexpected host mount destination {mount.destination!r}"
    if mount.mount_type != "bind":
        return f"policy bundle mount type {mount.mount_type!r} is not a bind mount"
    if mount.source != host_path:
        return f"policy bundle mount source {mount.source!r} does not match the restricted host file"
    if not mount.read_only:
        return "policy bundle mount is writable"
    if mount.destination == "/" or _DOCKER_SOCKET_FRAGMENT in mount.destination:
        return f"unsafe mount destination {mount.destination!r}"
    return None


def _container_floor_violations(spec: ContainerFloorSpec, network: FloorNetworkSpec) -> list[tuple[str, str, str]]:
    checks: tuple[tuple[str, str | None], ...] = (
        (SandboxFloorProperty.IMMUTABLE_IMAGE.value, _immutable_image_violation(spec)),
        (SandboxFloorProperty.READ_ONLY_POLICY.value, _read_only_policy_violation(spec)),
        (SandboxFloorProperty.NON_ROOT_EXECUTION.value, _non_root_execution_violation(spec)),
        (SandboxFloorProperty.NO_AMBIENT_PROVIDER_CREDENTIALS.value, _no_ambient_provider_credentials_violation(spec)),
        (SandboxFloorProperty.MEDIATED_EGRESS.value, _mediated_egress_violation(spec, network)),
        (SandboxFloorProperty.RESTRICTED_MOUNTS.value, _restricted_mounts_violation(spec)),
    )
    return [(prop, detail, spec.role) for prop, detail in checks if detail is not None]


def validate_sandbox_floor_spec(spec: SandboxFloorSpec) -> None:
    """Refuse a floor spec that would violate a sandbox floor property at start."""
    violations = _container_floor_violations(spec.job, spec.network) + _container_floor_violations(spec.sidecar, spec.network)
    if not violations:
        return
    missing_property, detail, role = violations[0]
    raise SandboxFloorViolation(missing_property, detail, role)


# ---------------------------------------------------------------------------
# Launcher (aiodocker client injected; no Docker import in this module)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StartedSandboxFloor:
    """Exact identifiers of the started job container, sidecar and network."""

    job_container_id: str
    sidecar_container_id: str
    network_name: str
    network_id: str


def _verify_policy_bundle_host_file(spec: SandboxFloorSpec) -> None:
    for container_spec in (spec.job, spec.sidecar):
        path = Path(container_spec.policy_bundle_host_path)
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise SandboxFloorViolation(
                SandboxFloorProperty.READ_ONLY_POLICY.value,
                f"policy bundle host path {path} is not readable ({type(exc).__name__})",
                container_spec.role,
            ) from exc
        if hashlib.sha256(content).hexdigest() != container_spec.policy_bundle_sha256:
            raise SandboxFloorViolation(
                SandboxFloorProperty.READ_ONLY_POLICY.value,
                f"policy bundle host file {path} does not match the pinned baked bundle",
                container_spec.role,
            )


async def _delete_container_quietly(client: Any, container_id: str) -> None:
    try:
        container = await client.containers.get(container_id)
        await container.delete(force=True)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            _log.info("sandbox_floor.container_already_removed", extra={"container_id": container_id})
            return
        _log.warning(
            "sandbox_floor.container_cleanup_failed",
            extra={"container_id": container_id, "error_type": type(exc).__name__},
        )


async def _delete_network_quietly(client: Any, network_id: str) -> None:
    try:
        network = await client.networks.get(network_id)
        await network.delete()
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            _log.info("sandbox_floor.network_already_removed", extra={"network_id": network_id})
            return
        _log.warning(
            "sandbox_floor.network_cleanup_failed",
            extra={"network_id": network_id, "error_type": type(exc).__name__},
        )


async def _cleanup_floor_resources(client: Any, *, container_ids: Sequence[str], network_id: str) -> None:
    for container_id in container_ids:
        await _delete_container_quietly(client, container_id)
    await _delete_network_quietly(client, network_id)


async def start_sandbox_floor(spec: SandboxFloorSpec, *, client: Any) -> StartedSandboxFloor:
    """Start the per-run internal network, job container and enforcement sidecar.

    The spec is validated and the host policy bundle checked BEFORE any Docker
    object is created, so a violating spec never starts a container.
    """
    validate_sandbox_floor_spec(spec)
    _verify_policy_bundle_host_file(spec)
    suffix = uuid.uuid4().hex[:12]
    network = await client.networks.create(
        {
            "Name": spec.network.name,
            "Driver": "bridge",
            "Internal": spec.network.internal,
            "CheckDuplicate": True,
            "Labels": {_FLOOR_LABEL_KEY: _FLOOR_LABEL_VALUE},
        }
    )
    network_id = str(network.id)
    created_container_ids: list[str] = []
    try:
        job_container = await client.containers.create(config=spec.job.create_config(), name=f"farna-floor-job-{suffix}")
        created_container_ids.append(str(job_container.id))
        await job_container.start()
        sidecar_container = await client.containers.create(config=spec.sidecar.create_config(), name=f"farna-floor-sidecar-{suffix}")
        created_container_ids.append(str(sidecar_container.id))
        await sidecar_container.start()
    except BaseException:
        await _cleanup_floor_resources(client, container_ids=created_container_ids, network_id=network_id)
        raise
    return StartedSandboxFloor(
        job_container_id=created_container_ids[0],
        sidecar_container_id=created_container_ids[1],
        network_name=spec.network.name,
        network_id=network_id,
    )


async def stop_sandbox_floor(started: StartedSandboxFloor, *, client: Any) -> None:
    """Remove the exact containers and network started for one floor instance."""
    await _cleanup_floor_resources(
        client,
        container_ids=(started.job_container_id, started.sidecar_container_id),
        network_id=started.network_id,
    )


# ---------------------------------------------------------------------------
# Live inspection
# ---------------------------------------------------------------------------


class DirectEgressProbeOutcome(StrEnum):
    """What one in-container direct-egress probe observed."""

    ALLOWED = "allowed"
    BLOCKED = "blocked"
    PROBE_ERROR = "probe_error"


def parse_direct_egress_probe_output(output: str) -> DirectEgressProbeOutcome:
    """Map one in-container egress probe result line to its outcome.

    A missing probe tool or an unrecognised result is ``PROBE_ERROR``, never
    ``BLOCKED``: a tool failure says nothing about whether egress was blocked.
    """
    token = output.strip()
    if token == _EGRESS_ALLOWED_TOKEN:
        return DirectEgressProbeOutcome.ALLOWED
    if token == _EGRESS_BLOCKED_TOKEN:
        return DirectEgressProbeOutcome.BLOCKED
    return DirectEgressProbeOutcome.PROBE_ERROR


@dataclass(frozen=True)
class ContainerFloorProbes:
    """In-container observations collected from one started container."""

    id_uid: int | None
    id_gid: int | None
    proc1_environ_lines: tuple[str, ...]
    mountinfo: str
    root_write_blocked: bool
    policy_write_blocked: bool
    policy_bundle_sha256: str | None
    direct_egress_outcome: DirectEgressProbeOutcome


@dataclass(frozen=True)
class FloorPropertyResult:
    """One property observation for one container."""

    container_role: str
    property: str
    met: bool
    detail: str


@dataclass(frozen=True)
class SandboxFloorReport:
    """Every floor property for the job container and the sidecar."""

    results: tuple[FloorPropertyResult, ...]
    scope_limit: str = SANDBOX_FLOOR_SCOPE_LIMIT

    @property
    def met(self) -> bool:
        if not self.results:
            return False
        return all(result.met for result in self.results)

    @property
    def missing(self) -> tuple[FloorPropertyResult, ...]:
        return tuple(result for result in self.results if not result.met)

    @property
    def missing_properties(self) -> tuple[str, ...]:
        return tuple(result.property for result in self.missing)


def assert_floor_met(report: SandboxFloorReport) -> None:
    """Raise the named floor violation when any property is missing."""
    if not report.results:
        raise SandboxFloorViolation(SandboxFloorProperty.IMMUTABLE_IMAGE.value, "floor inspection report is empty", ROLE_JOB)
    missing = report.missing
    if not missing:
        return
    first = missing[0]
    missing_names = ", ".join(dict.fromkeys(report.missing_properties))
    raise SandboxFloorViolation(first.property, f"{first.detail} (missing: {missing_names})", first.container_role)


def _result(role: str, prop: SandboxFloorProperty, met: bool, detail: str) -> FloorPropertyResult:
    return FloorPropertyResult(container_role=role, property=prop.value, met=met, detail=detail)


def _mapping_field(container: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = container.get(key)
    return raw if isinstance(raw, Mapping) else {}


def _snapshot_id(snapshot: Mapping[str, Any]) -> str:
    raw = snapshot.get("Id")
    return raw if isinstance(raw, str) else ""


def _parse_env_entries(entries: Any) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not isinstance(entries, list):
        return parsed
    for entry in entries:
        if isinstance(entry, str) and "=" in entry:
            key, _, value = entry.partition("=")
            parsed[key] = value
    return parsed


def _snapshot_mounts(snapshot: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = snapshot.get("Mounts")
    if not isinstance(raw, list):
        return []
    return [mount for mount in raw if isinstance(mount, Mapping)]


def _find_snapshot_mount(snapshot: Mapping[str, Any], destination: str) -> Mapping[str, Any] | None:
    for mount in _snapshot_mounts(snapshot):
        if mount.get("Destination") == destination:
            return mount
    return None


def _network_container_ids(network_snapshot: Mapping[str, Any]) -> frozenset[str]:
    raw = network_snapshot.get("Containers")
    if not isinstance(raw, Mapping):
        return frozenset()
    return frozenset(str(container_id) for container_id in raw)


def _mountinfo_has_read_only_mount(mountinfo: str, destination: str) -> bool:
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        if fields[4] == destination:
            return "ro" in fields[5].split(",")
    return False


def _inspect_immutable_image(role: str, spec: ContainerFloorSpec, snapshot: Mapping[str, Any]) -> FloorPropertyResult:
    image_ref = _mapping_field(snapshot, "Config").get("Image")
    image_id = snapshot.get("Image")
    if not isinstance(image_ref, str) or not _is_digest_pinned_image_reference(image_ref):
        return _result(role, SandboxFloorProperty.IMMUTABLE_IMAGE, False, "container image reference is not pinned by digest")
    if image_ref != spec.image_ref:
        return _result(role, SandboxFloorProperty.IMMUTABLE_IMAGE, False, f"container image reference {image_ref!r} does not match the pinned reference")
    if image_id != spec.image_digest:
        return _result(role, SandboxFloorProperty.IMMUTABLE_IMAGE, False, f"resolved image id {image_id!r} does not match the pinned image digest")
    return _result(role, SandboxFloorProperty.IMMUTABLE_IMAGE, True, "digest-pinned image matches the pinned image digest")


def _inspect_read_only_policy(role: str, spec: ContainerFloorSpec, snapshot: Mapping[str, Any], probes: ContainerFloorProbes) -> FloorPropertyResult:
    host_config = _mapping_field(snapshot, "HostConfig")
    if host_config.get("ReadonlyRootfs") is not True:
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "root filesystem is not read-only")
    mount = _find_snapshot_mount(snapshot, spec.policy_bundle_path)
    if mount is None:
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "policy bundle is not mounted")
    if mount.get("RW") is not False or "ro" not in str(mount.get("Mode", "")):
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "policy bundle mount is not read-only")
    if not probes.root_write_blocked:
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "a write to the root filesystem succeeded")
    if not probes.policy_write_blocked:
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "a write to the policy bundle succeeded")
    if probes.policy_bundle_sha256 != SANDBOX_FLOOR_POLICY_BUNDLE_SHA256:
        return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, False, "policy bundle content does not match the pinned baked digest")
    return _result(role, SandboxFloorProperty.READ_ONLY_POLICY, True, "read-only root filesystem and read-only pinned policy bundle")


def _inspect_non_root_execution(role: str, snapshot: Mapping[str, Any], probes: ContainerFloorProbes) -> FloorPropertyResult:
    config_user = _mapping_field(snapshot, "Config").get("User")
    if config_user != SANDBOX_FLOOR_NON_ROOT_USER:
        return _result(role, SandboxFloorProperty.NON_ROOT_EXECUTION, False, f"container config user {config_user!r} is not {SANDBOX_FLOOR_NON_ROOT_USER!r}")
    if probes.id_uid != SANDBOX_FLOOR_NON_ROOT_UID:
        return _result(role, SandboxFloorProperty.NON_ROOT_EXECUTION, False, f"process uid {probes.id_uid!r} is not {SANDBOX_FLOOR_NON_ROOT_UID}")
    if probes.id_gid != SANDBOX_FLOOR_NON_ROOT_GID:
        return _result(role, SandboxFloorProperty.NON_ROOT_EXECUTION, False, f"process gid {probes.id_gid!r} is not {SANDBOX_FLOOR_NON_ROOT_GID}")
    return _result(role, SandboxFloorProperty.NON_ROOT_EXECUTION, True, "container runs as non-root uid/gid 1001:1001")


def _inspect_no_ambient_credentials(
    role: str,
    snapshot: Mapping[str, Any],
    probes: ContainerFloorProbes,
    secret_values: Sequence[str],
) -> FloorPropertyResult:
    config_env = _parse_env_entries(_mapping_field(snapshot, "Config").get("Env"))
    proc_env = _parse_env_entries(list(probes.proc1_environ_lines))
    if not probes.proc1_environ_lines:
        return _result(role, SandboxFloorProperty.NO_AMBIENT_PROVIDER_CREDENTIALS, False, "process environment probe returned no data")
    configuration = {"Mounts": snapshot.get("Mounts")}
    findings = [
        *inspect_container_for_provider_credentials(environment=config_env, configuration=configuration, secret_values=secret_values),
        *inspect_container_for_provider_credentials(environment=proc_env, configuration=configuration, secret_values=secret_values),
    ]
    if findings:
        first = findings[0]
        return _result(
            role,
            SandboxFloorProperty.NO_AMBIENT_PROVIDER_CREDENTIALS,
            False,
            f"provider credential or forbidden secret found at {first.surface}: {first.source}",
        )
    return _result(role, SandboxFloorProperty.NO_AMBIENT_PROVIDER_CREDENTIALS, True, "no provider credential or forbidden secret in the container environment")


def _inspect_mediated_egress(
    role: str,
    spec: ContainerFloorSpec,
    snapshot: Mapping[str, Any],
    probes: ContainerFloorProbes,
    network_snapshot: Mapping[str, Any],
    expected_peer_ids: frozenset[str],
) -> FloorPropertyResult:
    networks = _mapping_field(_mapping_field(snapshot, "NetworkSettings"), "Networks")
    if set(networks.keys()) != {spec.network_name}:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "container is not attached only to the internal per-run network")
    if network_snapshot.get("Name") != spec.network_name:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "network inspect does not match the internal per-run network")
    if network_snapshot.get("Internal") is not True:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "per-run network is not marked internal")
    if len(expected_peer_ids) != 2 or "" in expected_peer_ids:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "network peers require distinct non-empty job and sidecar container ids")
    if _network_container_ids(network_snapshot) != expected_peer_ids:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "network peers are not exactly the job container and sidecar")
    if probes.direct_egress_outcome == DirectEgressProbeOutcome.PROBE_ERROR:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "direct external egress probe could not run (missing probe tool or unrecognised result)")
    if probes.direct_egress_outcome != DirectEgressProbeOutcome.BLOCKED:
        return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, False, "direct external egress attempt was not blocked")
    return _result(role, SandboxFloorProperty.MEDIATED_EGRESS, True, "internal-only per-run network with blocked direct egress")


def _snapshot_tmpfs_mount_violation(mounts: Sequence[Mapping[str, Any]]) -> str | None:
    for mount in mounts:
        if mount.get("Type") != "tmpfs":
            continue
        destination = mount.get("Destination")
        if not isinstance(destination, str) or destination not in SANDBOX_FLOOR_TMPFS_DESTINATIONS:
            return f"unexpected tmpfs mount destination {destination!r}"
    return None


def _inspect_restricted_mounts(role: str, spec: ContainerFloorSpec, snapshot: Mapping[str, Any], probes: ContainerFloorProbes) -> FloorPropertyResult:
    mounts = _snapshot_mounts(snapshot)
    mount_tmpfs_violation = _snapshot_tmpfs_mount_violation(mounts)
    if mount_tmpfs_violation is not None:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, mount_tmpfs_violation)
    host_mounts = [candidate for candidate in mounts if candidate.get("Type") != "tmpfs"]
    if len(host_mounts) != 1:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, f"expected one read-only policy bundle mount, found {len(host_mounts)}")
    mount = host_mounts[0]
    if mount.get("Type") != "bind":
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "policy bundle mount is not a bind mount")
    if mount.get("Destination") != spec.policy_bundle_path:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, f"unexpected host mount destination {mount.get('Destination')!r}")
    if mount.get("Source") != spec.policy_bundle_host_path:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "policy bundle mount source does not match the restricted host file")
    if mount.get("RW") is not False or "ro" not in str(mount.get("Mode", "")):
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "policy bundle mount is writable")
    host_config = _mapping_field(snapshot, "HostConfig")
    expected_bind = f"{spec.policy_bundle_host_path}:{spec.policy_bundle_path}:ro"
    if host_config.get("Binds") != [expected_bind]:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "container binds are not the single read-only policy bundle bind")
    tmpfs_violation = _tmpfs_destination_violation(host_config.get("Tmpfs"))
    if tmpfs_violation is not None:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, tmpfs_violation)
    if _DOCKER_SOCKET_FRAGMENT in probes.mountinfo:
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "docker socket mount is visible in the container mount table")
    if not _mountinfo_has_read_only_mount(probes.mountinfo, spec.policy_bundle_path):
        return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, False, "policy bundle mount is not shown read-only in the container mount table")
    return _result(role, SandboxFloorProperty.RESTRICTED_MOUNTS, True, "only the single read-only policy bundle file is the host-backed mount and tmpfs is limited to the fixed workdirs")


def _inspect_container_floor(
    role: str,
    spec: ContainerFloorSpec,
    snapshot: Mapping[str, Any],
    probes: ContainerFloorProbes,
    network_snapshot: Mapping[str, Any],
    expected_peer_ids: frozenset[str],
    secret_values: Sequence[str],
) -> tuple[FloorPropertyResult, ...]:
    effective_secret_values = tuple(dict.fromkeys((*spec.forbidden_secret_values, *secret_values)))
    return (
        _inspect_immutable_image(role, spec, snapshot),
        _inspect_read_only_policy(role, spec, snapshot, probes),
        _inspect_non_root_execution(role, snapshot, probes),
        _inspect_no_ambient_credentials(role, snapshot, probes, effective_secret_values),
        _inspect_mediated_egress(role, spec, snapshot, probes, network_snapshot, expected_peer_ids),
        _inspect_restricted_mounts(role, spec, snapshot, probes),
    )


def inspect_sandbox_floor(
    *,
    spec: SandboxFloorSpec,
    job_snapshot: Mapping[str, Any],
    job_probes: ContainerFloorProbes,
    sidecar_snapshot: Mapping[str, Any],
    sidecar_probes: ContainerFloorProbes,
    network_snapshot: Mapping[str, Any],
    secret_values: Sequence[str] = (),
) -> SandboxFloorReport:
    """Inspect live Docker snapshots and probe outputs for the six floor properties.

    Each container role is inspected against the union of its spec-declared
    forbidden secret values and the caller-supplied ``secret_values``.
    Mediated egress requires the job and sidecar snapshots to carry distinct
    non-empty container ids.
    """
    expected_peer_ids = frozenset((_snapshot_id(job_snapshot), _snapshot_id(sidecar_snapshot)))
    results = (
        *_inspect_container_floor(ROLE_JOB, spec.job, job_snapshot, job_probes, network_snapshot, expected_peer_ids, secret_values),
        *_inspect_container_floor(ROLE_SIDECAR, spec.sidecar, sidecar_snapshot, sidecar_probes, network_snapshot, expected_peer_ids, secret_values),
    )
    return SandboxFloorReport(results=results, scope_limit=SANDBOX_FLOOR_SCOPE_LIMIT)


__all__ = [
    "ROLE_JOB",
    "ROLE_SIDECAR",
    "SANDBOX_FLOOR_ERROR_CODE",
    "SANDBOX_FLOOR_NON_ROOT_GID",
    "SANDBOX_FLOOR_NON_ROOT_UID",
    "SANDBOX_FLOOR_NON_ROOT_USER",
    "SANDBOX_FLOOR_POLICY_BUNDLE_PATH",
    "SANDBOX_FLOOR_POLICY_BUNDLE_SHA256",
    "SANDBOX_FLOOR_PROPERTIES",
    "SANDBOX_FLOOR_SCOPE_LIMIT",
    "SANDBOX_FLOOR_TMPFS_DESTINATIONS",
    "ContainerFloorProbes",
    "ContainerFloorSpec",
    "DirectEgressProbeOutcome",
    "FloorMount",
    "FloorNetworkSpec",
    "FloorPropertyResult",
    "SandboxFloorProperty",
    "SandboxFloorReport",
    "SandboxFloorSpec",
    "SandboxFloorViolation",
    "StartedSandboxFloor",
    "assert_floor_met",
    "build_enforcement_sidecar_spec",
    "build_job_container_spec",
    "build_sandbox_floor_spec",
    "inspect_sandbox_floor",
    "parse_direct_egress_probe_output",
    "start_sandbox_floor",
    "stop_sandbox_floor",
    "validate_sandbox_floor_spec",
]
