"""Enforcement sidecar for the local Docker runner (EXEC-04).

The local Docker runner starts every Bundled Runner job container from a
digest-pinned runner image together with an *enforcement sidecar* container.
The sidecar shares the job container's network namespace
(``NetworkMode: container:<job container id>``), carries the read-only
control-plane policy bundle identity in its environment, and hardens itself
with the same non-root / read-only rootfs / dropped-capability posture as the
job container.

The six floor properties (invariant 5) are a closed vocabulary:

``immutable_image``, ``read_only_policy``, ``non_root_execution``,
``no_ambient_provider_credentials``, ``mediated_egress``, ``restricted_mounts``.

:func:`inspect_enforcement_floor` is a pure function over live Docker inspect
snapshots and in-container probes; the live base-cell test
``backend/tests/integration/test_enforcement_sidecar_base_cell.py`` feeds it
real runtime data. Every check fails closed: missing or ``None`` data leaves a
property unproven (``False``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from farna.core.egress_broker import (
    ProviderCredentialLeakError,
    assert_no_provider_credentials_in_container,
    inspect_container_snapshot_for_provider_credentials,
)
from farna.core.runtime_provider import RuntimeProviderError
from farna.policy_bundle_pin import control_plane_policy_bundle_pin

#: Closed six-name vocabulary of the enforcement floor properties (invariant 5).
ENFORCEMENT_FLOOR_PROPERTIES: tuple[str, ...] = (
    "immutable_image",
    "read_only_policy",
    "non_root_execution",
    "no_ambient_provider_credentials",
    "mediated_egress",
    "restricted_mounts",
)

#: Label VALUE stamped on the enforcement sidecar container.
ENFORCEMENT_SIDECAR_ROLE = "enforcement_sidecar"
#: Label KEY stamped on the enforcement sidecar container. Deliberately outside
#: the reserved identity vocabulary in ``farna.core.workspace_labels`` (the
#: ``farna-control.*`` and legacy ``modulo.*`` keys).
ENFORCEMENT_SIDECAR_ROLE_LABEL = "farna.enforcement-sidecar.role"
#: Suffix appended to the job container name to name the sidecar.
ENFORCEMENT_SIDECAR_NAME_SUFFIX = "-enforcement"

#: Environment variables carrying the pinned policy bundle identity on the sidecar.
POLICY_BUNDLE_ID_ENV = "FARNA_POLICY_BUNDLE_ID"
POLICY_BUNDLE_VERSION_ENV = "FARNA_POLICY_BUNDLE_VERSION"
POLICY_BUNDLE_DIGEST_ENV = "FARNA_POLICY_BUNDLE_DIGEST"

#: Strict digest-pinned image reference: ``<repo>@sha256:<64 lowercase hex>``.
DIGEST_PINNED_IMAGE_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")

# --- Sidecar hardening constants (mirror the job container defaults) --------
# The sidecar never honours ``allow_root_user``: it always runs as uid 1001.
_SIDECAR_USER = "1001:1001"
_TMPFS_WORKDIR = "/home/user"
_TMPFS_WORKDIR_PRIVATE_SIZE = "size=512m,mode=0700,uid=1001,gid=1001"
_TMPFS_TMP = "/tmp"  # noqa: S108  # nosec B108  # NOSONAR - container-side tmpfs mount path (mode=1777 sticky-bit, dropped caps)
_TMPFS_TMP_SIZE = "size=128m,mode=1777"
_CAP_DROP = ["ALL"]
_SECURITY_OPT = [
    "no-new-privileges:true",
    "seccomp=builtin",
    "apparmor=docker-default",
]

_ALLOWED_HOST_WORKSPACE_DESTINATION = "/workspace"
_HOST_ROOT_RE = re.compile(r"^(?:/|[A-Za-z]:[\\/]?)$")
_DISALLOWED_JOB_NETWORK_MODES = frozenset({"", "host", "default", "bridge"})


class EnforcementSidecarError(RuntimeProviderError):
    """An enforcement sidecar could not be built, started or inspected."""


class ImageDigestPinRequiredError(EnforcementSidecarError):
    """The enforcement sidecar floor requires a digest-pinned runner image ref."""


class EnforcementFloorViolation(EnforcementSidecarError):  # noqa: N818 - EXEC-04 names this error EnforcementFloorViolation
    """A live inspection found missing enforcement floor properties."""

    def __init__(self, missing: Sequence[str]) -> None:
        self.missing = tuple(missing)
        super().__init__(f"enforcement floor violated: missing {', '.join(self.missing)}")


# ---------------------------------------------------------------------------
# Pure config builders
# ---------------------------------------------------------------------------


def is_digest_pinned_image_ref(ref: str | None) -> bool:
    """Whether *ref* is strictly ``<repo>@sha256:<64 lowercase hex>``."""
    if not isinstance(ref, str):
        return False
    return DIGEST_PINNED_IMAGE_RE.fullmatch(ref) is not None


def assert_digest_pinned_runner_image(image_ref: str) -> None:
    """Fail closed unless *image_ref* is digest-pinned."""
    if not is_digest_pinned_image_ref(image_ref):
        raise ImageDigestPinRequiredError(f"enforcement sidecar requires a digest-pinned image ref (<repo>@sha256:<64 lowercase hex>); got {image_ref!r}")


def sidecar_container_name(container_name: str) -> str:
    """Return the enforcement sidecar container name for a job container name."""
    return f"{container_name}{ENFORCEMENT_SIDECAR_NAME_SUFFIX}"


def policy_bundle_identity_env() -> list[str]:
    """Return the policy bundle identity env entries carried by the sidecar."""
    pin = control_plane_policy_bundle_pin()
    return [
        f"{POLICY_BUNDLE_ID_ENV}={pin.bundle_id}",
        f"{POLICY_BUNDLE_VERSION_ENV}={pin.version}",
        f"{POLICY_BUNDLE_DIGEST_ENV}={pin.digest}",
    ]


def build_enforcement_sidecar_config(
    *,
    image_ref: str,
    job_container_id: str,
    labels: Mapping[str, str],
    memory_mb: int,
    nano_cpus: int,
) -> dict[str, Any]:
    """Build the Docker create config for the enforcement sidecar container.

    The sidecar runs the same digest-pinned runner image as the job container,
    joins the job container's network namespace (the job has no network
    namespace of its own at the Docker bridge layer; the sidecar pair shares
    the one namespace), never runs as root, has a read-only rootfs with the
    same tmpfs workdir/tmp sizing as the job container, drops all capabilities
    and carries the policy bundle identity env entries. It has no bind mounts.
    """
    assert_digest_pinned_runner_image(image_ref)
    if not job_container_id.strip():
        raise EnforcementSidecarError("enforcement sidecar requires a non-empty job container id")
    sidecar_labels = {**labels, ENFORCEMENT_SIDECAR_ROLE_LABEL: ENFORCEMENT_SIDECAR_ROLE}
    return {
        "Image": image_ref,
        "Cmd": ["sleep", "infinity"],
        "Env": policy_bundle_identity_env(),
        "Labels": sidecar_labels,
        "User": _SIDECAR_USER,
        "HostConfig": {
            "AutoRemove": True,
            "Memory": memory_mb * 1024 * 1024,
            "NanoCpus": nano_cpus,
            "ReadonlyRootfs": True,
            "Tmpfs": {
                _TMPFS_WORKDIR: _TMPFS_WORKDIR_PRIVATE_SIZE,
                _TMPFS_TMP: _TMPFS_TMP_SIZE,
            },
            "CapDrop": list(_CAP_DROP),
            "SecurityOpt": list(_SECURITY_OPT),
            "NetworkMode": f"container:{job_container_id}",
        },
    }


# ---------------------------------------------------------------------------
# Live inspection (pure function over snapshot + probe data)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContainerProbe:
    """In-container observations collected by the base-cell inspection."""

    uid: int | None
    environment: tuple[str, ...]
    mountinfo: str
    policy_write_denied: bool | None = None


@dataclass(frozen=True, slots=True)
class EnforcementFloorReport:
    """Result of inspecting the job container + enforcement sidecar pair."""

    job_container_present: bool
    sidecar_present: bool
    digest_match: bool
    properties: tuple[tuple[str, bool], ...]

    def missing(self) -> tuple[str, ...]:
        """Return the floor property names that were not satisfied."""
        return tuple(name for name, ok in self.properties if not ok)

    def assert_floor(self) -> None:
        """Raise :class:`EnforcementFloorViolation` naming every missing property."""
        missing = self.missing()
        if missing:
            raise EnforcementFloorViolation(missing)


def _get(container: Mapping[str, Any] | None, key: str) -> Any:
    if container is None:
        return None
    return container.get(key)


def _section(container: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    value = _get(container, key)
    if isinstance(value, Mapping):
        return value
    return {}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return ""


def _env_entries(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(entry) for entry in value)


def _network_names(snapshot: Mapping[str, Any] | None) -> frozenset[str] | None:
    raw = _section(snapshot, "NetworkSettings").get("Networks")
    if isinstance(raw, Mapping):
        return frozenset(str(name) for name in raw)
    return None


def _mounts(snapshot: Mapping[str, Any] | None) -> tuple[Any, ...] | None:
    raw = _get(snapshot, "Mounts")
    if isinstance(raw, list):
        return tuple(raw)
    return None


def _mount_violates_floor(mount: Any, *, allow_host_workspace: bool) -> bool:
    """Whether one Docker ``Mounts`` entry breaks the restricted-mounts floor."""
    if not isinstance(mount, Mapping):
        return True
    if "docker.sock" in str(mount):
        return True
    if mount.get("Type") != "bind":
        return False
    source = _text(mount.get("Source"))
    destination = _text(mount.get("Destination"))
    if not source or _HOST_ROOT_RE.fullmatch(source) is not None:
        return True
    if not allow_host_workspace:
        return True
    return destination != _ALLOWED_HOST_WORKSPACE_DESTINATION


def _container_uid(raw_user: Any) -> int | None:
    """Parse the uid from a Docker ``Config.User`` field; ``None`` when unusable."""
    text = _text(raw_user).strip()
    if not text or text.lower() == "root":
        return None
    head = text.split(":", 1)[0].strip()
    if not head.isdigit():
        return None
    return int(head)


def _probe_environment(probe: ContainerProbe) -> dict[str, str]:
    environment: dict[str, str] = {}
    for entry in probe.environment:
        name, separator, value = entry.partition("=")
        if separator:
            environment[name] = value
    return environment


def _mediated_egress(
    job_snapshot: Mapping[str, Any] | None,
    sidecar_snapshot: Mapping[str, Any] | None,
) -> bool:
    """The sidecar shares the job container's network namespace and owns none."""
    job_id = _text(_get(job_snapshot, "Id"))
    job_mode = _text(_get(_section(job_snapshot, "HostConfig"), "NetworkMode"))
    sidecar_mode = _text(_get(_section(sidecar_snapshot, "HostConfig"), "NetworkMode"))
    job_networks = _network_names(job_snapshot)
    sidecar_networks = _network_names(sidecar_snapshot)
    job_network_ok = job_networks is not None and job_mode not in _DISALLOWED_JOB_NETWORK_MODES and job_networks <= frozenset({job_mode})
    return all(
        (
            bool(job_id),
            sidecar_mode == f"container:{job_id}",
            sidecar_networks == frozenset(),
            job_network_ok,
        )
    )


def _restricted_mounts(
    job_snapshot: Mapping[str, Any] | None,
    sidecar_snapshot: Mapping[str, Any] | None,
    job_probe: ContainerProbe | None,
) -> bool:
    """No host bind mounts except the single allowlisted ``/workspace`` one."""
    job_mounts = _mounts(job_snapshot)
    sidecar_mounts = _mounts(sidecar_snapshot)
    if job_mounts is None or sidecar_mounts is None or job_probe is None:
        return False
    if any(_mount_violates_floor(mount, allow_host_workspace=True) for mount in job_mounts):
        return False
    if any(_mount_violates_floor(mount, allow_host_workspace=False) for mount in sidecar_mounts):
        return False
    return "docker.sock" not in job_probe.mountinfo


def _container_non_root(snapshot: Mapping[str, Any] | None, probe: ContainerProbe | None) -> bool:
    uid = _container_uid(_get(_section(snapshot, "Config"), "User"))
    container_ok = uid is not None and uid != 0
    probe_ok = probe is not None and probe.uid is not None and probe.uid != 0
    return container_ok and probe_ok


def _container_without_provider_credentials(
    snapshot: Mapping[str, Any] | None,
    probe: ContainerProbe | None,
    secrets: tuple[str, ...],
) -> bool:
    if snapshot is None or probe is None:
        return False
    try:
        if inspect_container_snapshot_for_provider_credentials(snapshot, secret_values=secrets):
            return False
        assert_no_provider_credentials_in_container(
            environment=_probe_environment(probe),
            files={"/proc/self/mountinfo": probe.mountinfo},
            secret_values=secrets,
        )
    except ProviderCredentialLeakError:
        return False
    return True


def inspect_enforcement_floor(
    *,
    job_snapshot: Mapping[str, Any] | None,
    sidecar_snapshot: Mapping[str, Any] | None,
    job_image_repo_digests: Sequence[str],
    sidecar_image_repo_digests: Sequence[str],
    pinned_image_ref: str,
    job_probe: ContainerProbe | None,
    sidecar_probe: ContainerProbe | None,
    secret_values: Iterable[str] = (),
) -> EnforcementFloorReport:
    """Inspect live job/sidecar snapshots and probes against the six floor properties.

    *job_snapshot* / *sidecar_snapshot* are Docker container inspect JSON
    (``container.show()``); the repo digests are the image inspect
    ``RepoDigests`` lists for each container's image; the probes are the
    in-container observations (uid, PID 1 environment, mount table, policy
    write attempt). Every property is fail-closed: absent or ``None`` data
    leaves it unproven.
    """
    secrets = tuple(secret_values)
    job_present = job_snapshot is not None
    sidecar_present = sidecar_snapshot is not None
    snapshots_present = all((job_present, sidecar_present))

    job_config = _section(job_snapshot, "Config")
    sidecar_config = _section(sidecar_snapshot, "Config")

    job_config_image = _text(_get(job_config, "Image"))
    sidecar_config_image = _text(_get(sidecar_config, "Image"))
    job_image_id = _text(_get(job_snapshot, "Image"))
    sidecar_image_id = _text(_get(sidecar_snapshot, "Image"))
    pinned_in_job_digests = pinned_image_ref in tuple(job_image_repo_digests)
    pinned_in_sidecar_digests = pinned_image_ref in tuple(sidecar_image_repo_digests)
    digest_match = all(
        (
            snapshots_present,
            bool(pinned_image_ref),
            job_config_image == pinned_image_ref,
            sidecar_config_image == pinned_image_ref,
            pinned_in_job_digests,
            pinned_in_sidecar_digests,
            bool(job_image_id),
            job_image_id == sidecar_image_id,
        )
    )
    immutable_image = all((is_digest_pinned_image_ref(pinned_image_ref), digest_match))

    pin = control_plane_policy_bundle_pin()
    sidecar_env = _env_entries(_get(sidecar_config, "Env"))
    bundle_identity_ok = all(
        (
            f"{POLICY_BUNDLE_ID_ENV}={pin.bundle_id}" in sidecar_env,
            f"{POLICY_BUNDLE_VERSION_ENV}={pin.version}" in sidecar_env,
            f"{POLICY_BUNDLE_DIGEST_ENV}={pin.digest}" in sidecar_env,
        )
    )
    policy_write_denied = job_probe is not None and job_probe.policy_write_denied is True
    read_only_policy = all(
        (
            snapshots_present,
            _get(_section(sidecar_snapshot, "HostConfig"), "ReadonlyRootfs") is True,
            bundle_identity_ok,
            policy_write_denied,
        )
    )

    non_root_execution = all(
        (
            snapshots_present,
            _container_non_root(job_snapshot, job_probe),
            _container_non_root(sidecar_snapshot, sidecar_probe),
        )
    )

    no_ambient_provider_credentials = all(
        (
            snapshots_present,
            _container_without_provider_credentials(job_snapshot, job_probe, secrets),
            _container_without_provider_credentials(sidecar_snapshot, sidecar_probe, secrets),
        )
    )

    mediated_egress = all((snapshots_present, _mediated_egress(job_snapshot, sidecar_snapshot)))
    restricted_mounts = all((snapshots_present, _restricted_mounts(job_snapshot, sidecar_snapshot, job_probe)))

    values: dict[str, bool] = {
        "immutable_image": immutable_image,
        "read_only_policy": read_only_policy,
        "non_root_execution": non_root_execution,
        "no_ambient_provider_credentials": no_ambient_provider_credentials,
        "mediated_egress": mediated_egress,
        "restricted_mounts": restricted_mounts,
    }
    return EnforcementFloorReport(
        job_container_present=job_present,
        sidecar_present=sidecar_present,
        digest_match=digest_match,
        properties=tuple((name, values[name]) for name in ENFORCEMENT_FLOOR_PROPERTIES),
    )


__all__ = [
    "DIGEST_PINNED_IMAGE_RE",
    "ENFORCEMENT_FLOOR_PROPERTIES",
    "ENFORCEMENT_SIDECAR_NAME_SUFFIX",
    "ENFORCEMENT_SIDECAR_ROLE",
    "ENFORCEMENT_SIDECAR_ROLE_LABEL",
    "POLICY_BUNDLE_DIGEST_ENV",
    "POLICY_BUNDLE_ID_ENV",
    "POLICY_BUNDLE_VERSION_ENV",
    "ContainerProbe",
    "EnforcementFloorReport",
    "EnforcementFloorViolation",
    "EnforcementSidecarError",
    "ImageDigestPinRequiredError",
    "assert_digest_pinned_runner_image",
    "build_enforcement_sidecar_config",
    "inspect_enforcement_floor",
    "is_digest_pinned_image_ref",
    "policy_bundle_identity_env",
    "sidecar_container_name",
]
