from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider import docker as docker_module
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.core.runtime_provider.enforcement_sidecar import (
    ENFORCEMENT_FLOOR_PROPERTIES,
    ENFORCEMENT_SIDECAR_ROLE,
    ENFORCEMENT_SIDECAR_ROLE_LABEL,
    POLICY_BUNDLE_DIGEST_ENV,
    POLICY_BUNDLE_ID_ENV,
    POLICY_BUNDLE_VERSION_ENV,
    ContainerProbe,
    EnforcementFloorReport,
    EnforcementFloorViolation,
    EnforcementSidecarError,
    ImageDigestPinRequiredError,
    assert_digest_pinned_runner_image,
    build_enforcement_sidecar_config,
    inspect_enforcement_floor,
    is_digest_pinned_image_ref,
    sidecar_container_name,
)
from farna.policy_bundle_pin import control_plane_policy_bundle_pin

_PINNED = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "ab" * 32
_OTHER_PINNED = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "cd" * 32
_PIN = control_plane_policy_bundle_pin()
_JOB_ID = "job-container-id"
_SIDECAR_ID = "sidecar-container-id"
_SECRET = "sk-unit-enforcement-secret"


def _job_snapshot() -> dict[str, Any]:
    return {
        "Id": _JOB_ID,
        "Image": "sha256:" + "1" * 64,
        "Config": {
            "Image": _PINNED,
            "Cmd": ["sleep", "infinity"],
            "User": "1001:1001",
            "Env": ["OPENCODE_STUB=1"],
            "Labels": {"farna-control.run.id": "run-1"},
        },
        "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True},
        "NetworkSettings": {"Networks": {"none": {"NetworkID": ""}}},
        "Mounts": [{"Type": "volume", "Source": "/var/lib/docker/volumes/x/_data", "Destination": "/var/lib/postgresql/data", "RW": True}],
    }


def _sidecar_snapshot() -> dict[str, Any]:
    return {
        "Id": _SIDECAR_ID,
        "Image": "sha256:" + "1" * 64,
        "Config": {
            "Image": _PINNED,
            "Cmd": ["sleep", "infinity"],
            "User": "1001:1001",
            "Env": [
                f"{POLICY_BUNDLE_ID_ENV}={_PIN.bundle_id}",
                f"{POLICY_BUNDLE_VERSION_ENV}={_PIN.version}",
                f"{POLICY_BUNDLE_DIGEST_ENV}={_PIN.digest}",
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            ],
            "Labels": {ENFORCEMENT_SIDECAR_ROLE_LABEL: ENFORCEMENT_SIDECAR_ROLE},
        },
        "HostConfig": {"NetworkMode": f"container:{_JOB_ID}", "ReadonlyRootfs": True},
        "NetworkSettings": {"Networks": {}},
        "Mounts": [],
    }


def _job_probe(**overrides: Any) -> ContainerProbe:
    values: dict[str, Any] = {
        "uid": 1001,
        "environment": ("PATH=/usr/bin", "MALFORMED_LINE"),
        "mountinfo": "100 1 0:40 / /home/user rw,nosuid,nodev - tmpfs tmpfs rw,size=512m",
        "policy_write_denied": True,
    }
    values.update(overrides)
    return ContainerProbe(**values)


def _sidecar_probe(**overrides: Any) -> ContainerProbe:
    values: dict[str, Any] = {
        "uid": 1001,
        "environment": ("PATH=/usr/bin",),
        "mountinfo": "100 1 0:40 / /home/user rw,nosuid,nodev - tmpfs tmpfs rw,size=512m",
        "policy_write_denied": None,
    }
    values.update(overrides)
    return ContainerProbe(**values)


def _inspect(**overrides: Any) -> EnforcementFloorReport:
    kwargs: dict[str, Any] = {
        "job_snapshot": _job_snapshot(),
        "sidecar_snapshot": _sidecar_snapshot(),
        "job_image_repo_digests": [_PINNED],
        "sidecar_image_repo_digests": [_PINNED],
        "pinned_image_ref": _PINNED,
        "job_probe": _job_probe(),
        "sidecar_probe": _sidecar_probe(),
        "secret_values": (_SECRET,),
    }
    kwargs.update(overrides)
    return inspect_enforcement_floor(**kwargs)


def _assert_only_missing(report: EnforcementFloorReport, property_name: str) -> None:
    assert report.missing() == (property_name,)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (_PINNED, True),
        ("postgres@sha256:" + "0" * 64, True),
        ("localhost:5000/team/image:tag@sha256:" + "f" * 64, True),
        (None, False),
        ("", False),
        ("postgres:16-alpine", False),
        ("postgres@sha256:" + "A" * 64, False),
        ("postgres@sha256:" + "a" * 63, False),
        ("postgres@sha256:" + "a" * 65, False),
        ("postgres@sha256:" + "g" * 64, False),
        (" " + _PINNED, False),
        (_PINNED + "\n", False),
        ("a@b@sha256:" + "a" * 64, False),
        ("postgres@sha512:" + "a" * 64, False),
        ("@sha256:" + "a" * 64, False),
    ],
    ids=[
        "pinned",
        "short-repo",
        "registry-port-tag-and-digest",
        "none",
        "empty",
        "tag-only",
        "uppercase-hex",
        "short-hex",
        "long-hex",
        "non-hex",
        "leading-space",
        "trailing-newline",
        "extra-at",
        "wrong-algorithm",
        "empty-repo",
    ],
)
def test_is_digest_pinned_image_ref(ref: str | None, expected: bool) -> None:
    assert is_digest_pinned_image_ref(ref) is expected


def test_assert_digest_pinned_runner_image_accepts_pinned_ref() -> None:
    assert_digest_pinned_runner_image(_PINNED)


def test_assert_digest_pinned_runner_image_rejects_tag_only_ref() -> None:
    with pytest.raises(ImageDigestPinRequiredError) as excinfo:
        assert_digest_pinned_runner_image("postgres:16-alpine")
    assert "postgres:16-alpine" in str(excinfo.value)


def test_sidecar_container_name() -> None:
    assert sidecar_container_name("farna-ws-abc") == "farna-ws-abc-enforcement"


def _build_sidecar_config(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "image_ref": _PINNED,
        "job_container_id": _JOB_ID,
        "labels": {"farna-control.run.id": "run-1"},
        "memory_mb": 256,
        "nano_cpus": 1_000_000_000,
        "user": docker_module._RUNNER_USER,
        "cap_drop": docker_module._CAP_DROP,
        "security_opt": docker_module._SECURITY_OPT,
        "tmpfs": {
            docker_module._TMPFS_WORKDIR: docker_module._TMPFS_WORKDIR_PRIVATE_SIZE,
            docker_module._TMPFS_TMP: docker_module._TMPFS_TMP_SIZE,
        },
    }
    kwargs.update(overrides)
    return build_enforcement_sidecar_config(**kwargs)


def test_build_enforcement_sidecar_config() -> None:
    config = _build_sidecar_config()
    assert config["Image"] == _PINNED
    assert config["Cmd"] == ["sleep", "infinity"]
    assert config["User"] == docker_module._RUNNER_USER
    assert config["Env"] == [
        f"{POLICY_BUNDLE_ID_ENV}={_PIN.bundle_id}",
        f"{POLICY_BUNDLE_VERSION_ENV}={_PIN.version}",
        f"{POLICY_BUNDLE_DIGEST_ENV}={_PIN.digest}",
    ]
    assert config["Labels"]["farna-control.run.id"] == "run-1"
    assert config["Labels"][ENFORCEMENT_SIDECAR_ROLE_LABEL] == ENFORCEMENT_SIDECAR_ROLE
    assert "Mounts" not in config
    assert "Binds" not in config["HostConfig"]
    assert "Mounts" not in config["HostConfig"]
    host = config["HostConfig"]
    assert host["AutoRemove"] is True
    assert host["Memory"] == 256 * 1024 * 1024
    assert host["NanoCpus"] == 1_000_000_000
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == docker_module._CAP_DROP
    assert host["SecurityOpt"] == docker_module._SECURITY_OPT
    assert host["NetworkMode"] == f"container:{_JOB_ID}"
    assert host["Tmpfs"][docker_module._TMPFS_WORKDIR] == docker_module._TMPFS_WORKDIR_PRIVATE_SIZE
    assert host["Tmpfs"][docker_module._TMPFS_TMP] == docker_module._TMPFS_TMP_SIZE


def test_build_enforcement_sidecar_config_role_label_wins() -> None:
    config = _build_sidecar_config(labels={ENFORCEMENT_SIDECAR_ROLE_LABEL: "spoofed"})
    assert config["Labels"][ENFORCEMENT_SIDECAR_ROLE_LABEL] == ENFORCEMENT_SIDECAR_ROLE


def test_build_enforcement_sidecar_config_rejects_tag_only_image() -> None:
    with pytest.raises(ImageDigestPinRequiredError):
        _build_sidecar_config(image_ref="postgres:16-alpine")


def test_build_enforcement_sidecar_config_rejects_blank_job_id() -> None:
    with pytest.raises(EnforcementSidecarError) as excinfo:
        _build_sidecar_config(job_container_id="  ")
    assert "job container id" in str(excinfo.value)


def test_inspect_enforcement_floor_positive_fixture() -> None:
    report = _inspect()
    assert report.job_container_present is True
    assert report.sidecar_present is True
    assert report.digest_match is True
    assert report.properties == tuple((name, True) for name in ENFORCEMENT_FLOOR_PROPERTIES)
    assert not report.missing()
    report.assert_floor()


def test_inspect_allows_single_allowlisted_host_workspace_bind() -> None:
    job = _job_snapshot()
    job["Mounts"] = [{"Type": "bind", "Source": "/srv/allowed-workspace", "Destination": "/workspace", "RW": True}]
    report = _inspect(job_snapshot=job)
    assert dict(report.properties)["restricted_mounts"] is True
    assert not report.missing()


def test_tag_only_ref_flips_only_immutable_image() -> None:
    tag_ref = "ghcr.io/farnalabs/farna-control/runner-opencode:latest"
    job = _job_snapshot()
    sidecar = _sidecar_snapshot()
    job["Config"]["Image"] = tag_ref
    sidecar["Config"]["Image"] = tag_ref
    report = _inspect(
        job_snapshot=job,
        sidecar_snapshot=sidecar,
        job_image_repo_digests=[tag_ref],
        sidecar_image_repo_digests=[tag_ref],
        pinned_image_ref=tag_ref,
    )
    assert report.digest_match is True
    _assert_only_missing(report, "immutable_image")


def test_job_config_image_mismatch_flips_digest_and_immutable() -> None:
    job = _job_snapshot()
    job["Config"]["Image"] = _OTHER_PINNED
    report = _inspect(job_snapshot=job)
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_sidecar_config_image_mismatch_flips_digest_and_immutable() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Config"]["Image"] = _OTHER_PINNED
    report = _inspect(sidecar_snapshot=sidecar)
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_pinned_ref_absent_from_job_repo_digests_flips_digest() -> None:
    report = _inspect(job_image_repo_digests=["other/repo@sha256:" + "0" * 64])
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_pinned_ref_absent_from_sidecar_repo_digests_flips_digest() -> None:
    report = _inspect(sidecar_image_repo_digests=["other/repo@sha256:" + "0" * 64])
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_image_id_mismatch_flips_digest() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Image"] = "sha256:" + "2" * 64
    report = _inspect(sidecar_snapshot=sidecar)
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_empty_pinned_ref_fails_digest_and_immutable() -> None:
    report = _inspect(pinned_image_ref="")
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_missing_image_id_flips_digest() -> None:
    job = _job_snapshot()
    sidecar = _sidecar_snapshot()
    job["Image"] = ""
    sidecar["Image"] = ""
    report = _inspect(job_snapshot=job, sidecar_snapshot=sidecar)
    assert report.digest_match is False
    _assert_only_missing(report, "immutable_image")


def test_sidecar_readonly_rootfs_false_flips_only_read_only_policy() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["HostConfig"]["ReadonlyRootfs"] = False
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "read_only_policy")


def test_sidecar_policy_bundle_digest_mismatch_flips_only_read_only_policy() -> None:
    sidecar = _sidecar_snapshot()
    env = list(sidecar["Config"]["Env"])
    env[2] = f"{POLICY_BUNDLE_DIGEST_ENV}=" + "0" * 64
    sidecar["Config"]["Env"] = env
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "read_only_policy")


def test_sidecar_missing_env_flips_only_read_only_policy() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Config"]["Env"] = None
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "read_only_policy")


def test_policy_write_not_denied_flips_only_read_only_policy() -> None:
    _assert_only_missing(_inspect(job_probe=_job_probe(policy_write_denied=False)), "read_only_policy")


def test_policy_write_unrecorded_flips_only_read_only_policy() -> None:
    _assert_only_missing(_inspect(job_probe=_job_probe(policy_write_denied=None)), "read_only_policy")


def test_job_user_zero_flips_only_non_root_execution() -> None:
    job = _job_snapshot()
    job["Config"]["User"] = "0:0"
    _assert_only_missing(_inspect(job_snapshot=job), "non_root_execution")


def test_root_user_name_flips_only_non_root_execution() -> None:
    job = _job_snapshot()
    job["Config"]["User"] = "root"
    _assert_only_missing(_inspect(job_snapshot=job), "non_root_execution")


def test_empty_user_flips_only_non_root_execution() -> None:
    job = _job_snapshot()
    job["Config"]["User"] = ""
    _assert_only_missing(_inspect(job_snapshot=job), "non_root_execution")


def test_non_numeric_user_flips_only_non_root_execution() -> None:
    job = _job_snapshot()
    job["Config"]["User"] = "nobody"
    _assert_only_missing(_inspect(job_snapshot=job), "non_root_execution")


def test_sidecar_user_zero_flips_only_non_root_execution() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Config"]["User"] = "0"
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "non_root_execution")


def test_job_probe_uid_zero_flips_only_non_root_execution() -> None:
    _assert_only_missing(_inspect(job_probe=_job_probe(uid=0)), "non_root_execution")


def test_sidecar_probe_uid_none_flips_only_non_root_execution() -> None:
    _assert_only_missing(_inspect(sidecar_probe=_sidecar_probe(uid=None)), "non_root_execution")


def test_job_snapshot_secret_value_flips_only_credentials() -> None:
    job = _job_snapshot()
    job["Config"]["Env"] = ["NEUTRAL_VAR=" + _SECRET]
    _assert_only_missing(_inspect(job_snapshot=job), "no_ambient_provider_credentials")


def test_sidecar_provider_env_name_flips_only_credentials() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Config"]["Env"] = [*sidecar["Config"]["Env"], "OPENCODE_API_KEY=sk-neutral-name"]
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "no_ambient_provider_credentials")


def test_probe_environment_secret_flips_only_credentials() -> None:
    report = _inspect(sidecar_probe=_sidecar_probe(environment=("NEUTRAL=" + _SECRET,)))
    _assert_only_missing(report, "no_ambient_provider_credentials")


def test_probe_mountinfo_secret_flips_only_credentials() -> None:
    report = _inspect(job_probe=_job_probe(mountinfo="/host/" + _SECRET + " /data rw"))
    _assert_only_missing(report, "no_ambient_provider_credentials")


def test_sidecar_network_mode_not_sharing_job_namespace_flips_only_mediated_egress() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["HostConfig"]["NetworkMode"] = "none"
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "mediated_egress")


def test_job_host_network_mode_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = "host"
    job["NetworkSettings"]["Networks"] = {"host": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_container_network_mode_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = "container:other"
    job["NetworkSettings"]["Networks"] = {"container:other": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_bridge_network_mode_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = "bridge"
    job["NetworkSettings"]["Networks"] = {"bridge": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_default_network_mode_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = "default"
    job["NetworkSettings"]["Networks"] = {"default": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_padded_network_mode_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = " modulo-runner-workspace "
    job["NetworkSettings"]["Networks"] = {" modulo-runner-workspace ": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_named_bridge_network_is_mediated_egress() -> None:
    job = _job_snapshot()
    job["HostConfig"]["NetworkMode"] = "modulo-runner-workspace"
    job["NetworkSettings"]["Networks"] = {"modulo-runner-workspace": {}}
    report = _inspect(job_snapshot=job)
    assert not report.missing()


def test_job_empty_attached_networks_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["NetworkSettings"]["Networks"] = {}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_attached_to_extra_network_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["NetworkSettings"]["Networks"] = {"none": {}, "bridge": {}}
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_missing_network_settings_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["NetworkSettings"] = None
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_sidecar_attached_network_flips_only_mediated_egress() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["NetworkSettings"]["Networks"] = {"none": {}}
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "mediated_egress")


def test_missing_job_container_id_flips_only_mediated_egress() -> None:
    job = _job_snapshot()
    job["Id"] = ""
    _assert_only_missing(_inspect(job_snapshot=job), "mediated_egress")


def test_job_mounts_missing_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = None
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_sidecar_mounts_missing_flips_only_restricted_mounts() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Mounts"] = None
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "restricted_mounts")


def test_sidecar_host_bind_flips_only_restricted_mounts() -> None:
    sidecar = _sidecar_snapshot()
    sidecar["Mounts"] = [{"Type": "bind", "Source": "/srv/data", "Destination": "/workspace"}]
    _assert_only_missing(_inspect(sidecar_snapshot=sidecar), "restricted_mounts")


def test_job_docker_sock_mount_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = [{"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"}]
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_job_host_root_bind_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = [{"Type": "bind", "Source": "/", "Destination": "/workspace"}]
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_job_empty_bind_source_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = [{"Type": "bind", "Source": "", "Destination": "/workspace"}]
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_job_non_allowlisted_bind_destination_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = [{"Type": "bind", "Source": "/srv/data", "Destination": "/data"}]
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_non_mapping_mount_flips_only_restricted_mounts() -> None:
    job = _job_snapshot()
    job["Mounts"] = ["not-a-mount"]
    _assert_only_missing(_inspect(job_snapshot=job), "restricted_mounts")


def test_probe_mountinfo_docker_sock_flips_only_restricted_mounts() -> None:
    report = _inspect(job_probe=_job_probe(mountinfo="/var/run/docker.sock /var/run/docker.sock rw"))
    _assert_only_missing(report, "restricted_mounts")


def test_sidecar_probe_mountinfo_docker_sock_flips_only_restricted_mounts() -> None:
    report = _inspect(sidecar_probe=_sidecar_probe(mountinfo="/var/run/docker.sock /var/run/docker.sock rw"))
    _assert_only_missing(report, "restricted_mounts")


def test_missing_sidecar_probe_leaves_sidecar_properties_missing() -> None:
    report = _inspect(sidecar_probe=None)
    assert report.missing() == (
        "non_root_execution",
        "no_ambient_provider_credentials",
        "restricted_mounts",
    )


def test_missing_job_snapshot_marks_presence_false_and_all_properties_missing() -> None:
    report = _inspect(job_snapshot=None)
    assert report.job_container_present is False
    assert report.sidecar_present is True
    assert report.digest_match is False
    assert report.missing() == ENFORCEMENT_FLOOR_PROPERTIES
    with pytest.raises(EnforcementFloorViolation) as excinfo:
        report.assert_floor()
    assert excinfo.value.missing == ENFORCEMENT_FLOOR_PROPERTIES
    assert "missing immutable_image" in str(excinfo.value)


def test_missing_sidecar_snapshot_marks_presence_false_and_all_properties_missing() -> None:
    report = _inspect(sidecar_snapshot=None)
    assert report.job_container_present is True
    assert report.sidecar_present is False
    assert report.digest_match is False
    assert report.missing() == ENFORCEMENT_FLOOR_PROPERTIES
    with pytest.raises(EnforcementFloorViolation) as excinfo:
        report.assert_floor()
    assert "enforcement floor violated: missing " in str(excinfo.value)


def test_missing_probes_leave_probe_dependent_properties_missing() -> None:
    report = _inspect(job_probe=None, sidecar_probe=None)
    assert report.job_container_present is True
    assert report.sidecar_present is True
    assert report.digest_match is True
    assert report.missing() == (
        "read_only_policy",
        "non_root_execution",
        "no_ambient_provider_credentials",
        "restricted_mounts",
    )
    with pytest.raises(EnforcementFloorViolation) as excinfo:
        report.assert_floor()
    assert "non_root_execution" in str(excinfo.value)


def test_enforcement_floor_violation_message_names_every_missing_property() -> None:
    violation = EnforcementFloorViolation(("non_root_execution", "restricted_mounts"))
    assert str(violation) == "enforcement floor violated: missing non_root_execution, restricted_mounts"
    assert violation.missing == ("non_root_execution", "restricted_mounts")


def test_job_snapshot_with_non_mapping_config_sections_fails_closed() -> None:
    job = _job_snapshot()
    job["Config"] = None
    job["HostConfig"] = None
    report = _inspect(job_snapshot=job)
    assert report.job_container_present is True
    assert "immutable_image" in report.missing()
    assert "non_root_execution" in report.missing()
    assert "mediated_egress" in report.missing()


class _FakeDockerError(Exception):
    status: int | None = None


@pytest.fixture(autouse=True)
def _fake_docker_error() -> Iterator[type[_FakeDockerError]]:
    with patch("farna.core.runtime_provider.docker.aiodocker.exceptions.DockerError", _FakeDockerError):
        yield _FakeDockerError


class _FakeContainer:
    def __init__(self, container_id: str) -> None:
        self.id = container_id
        self.start = AsyncMock()
        self.stop = AsyncMock()
        self.delete = AsyncMock()
        self.show = AsyncMock(return_value={"State": {"Status": "running"}})
        self.exec = AsyncMock()


def _lookup_error(status: int, message: str) -> _FakeDockerError:
    error = _FakeDockerError(message)
    error.status = status
    return error


def _container_lookup(mapping: dict[str, _FakeContainer]) -> Any:
    async def _get(container_id: str) -> _FakeContainer:
        if container_id in mapping:
            return mapping[container_id]
        raise _lookup_error(404, "no such container")

    return _get


def _provider_fixture() -> tuple[DockerRuntimeProvider, MagicMock, _FakeContainer, _FakeContainer]:
    job = _FakeContainer(_JOB_ID)
    sidecar = _FakeContainer(_SIDECAR_ID)
    client = MagicMock()
    client.close = AsyncMock()
    client.images.inspect = AsyncMock(return_value={"Id": "sha256:image"})
    client.images.pull = AsyncMock()
    client.containers = MagicMock()
    client.containers.create = AsyncMock(side_effect=[job, sidecar])
    client.containers.get = AsyncMock(side_effect=_container_lookup({_JOB_ID: job, _SIDECAR_ID: sidecar}))
    provider = DockerRuntimeProvider(docker_host="unix:///var/run/docker.sock")
    provider._client = client
    return provider, client, job, sidecar


def _sidecar_spec(**overrides: Any) -> WorkspaceSpec:
    fields: dict[str, Any] = {
        "environment_profile_id": uuid.uuid4(),
        "organisation_id": uuid.uuid4(),
        "image_ref": _PINNED,
        "resource_limits": {"memory_mb": 256},
        "egress_policy": "none",
        "enforcement_sidecar": True,
        "workspace_metadata": {"farna-control.run.id": "run-1"},
    }
    fields.update(overrides)
    return WorkspaceSpec(**fields)


async def test_create_workspace_enforcement_sidecar_starts_sidecar() -> None:
    provider, client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())

    assert client.containers.create.await_count == 2
    job_call = client.containers.create.await_args_list[0]
    sidecar_call = client.containers.create.await_args_list[1]
    assert job_call.kwargs["config"]["Image"] == _PINNED
    assert sidecar_call.kwargs["config"]["Image"] == _PINNED
    assert sidecar_call.kwargs["config"]["HostConfig"]["NetworkMode"] == f"container:{job.id}"
    assert sidecar_call.kwargs["config"]["User"] == docker_module._RUNNER_USER
    assert sidecar_call.kwargs["config"]["Labels"][ENFORCEMENT_SIDECAR_ROLE_LABEL] == ENFORCEMENT_SIDECAR_ROLE
    assert sidecar_call.kwargs["config"]["Labels"]["farna-control.run.id"] == "run-1"
    assert sidecar_call.kwargs["name"] == sidecar_container_name(job_call.kwargs["name"])
    job.start.assert_awaited_once()
    sidecar.start.assert_awaited_once()
    assert provider._workspaces[ref] == job.id
    assert provider.enforcement_sidecar_id(ref) == sidecar.id
    assert provider.enforcement_sidecar_id("unknown-ref") is None


async def test_create_workspace_without_enforcement_sidecar_creates_no_sidecar() -> None:
    provider, client, _job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec(enforcement_sidecar=False, image_ref="postgres:16-alpine"))

    assert client.containers.create.await_count == 1
    assert provider.enforcement_sidecar_id(ref) is None
    assert not provider._sidecars
    sidecar.start.assert_not_awaited()


async def test_create_workspace_tag_only_image_refused_before_any_container_create() -> None:
    provider, client, _job, _sidecar = _provider_fixture()
    with pytest.raises(ImageDigestPinRequiredError) as excinfo:
        await provider.create_workspace(_sidecar_spec(image_ref="postgres:16-alpine"))

    assert "postgres:16-alpine" in str(excinfo.value)
    client.containers.create.assert_not_awaited()
    client.images.inspect.assert_not_awaited()
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_create_failure_removes_job_container() -> None:
    provider, client, job, sidecar = _provider_fixture()
    client.containers.create.side_effect = [job, RuntimeError("sidecar create failed")]

    with pytest.raises(EnforcementSidecarError) as excinfo:
        await provider.create_workspace(_sidecar_spec())

    assert "sidecar create failed" in str(excinfo.value)
    job.delete.assert_awaited_once_with(force=True)
    sidecar.delete.assert_not_awaited()
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_start_failure_removes_sidecar_and_job() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    sidecar.start = AsyncMock(side_effect=RuntimeError("sidecar start failed"))

    with pytest.raises(EnforcementSidecarError) as excinfo:
        await provider.create_workspace(_sidecar_spec())

    assert "sidecar start failed" in str(excinfo.value)
    sidecar.delete.assert_awaited_once_with(force=True)
    job.delete.assert_awaited_once_with(force=True)
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_start_failure_with_delete_error_still_raises() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    sidecar.start = AsyncMock(side_effect=RuntimeError("sidecar start failed"))
    sidecar.delete = AsyncMock(side_effect=RuntimeError("sidecar delete failed"))

    with pytest.raises(EnforcementSidecarError) as excinfo:
        await provider.create_workspace(_sidecar_spec())

    assert "sidecar start failed" in str(excinfo.value)
    job.delete.assert_awaited_once_with(force=True)
    assert not provider._workspaces


async def test_create_workspace_sidecar_cancellation_cleans_partial_sidecar() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    sidecar.start = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await provider.create_workspace(_sidecar_spec())

    sidecar.delete.assert_awaited_once_with(force=True)
    job.delete.assert_awaited_once_with(force=True)
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_cancellation_swallows_job_removal_failure(caplog: pytest.LogCaptureFixture) -> None:
    provider, _client, _job, sidecar = _provider_fixture()
    sidecar.start = AsyncMock(side_effect=asyncio.CancelledError())
    remove = AsyncMock(side_effect=RuntimeError("remove failed"))
    provider._remove_container = remove

    with pytest.raises(asyncio.CancelledError):
        await provider.create_workspace(_sidecar_spec())

    remove.assert_awaited_once()
    assert "Failed to remove job container" in caplog.text
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_config_build_failure_removes_job_container() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    with patch("farna.core.runtime_provider.docker.build_enforcement_sidecar_config", side_effect=RuntimeError("config boom")), pytest.raises(EnforcementSidecarError) as excinfo:
        await provider.create_workspace(_sidecar_spec())

    assert "config boom" in str(excinfo.value)
    job.delete.assert_awaited_once_with(force=True)
    sidecar.delete.assert_not_awaited()
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_sidecar_config_build_sidecar_error_propagates() -> None:
    provider, _client, job, _sidecar = _provider_fixture()
    with patch("farna.core.runtime_provider.docker.build_enforcement_sidecar_config", side_effect=ImageDigestPinRequiredError("bad pin")), pytest.raises(ImageDigestPinRequiredError, match="bad pin"):
        await provider.create_workspace(_sidecar_spec())

    job.delete.assert_awaited_once_with(force=True)
    assert not provider._workspaces
    assert not provider._sidecars


async def test_create_workspace_unexpected_sidecar_setup_exception_cleans_up_job() -> None:
    provider, _client, job, _sidecar = _provider_fixture()
    provider._create_enforcement_sidecar = AsyncMock(side_effect=RuntimeError("unexpected boom"))

    with pytest.raises(RuntimeError, match="unexpected boom"):
        await provider.create_workspace(_sidecar_spec())

    job.delete.assert_awaited_once_with(force=True)
    assert not provider._workspaces
    assert not provider._sidecars


async def test_destroy_workspace_removes_enforcement_sidecar_and_job() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())
    delete_order: list[str] = []
    sidecar.delete = AsyncMock(side_effect=lambda *args, **kwargs: delete_order.append("sidecar"))
    job.delete = AsyncMock(side_effect=lambda *args, **kwargs: delete_order.append("job"))

    await provider.destroy_workspace(ref)

    assert delete_order == ["sidecar", "job"]
    sidecar.stop.assert_awaited_once()
    sidecar.delete.assert_awaited_once_with(force=True)
    job.stop.assert_awaited_once()
    job.delete.assert_awaited_once_with(force=True)
    assert not provider._sidecars
    assert not provider._workspaces
    assert provider.enforcement_sidecar_id(ref) is None


async def test_destroy_workspace_sidecar_already_gone_is_graceful() -> None:
    provider, client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())

    async def _get(container_id: str) -> _FakeContainer:
        if container_id == sidecar.id:
            raise _lookup_error(404, "no such container")
        return job

    client.containers.get.side_effect = _get

    await provider.destroy_workspace(ref)

    job.delete.assert_awaited_once_with(force=True)
    assert not provider._sidecars


async def test_destroy_workspace_sidecar_resolve_non_404_error_is_graceful() -> None:
    provider, client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())

    async def _get(container_id: str) -> _FakeContainer:
        if container_id == sidecar.id:
            raise _lookup_error(500, "daemon error")
        return job

    client.containers.get.side_effect = _get

    await provider.destroy_workspace(ref)

    job.delete.assert_awaited_once_with(force=True)
    assert not provider._sidecars


async def test_destroy_workspace_sidecar_resolve_generic_error_is_graceful() -> None:
    provider, client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())

    async def _get(container_id: str) -> _FakeContainer:
        if container_id == sidecar.id:
            raise RuntimeError("connection reset")
        return job

    client.containers.get.side_effect = _get

    await provider.destroy_workspace(ref)

    job.delete.assert_awaited_once_with(force=True)
    assert not provider._sidecars


async def test_destroy_workspace_sidecar_stop_failure_still_deletes_sidecar() -> None:
    provider, _client, job, sidecar = _provider_fixture()
    ref = await provider.create_workspace(_sidecar_spec())
    sidecar.stop = AsyncMock(side_effect=RuntimeError("already stopped"))

    await provider.destroy_workspace(ref)

    sidecar.delete.assert_awaited_once_with(force=True)
    job.delete.assert_awaited_once_with(force=True)
    assert not provider._sidecars
