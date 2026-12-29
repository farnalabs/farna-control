"""Unit tests for the out-of-process sandbox floor contract (FLOOR-02)."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from farna.core.sandbox_floor import (
    ROLE_JOB,
    ROLE_SIDECAR,
    SANDBOX_FLOOR_ERROR_CODE,
    SANDBOX_FLOOR_NON_ROOT_GID,
    SANDBOX_FLOOR_NON_ROOT_UID,
    SANDBOX_FLOOR_NON_ROOT_USER,
    SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
    SANDBOX_FLOOR_POLICY_BUNDLE_SHA256,
    SANDBOX_FLOOR_PROPERTIES,
    SANDBOX_FLOOR_SCOPE_LIMIT,
    SANDBOX_FLOOR_TMPFS_DESTINATIONS,
    ContainerFloorProbes,
    DirectEgressProbeOutcome,
    FloorMount,
    FloorNetworkSpec,
    FloorPropertyResult,
    SandboxFloorProperty,
    SandboxFloorReport,
    SandboxFloorSpec,
    SandboxFloorViolation,
    StartedSandboxFloor,
    assert_floor_met,
    build_job_container_spec,
    build_sandbox_floor_spec,
    inspect_sandbox_floor,
    parse_direct_egress_probe_output,
    start_sandbox_floor,
    stop_sandbox_floor,
    validate_sandbox_floor_spec,
)
from farna.policy_bundle_pin import BAKED_CONTROL_PLANE_POLICY_BUNDLE

_IMAGE_DIGEST = "sha256:" + "a" * 64
_IMAGE_REF = "redis@sha256:" + "b" * 64
_NETWORK = "farna-floor-test"
_HOST_BUNDLE = "/var/lib/farna/policy/policy-bundle.json"
_SECRET = "sk-unit-floor-provider-secret"
_MOUNTINFO = f"1 0 0:1 / / ro,relatime - overlay overlay rw\n2 1 8:1 /host-bundle {SANDBOX_FLOOR_POLICY_BUNDLE_PATH} ro,relatime - ext4 /dev/sda1 rw\n"


def _build_spec(policy_bundle_host_path: str = _HOST_BUNDLE) -> SandboxFloorSpec:
    return build_sandbox_floor_spec(
        network_name=_NETWORK,
        image_ref=_IMAGE_REF,
        image_digest=_IMAGE_DIGEST,
        policy_bundle_host_path=policy_bundle_host_path,
        job_environment={"SAFE_VAR": "value"},
        forbidden_secret_values=(_SECRET,),
    )


def _snapshot(container_id: str, *, host_bundle: str = _HOST_BUNDLE) -> dict[str, Any]:
    return {
        "Id": container_id,
        "Image": _IMAGE_DIGEST,
        "Config": {
            "Image": _IMAGE_REF,
            "User": SANDBOX_FLOOR_NON_ROOT_USER,
            "Env": ["SAFE_VAR=value", "PATH=/usr/bin"],
        },
        "HostConfig": {
            "ReadonlyRootfs": True,
            "NetworkMode": _NETWORK,
            "Binds": [f"{host_bundle}:{SANDBOX_FLOOR_POLICY_BUNDLE_PATH}:ro"],
            "Tmpfs": {"/tmp": "size=32m,mode=1777", "/home/user": "size=32m,mode=0700,uid=1001,gid=1001"},
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": host_bundle,
                "Destination": SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
                "Mode": "ro",
                "RW": False,
            }
        ],
        "NetworkSettings": {"Networks": {_NETWORK: {"NetworkID": "net-1"}}},
    }


def _probes() -> ContainerFloorProbes:
    return ContainerFloorProbes(
        id_uid=SANDBOX_FLOOR_NON_ROOT_UID,
        id_gid=SANDBOX_FLOOR_NON_ROOT_GID,
        proc1_environ_lines=("SAFE_VAR=value", "PATH=/usr/bin"),
        mountinfo=_MOUNTINFO,
        root_write_blocked=True,
        policy_write_blocked=True,
        policy_bundle_sha256=SANDBOX_FLOOR_POLICY_BUNDLE_SHA256,
        direct_egress_outcome=DirectEgressProbeOutcome.BLOCKED,
    )


def _network(job_id: str, sidecar_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "Name": _NETWORK,
        "Internal": True,
        "Containers": {job_id: {}, sidecar_id: {}},
    }
    payload.update(overrides)
    return payload


def _inspect(
    *,
    spec: SandboxFloorSpec | None = None,
    job_snapshot: dict[str, Any] | None = None,
    job_probes: ContainerFloorProbes | None = None,
    sidecar_snapshot: dict[str, Any] | None = None,
    sidecar_probes: ContainerFloorProbes | None = None,
    network_snapshot: dict[str, Any] | None = None,
    secret_values: tuple[str, ...] = (_SECRET,),
) -> SandboxFloorReport:
    resolved_job_snapshot = job_snapshot if job_snapshot is not None else _snapshot("job-1")
    resolved_sidecar_snapshot = sidecar_snapshot if sidecar_snapshot is not None else _snapshot("sidecar-1")
    return inspect_sandbox_floor(
        spec=spec if spec is not None else _build_spec(),
        job_snapshot=resolved_job_snapshot,
        job_probes=job_probes if job_probes is not None else _probes(),
        sidecar_snapshot=resolved_sidecar_snapshot,
        sidecar_probes=sidecar_probes if sidecar_probes is not None else _probes(),
        network_snapshot=network_snapshot if network_snapshot is not None else _network("job-1", "sidecar-1"),
        secret_values=secret_values,
    )


def _mutated_job_spec(**changes: Any) -> SandboxFloorSpec:
    base = _build_spec()
    return replace(base, job=replace(base.job, **changes))


def _mutated_sidecar_spec(**changes: Any) -> SandboxFloorSpec:
    base = _build_spec()
    return replace(base, sidecar=replace(base.sidecar, **changes))


# ---------------------------------------------------------------------------
# Vocabulary, scope limit and spec construction
# ---------------------------------------------------------------------------


def test_vocabulary_is_the_closed_six_property_floor_and_scope_is_limited() -> None:
    expected = (
        "immutable_image",
        "read_only_policy",
        "non_root_execution",
        "no_ambient_provider_credentials",
        "mediated_egress",
        "restricted_mounts",
    )
    assert expected == SANDBOX_FLOOR_PROPERTIES
    assert len(SandboxFloorProperty) == 6
    assert "not a claim about host compromise" in SANDBOX_FLOOR_SCOPE_LIMIT
    assert "not a claim about host compromise" in _inspect().scope_limit
    assert hashlib.sha256(BAKED_CONTROL_PLANE_POLICY_BUNDLE).hexdigest() == SANDBOX_FLOOR_POLICY_BUNDLE_SHA256
    error = SandboxFloorViolation("immutable_image", "mutable tag", ROLE_JOB)
    assert error.error_code == SANDBOX_FLOOR_ERROR_CODE
    assert error.missing_property == "immutable_image"
    assert error.role == ROLE_JOB
    assert "immutable_image" in str(error)


def test_parse_direct_egress_probe_output_distinguishes_blocked_allowed_and_probe_error() -> None:
    assert parse_direct_egress_probe_output("EGRESS_ALLOWED\n") is DirectEgressProbeOutcome.ALLOWED
    assert parse_direct_egress_probe_output("EGRESS_BLOCKED\n") is DirectEgressProbeOutcome.BLOCKED
    assert parse_direct_egress_probe_output("EGRESS_PROBE_ERROR\n") is DirectEgressProbeOutcome.PROBE_ERROR
    assert parse_direct_egress_probe_output("") is DirectEgressProbeOutcome.PROBE_ERROR
    assert parse_direct_egress_probe_output("unexpected output") is DirectEgressProbeOutcome.PROBE_ERROR


def test_build_specs_produce_floor_compliant_create_configs() -> None:
    spec = _build_spec()
    assert spec.network.internal is True
    assert spec.job.role == ROLE_JOB
    assert spec.sidecar.role == ROLE_SIDECAR
    assert spec.job.mounts == spec.sidecar.mounts
    assert not spec.sidecar.environment

    job_config = spec.job.create_config()
    assert job_config["Image"] == _IMAGE_REF
    assert job_config["User"] == SANDBOX_FLOOR_NON_ROOT_USER
    assert job_config["Env"] == ["SAFE_VAR=value"]
    assert job_config["Labels"]["farna.sandbox.floor"] == "enforced"
    assert job_config["Labels"]["farna.sandbox.role"] == ROLE_JOB
    host_config = job_config["HostConfig"]
    assert host_config["ReadonlyRootfs"] is True
    assert host_config["NetworkMode"] == _NETWORK
    assert host_config["CapDrop"] == ["ALL"]
    assert host_config["Binds"] == [f"{_HOST_BUNDLE}:{SANDBOX_FLOOR_POLICY_BUNDLE_PATH}:ro"]
    assert set(host_config["Tmpfs"]) == SANDBOX_FLOOR_TMPFS_DESTINATIONS

    rw_spec = replace(
        spec.job,
        mounts=(FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source=_HOST_BUNDLE, read_only=False),),
    )
    rw_config = rw_spec.create_config()
    assert rw_config["HostConfig"]["Binds"] == [f"{_HOST_BUNDLE}:{SANDBOX_FLOOR_POLICY_BUNDLE_PATH}:rw"]


def test_build_job_container_spec_accepts_an_environment() -> None:
    spec = build_job_container_spec(
        image_ref=_IMAGE_REF,
        image_digest=_IMAGE_DIGEST,
        network_name=_NETWORK,
        policy_bundle_host_path=_HOST_BUNDLE,
        environment={"FARNA_CONTROL_SANDBOX": "1"},
    )
    assert spec.environment == {"FARNA_CONTROL_SANDBOX": "1"}
    assert spec.role == ROLE_JOB
    assert spec.policy_bundle_host_path == _HOST_BUNDLE


# ---------------------------------------------------------------------------
# Start-time enforcement (refuse a violating spec)
# ---------------------------------------------------------------------------


def test_validate_accepts_a_floor_spec() -> None:
    assert validate_sandbox_floor_spec(_build_spec()) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"image_ref": "redis:8-alpine"},
        {"image_digest": "not-a-digest"},
    ],
    ids=["mutable-tag", "bad-digest"],
)
def test_validation_refuses_immutable_image_violations(changes: dict[str, Any]) -> None:
    with pytest.raises(SandboxFloorViolation, match="immutable_image") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(**changes))
    assert exc.value.missing_property == "immutable_image"
    assert exc.value.role == ROLE_JOB


@pytest.mark.parametrize(
    "changes",
    [
        {"read_only_rootfs": False},
        {"policy_bundle_digest": "0" * 64},
        {"policy_bundle_sha256": "0" * 64},
        {"mounts": ()},
        {
            "mounts": (
                FloorMount(
                    destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
                    source=_HOST_BUNDLE,
                    read_only=False,
                ),
            )
        },
    ],
    ids=["rootfs-writable", "digest-mismatch", "checksum-mismatch", "bundle-unmounted", "bundle-writable"],
)
def test_validation_refuses_read_only_policy_violations(changes: dict[str, Any]) -> None:
    with pytest.raises(SandboxFloorViolation, match="read_only_policy") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(**changes))
    assert exc.value.missing_property == "read_only_policy"


@pytest.mark.parametrize(
    "changes",
    [
        {"allow_root_user": True},
        {"user": "0:0"},
    ],
    ids=["allow-root", "root-user"],
)
def test_validation_refuses_non_root_execution_violations(changes: dict[str, Any]) -> None:
    with pytest.raises(SandboxFloorViolation, match="non_root_execution") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(**changes))
    assert exc.value.missing_property == "non_root_execution"


@pytest.mark.parametrize(
    "environment",
    [
        {"OPENAI_API_KEY": "sk-provider-key"},
        {"NEUTRAL_VAR": _SECRET},
    ],
    ids=["provider-env-name", "seeded-secret-value"],
)
def test_validation_refuses_ambient_provider_credentials(environment: dict[str, str]) -> None:
    with pytest.raises(SandboxFloorViolation, match="no_ambient_provider_credentials") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(environment=environment))
    assert exc.value.missing_property == "no_ambient_provider_credentials"


def test_validation_refuses_a_non_internal_network() -> None:
    spec = replace(_build_spec(), network=FloorNetworkSpec(name=_NETWORK, internal=False))
    with pytest.raises(SandboxFloorViolation, match="mediated_egress") as exc:
        validate_sandbox_floor_spec(spec)
    assert exc.value.missing_property == "mediated_egress"


def test_validation_refuses_a_container_on_a_different_network() -> None:
    with pytest.raises(SandboxFloorViolation, match="mediated_egress") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(network_name="other-network"))
    assert exc.value.missing_property == "mediated_egress"


@pytest.mark.parametrize(
    "changes",
    [
        {
            "mounts": (
                FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source=_HOST_BUNDLE, read_only=True),
                FloorMount(destination="/var/run/docker.sock", source="/var/run/docker.sock", read_only=True),
            )
        },
        {
            "mounts": (
                FloorMount(destination="/var/run/docker.sock", source="/var/run/docker.sock", read_only=True),
                FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source=_HOST_BUNDLE, read_only=True),
            )
        },
        {"policy_bundle_host_path": "/", "mounts": (FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source="/", read_only=True),)},
        {"mounts": (FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source=_HOST_BUNDLE, read_only=True, mount_type="volume"),)},
        {"mounts": (FloorMount(destination=SANDBOX_FLOOR_POLICY_BUNDLE_PATH, source="/other/host/file", read_only=True),)},
        {
            "policy_bundle_path": "/",
            "mounts": (FloorMount(destination="/", source=_HOST_BUNDLE, read_only=True),),
        },
        {"tmpfs": {"/var/lib/extra": "size=32m"}},
        {"tmpfs": {"/tmp": "size=32m", "/data": "size=32m"}},
    ],
    ids=[
        "docker-socket-first",
        "docker-socket-after-bundle",
        "host-root",
        "non-bind",
        "source-mismatch",
        "root-destination",
        "forbidden-tmpfs-only",
        "forbidden-tmpfs-alongside-allowed",
    ],
)
def test_validation_refuses_restricted_mounts_violations(changes: dict[str, Any]) -> None:
    with pytest.raises(SandboxFloorViolation, match="restricted_mounts") as exc:
        validate_sandbox_floor_spec(_mutated_job_spec(**changes))
    assert exc.value.missing_property == "restricted_mounts"


def test_validation_reports_a_mount_destination_mismatch() -> None:
    spec = _mutated_job_spec(mounts=(FloorMount(destination="/host", source=_HOST_BUNDLE, read_only=True),))
    with pytest.raises(SandboxFloorViolation, match="read_only_policy"):
        validate_sandbox_floor_spec(spec)
    assert _inspect(job_snapshot={**_snapshot("job-1"), "Mounts": [{"Destination": "/host"}]}).met is False


def test_validation_checks_the_sidecar_spec_too() -> None:
    with pytest.raises(SandboxFloorViolation, match="non_root_execution") as exc:
        validate_sandbox_floor_spec(_mutated_sidecar_spec(user="0:0"))
    assert exc.value.missing_property == "non_root_execution"
    assert exc.value.role == ROLE_SIDECAR


# ---------------------------------------------------------------------------
# Live inspection: positive and negative property cases
# ---------------------------------------------------------------------------


def _assert_fails_naming(report: SandboxFloorReport, prop: str) -> None:
    missing = report.missing
    assert missing
    assert missing[0].property == prop
    assert prop in report.missing_properties
    with pytest.raises(SandboxFloorViolation, match=prop) as exc:
        assert_floor_met(report)
    assert exc.value.missing_property == prop


def test_inspect_reports_every_property_met_for_both_containers() -> None:
    report = _inspect()
    assert report.met is True
    assert len(report.results) == 12
    assert [result.property for result in report.results] == list(SANDBOX_FLOOR_PROPERTIES) * 2
    assert {result.container_role for result in report.results} == {ROLE_JOB, ROLE_SIDECAR}
    assert not report.missing
    assert not report.missing_properties
    assert_floor_met(report)


def test_assert_floor_met_refuses_an_empty_report() -> None:
    empty = SandboxFloorReport(results=())
    assert empty.met is False
    assert not empty.missing
    with pytest.raises(SandboxFloorViolation) as exc:
        assert_floor_met(empty)
    assert "floor inspection report is empty" in str(exc.value)


def test_assert_floor_met_lists_each_missing_property_once() -> None:
    report = SandboxFloorReport(
        results=(
            FloorPropertyResult(container_role=ROLE_JOB, property="immutable_image", met=False, detail="job detail"),
            FloorPropertyResult(container_role=ROLE_SIDECAR, property="immutable_image", met=False, detail="sidecar detail"),
        )
    )
    with pytest.raises(SandboxFloorViolation) as exc:
        assert_floor_met(report)
    message = str(exc.value)
    assert "(missing: immutable_image)" in message
    assert "immutable_image, immutable_image" not in message


def test_inspect_fails_immutable_image_for_each_mismatch() -> None:
    for config_image, image_id in (
        ("redis:8-alpine", _IMAGE_DIGEST),
        ("redis@sha256:" + "c" * 64, _IMAGE_DIGEST),
        (None, _IMAGE_DIGEST),
        (_IMAGE_REF, "sha256:" + "d" * 64),
    ):
        snapshot = _snapshot("job-1")
        snapshot["Config"]["Image"] = config_image
        snapshot["Image"] = image_id
        _assert_fails_naming(_inspect(job_snapshot=snapshot), "immutable_image")


def test_inspect_fails_read_only_policy_for_each_mismatch() -> None:
    snapshot = _snapshot("job-1")
    snapshot["HostConfig"]["ReadonlyRootfs"] = False
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "read_only_policy")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"] = []
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "read_only_policy")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"][0]["RW"] = True
    snapshot["Mounts"][0]["Mode"] = "rw"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "read_only_policy")

    _assert_fails_naming(_inspect(job_probes=replace(_probes(), root_write_blocked=False)), "read_only_policy")
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), policy_write_blocked=False)), "read_only_policy")
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), policy_bundle_sha256="0" * 64)), "read_only_policy")


def test_inspect_pins_the_baked_bundle_when_a_spec_checksum_is_mutated() -> None:
    mutated_checksum = "0" * 64
    spec = _mutated_job_spec(policy_bundle_sha256=mutated_checksum)
    probes = replace(_probes(), policy_bundle_sha256=mutated_checksum)
    report = _inspect(spec=spec, job_probes=probes)
    assert report.met is False
    _assert_fails_naming(report, "read_only_policy")


def test_inspect_fails_non_root_execution_for_config_and_probe_mismatches() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Config"]["User"] = "0:0"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "non_root_execution")
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), id_uid=0)), "non_root_execution")
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), id_gid=0)), "non_root_execution")


def test_inspect_fails_no_ambient_credentials_for_env_and_probe_leaks() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Config"]["Env"] = ["SAFE_VAR=value", "OPENAI_API_KEY=sk-provider-key"]
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "no_ambient_provider_credentials")

    probes = replace(_probes(), proc1_environ_lines=("SAFE_VAR=value", f"NEUTRAL_VAR={_SECRET}"))
    _assert_fails_naming(_inspect(job_probes=probes), "no_ambient_provider_credentials")

    _assert_fails_naming(_inspect(job_probes=replace(_probes(), proc1_environ_lines=())), "no_ambient_provider_credentials")


def test_inspect_no_ambient_credentials_checks_config_env_when_process_env_shadows_key() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Config"]["Env"] = ["SAFE_VAR=value", f"NEUTRAL_VAR={_SECRET}"]
    probes = replace(_probes(), proc1_environ_lines=("SAFE_VAR=value", "NEUTRAL_VAR=clean"))
    _assert_fails_naming(_inspect(job_snapshot=snapshot, job_probes=probes), "no_ambient_provider_credentials")


def test_inspect_honours_a_spec_declared_forbidden_secret_without_a_caller_argument() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Config"]["Env"] = ["SAFE_VAR=value", f"NEUTRAL_VAR={_SECRET}"]
    report = _inspect(job_snapshot=snapshot, secret_values=())
    assert report.met is False
    _assert_fails_naming(report, "no_ambient_provider_credentials")


def test_inspect_tolerates_malformed_config_env_entries_when_process_env_is_clean() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Config"]["Env"] = "not-a-list"
    assert _inspect(job_snapshot=snapshot).met is True

    snapshot = _snapshot("job-1")
    snapshot["Config"]["Env"] = ["NO_EQUALS", 123, "SAFE_VAR=value"]
    assert _inspect(job_snapshot=snapshot).met is True


def test_inspect_fails_mediated_egress_for_network_and_probe_mismatches() -> None:
    snapshot = _snapshot("job-1")
    snapshot["NetworkSettings"]["Networks"] = {_NETWORK: {}, "extra-network": {}}
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "mediated_egress")

    snapshot = _snapshot("job-1")
    snapshot["NetworkSettings"]["Networks"] = {}
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "mediated_egress")

    _assert_fails_naming(
        _inspect(network_snapshot=_network("job-1", "sidecar-1", Name="other-network")),
        "mediated_egress",
    )
    _assert_fails_naming(
        _inspect(network_snapshot=_network("job-1", "sidecar-1", Internal=False)),
        "mediated_egress",
    )
    _assert_fails_naming(
        _inspect(network_snapshot={"Name": _NETWORK, "Internal": True, "Containers": "not-a-mapping"}),
        "mediated_egress",
    )
    _assert_fails_naming(
        _inspect(network_snapshot=_network("job-1", "sidecar-1", Containers={"job-1": {}, "sidecar-1": {}, "other": {}})),
        "mediated_egress",
    )
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), direct_egress_outcome=DirectEgressProbeOutcome.ALLOWED)), "mediated_egress")
    _assert_fails_naming(_inspect(job_probes=replace(_probes(), direct_egress_outcome=DirectEgressProbeOutcome.PROBE_ERROR)), "mediated_egress")


@pytest.mark.parametrize(
    ("job_id", "sidecar_id", "network_ids"),
    [
        ("job-1", "job-1", ("job-1",)),
        ("", "sidecar-1", ("", "sidecar-1")),
        ("job-1", "", ("job-1", "")),
        ("", "", ("",)),
    ],
    ids=["duplicated-snapshot", "empty-job-id", "empty-sidecar-id", "both-empty"],
)
def test_inspect_fails_mediated_egress_unless_job_and_sidecar_ids_are_distinct_and_present(
    job_id: str,
    sidecar_id: str,
    network_ids: tuple[str, ...],
) -> None:
    network_snapshot = {"Name": _NETWORK, "Internal": True, "Containers": {container_id: {} for container_id in network_ids}}
    report = inspect_sandbox_floor(
        spec=_build_spec(),
        job_snapshot=_snapshot(job_id),
        job_probes=_probes(),
        sidecar_snapshot=_snapshot(sidecar_id),
        sidecar_probes=_probes(),
        network_snapshot=network_snapshot,
    )
    assert report.met is False
    _assert_fails_naming(report, "mediated_egress")


def _assert_sidecar_only_violation(report: SandboxFloorReport, prop: str) -> None:
    assert report.met is False
    assert {result.container_role for result in report.missing} == {ROLE_SIDECAR}
    assert {result.property for result in report.missing} == {prop}
    assert all(result.met for result in report.results if result.container_role == ROLE_JOB)
    _assert_fails_naming(report, prop)


def test_inspect_reports_sidecar_only_violations_for_the_sidecar_role() -> None:
    immutable = _snapshot("sidecar-1")
    immutable["Image"] = "sha256:" + "d" * 64
    _assert_sidecar_only_violation(_inspect(sidecar_snapshot=immutable), "immutable_image")

    _assert_sidecar_only_violation(
        _inspect(sidecar_probes=replace(_probes(), policy_bundle_sha256="0" * 64)),
        "read_only_policy",
    )
    _assert_sidecar_only_violation(
        _inspect(sidecar_probes=replace(_probes(), proc1_environ_lines=("SAFE_VAR=value", f"NEUTRAL_VAR={_SECRET}"))),
        "no_ambient_provider_credentials",
    )
    _assert_sidecar_only_violation(
        _inspect(sidecar_probes=replace(_probes(), direct_egress_outcome=DirectEgressProbeOutcome.ALLOWED)),
        "mediated_egress",
    )
    restricted = _snapshot("sidecar-1")
    restricted["Mounts"][0]["Source"] = "/other/host/file"
    _assert_sidecar_only_violation(_inspect(sidecar_snapshot=restricted), "restricted_mounts")


def test_inspect_fails_restricted_mounts_for_extra_and_misconfigured_mounts() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Mounts"].append({"Type": "volume", "Source": "/var/lib/docker/volumes/x", "Destination": "/data"})
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"][0]["Type"] = "volume"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"][0]["Source"] = "/other/host/file"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["HostConfig"]["Binds"] = [f"{_HOST_BUNDLE}:{SANDBOX_FLOOR_POLICY_BUNDLE_PATH}:ro", "/extra:/extra:ro"]
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    probes = replace(_probes(), mountinfo=_MOUNTINFO + "3 1 8:1 /x /var/run/docker.sock rw - ext4 /dev/sda1 rw\n")
    _assert_fails_naming(_inspect(job_probes=probes), "restricted_mounts")

    probes = replace(_probes(), mountinfo="")
    _assert_fails_naming(_inspect(job_probes=probes), "restricted_mounts")

    probes = replace(
        _probes(),
        mountinfo=f"2 1 8:1 /host-bundle {SANDBOX_FLOOR_POLICY_BUNDLE_PATH} rw,relatime - ext4 /dev/sda1 rw\n",
    )
    _assert_fails_naming(_inspect(job_probes=probes), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"][0]["Destination"] = "/host"
    report = _inspect(job_snapshot=snapshot)
    assert "restricted_mounts" in report.missing_properties

    snapshot = _snapshot("job-1")
    snapshot["Mounts"][0]["RW"] = True
    report = _inspect(job_snapshot=snapshot)
    assert "restricted_mounts" in report.missing_properties

    snapshot = _snapshot("job-1")
    snapshot["HostConfig"]["Tmpfs"]["/var/lib/extra"] = "size=32m"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["HostConfig"]["Tmpfs"] = "not-a-mapping"
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    del snapshot["HostConfig"]["Tmpfs"]
    assert _inspect(job_snapshot=snapshot).met is True


def test_inspect_allows_tmpfs_mounts_at_the_fixed_destinations() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Mounts"].extend(
        [
            {"Type": "tmpfs", "Source": "", "Destination": "/tmp", "Mode": "", "RW": True},
            {"Type": "tmpfs", "Source": "", "Destination": "/home/user", "Mode": "", "RW": True},
        ]
    )
    assert _inspect(job_snapshot=snapshot).met is True


def test_inspect_fails_tmpfs_mounts_at_other_destinations() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Mounts"].append({"Type": "tmpfs", "Source": "", "Destination": "/var/lib/data", "Mode": "", "RW": True})
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")

    snapshot = _snapshot("job-1")
    snapshot["Mounts"].append({"Type": "tmpfs", "Source": "", "Destination": None, "Mode": "", "RW": True})
    _assert_fails_naming(_inspect(job_snapshot=snapshot), "restricted_mounts")


def test_inspect_mountinfo_parser_ignores_malformed_lines() -> None:
    probes = replace(_probes(), mountinfo="short\n" + _MOUNTINFO)
    assert _inspect(job_probes=probes).met is True


def test_inspect_treats_non_list_mounts_as_no_mounts() -> None:
    snapshot = _snapshot("job-1")
    snapshot["Mounts"] = "not-a-list"
    report = _inspect(job_snapshot=snapshot)
    assert report.met is False
    assert "restricted_mounts" in report.missing_properties


def test_inspect_reports_missing_properties_for_a_malformed_snapshot() -> None:
    malformed: dict[str, Any] = {
        "Id": 123,
        "Config": {"Env": "not-a-list"},
        "Mounts": ["not-a-mount"],
    }
    probes = ContainerFloorProbes(
        id_uid=None,
        id_gid=None,
        proc1_environ_lines=(),
        mountinfo="",
        root_write_blocked=False,
        policy_write_blocked=False,
        policy_bundle_sha256=None,
        direct_egress_outcome=DirectEgressProbeOutcome.PROBE_ERROR,
    )
    report = inspect_sandbox_floor(
        spec=_build_spec(),
        job_snapshot=malformed,
        job_probes=probes,
        sidecar_snapshot=malformed,
        sidecar_probes=probes,
        network_snapshot={},
    )
    assert report.met is False
    assert len(report.missing) == 12
    assert set(report.missing_properties) == set(SANDBOX_FLOOR_PROPERTIES)
    with pytest.raises(SandboxFloorViolation, match="immutable_image"):
        assert_floor_met(report)


def test_expected_peer_ids_are_the_job_and_sidecar_container_ids() -> None:
    report = inspect_sandbox_floor(
        spec=_build_spec(),
        job_snapshot=_snapshot("job-1"),
        job_probes=_probes(),
        sidecar_snapshot=_snapshot("sidecar-1"),
        sidecar_probes=_probes(),
        network_snapshot=_network("job-1", "sidecar-1", Containers={"job-1": {}, "sidecar-1": {}}),
    )
    assert report.met is True


# ---------------------------------------------------------------------------
# Launcher and cleanup (fake Docker client, no Docker daemon)
# ---------------------------------------------------------------------------


class _DockerNotFoundError(Exception):
    status = 404


class _FakeContainer:
    def __init__(
        self,
        container_id: str,
        *,
        start_error: BaseException | None = None,
        delete_error: BaseException | None = None,
    ) -> None:
        self.id = container_id
        self.start_error = start_error
        self.delete_error = delete_error
        self.start_calls = 0
        self.delete_calls: list[bool] = []

    async def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error

    async def delete(self, *, force: bool = False) -> None:
        self.delete_calls.append(force)
        if self.delete_error is not None:
            raise self.delete_error


class _FakeNetwork:
    def __init__(self, network_id: str = "net-id", *, delete_error: BaseException | None = None) -> None:
        self.id = network_id
        self.delete_error = delete_error
        self.delete_calls = 0

    async def delete(self) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error


class _FakeNetworks:
    def __init__(
        self,
        network: _FakeNetwork | None = None,
        *,
        create_error: BaseException | None = None,
        get_error: BaseException | None = None,
    ) -> None:
        self.network = network if network is not None else _FakeNetwork()
        self.create_error = create_error
        self.get_error = get_error
        self.create_configs: list[dict[str, Any]] = []
        self.get_calls: list[str] = []

    async def create(self, config: dict[str, Any]) -> _FakeNetwork:
        self.create_configs.append(config)
        if self.create_error is not None:
            raise self.create_error
        return self.network

    async def get(self, network_id: str) -> _FakeNetwork:
        self.get_calls.append(network_id)
        if self.get_error is not None:
            raise self.get_error
        return self.network


class _FakeContainers:
    def __init__(
        self,
        *,
        outcomes: list[_FakeContainer | BaseException] | None = None,
        by_id: dict[str, _FakeContainer] | None = None,
        get_error: BaseException | None = None,
    ) -> None:
        self._outcomes = list(outcomes or [])
        self.by_id = dict(by_id or {})
        self.get_error = get_error
        self.create_configs: list[dict[str, Any]] = []
        self.create_names: list[str | None] = []
        self.get_calls: list[str] = []

    async def create(self, config: dict[str, Any], *, name: str | None = None) -> _FakeContainer:
        self.create_configs.append(config)
        self.create_names.append(name)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        self.by_id[outcome.id] = outcome
        return outcome

    async def get(self, container_id: str) -> _FakeContainer:
        self.get_calls.append(container_id)
        if self.get_error is not None:
            raise self.get_error
        return self.by_id[container_id]


class _FakeDockerClient:
    def __init__(self, *, networks: _FakeNetworks | None = None, containers: _FakeContainers | None = None) -> None:
        self.networks = networks if networks is not None else _FakeNetworks()
        self.containers = containers if containers is not None else _FakeContainers()


def _bundle_file(tmp_path: Path, content: bytes = BAKED_CONTROL_PLANE_POLICY_BUNDLE) -> Path:
    path = tmp_path / "policy-bundle.json"
    path.write_bytes(content)
    return path


def _started() -> StartedSandboxFloor:
    return StartedSandboxFloor(
        job_container_id="job-id",
        sidecar_container_id="sidecar-id",
        network_name=_NETWORK,
        network_id="net-id",
    )


async def test_start_sandbox_floor_starts_internal_network_job_and_sidecar(tmp_path: Path) -> None:
    bundle = _bundle_file(tmp_path)
    spec = _build_spec(str(bundle))
    job = _FakeContainer("job-id")
    sidecar = _FakeContainer("sidecar-id")
    network = _FakeNetwork("net-id")
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(outcomes=[job, sidecar]),
    )

    started = await start_sandbox_floor(spec, client=client)

    assert started.job_container_id == "job-id"
    assert started.sidecar_container_id == "sidecar-id"
    assert started.network_name == _NETWORK
    assert started.network_id == "net-id"
    assert job.start_calls == 1
    assert sidecar.start_calls == 1
    network_config = client.networks.create_configs[0]
    assert network_config["Name"] == _NETWORK
    assert network_config["Driver"] == "bridge"
    assert network_config["Internal"] is True
    assert client.containers.create_names[0] is not None
    assert client.containers.create_names[0].startswith("farna-floor-job-")
    assert client.containers.create_names[1] is not None
    assert client.containers.create_names[1].startswith("farna-floor-sidecar-")
    assert client.containers.create_configs[0]["HostConfig"]["NetworkMode"] == _NETWORK
    assert client.containers.create_configs[0]["User"] == SANDBOX_FLOOR_NON_ROOT_USER


async def test_start_sandbox_floor_refuses_a_violating_spec_before_touching_docker(tmp_path: Path) -> None:
    bundle = _bundle_file(tmp_path)
    base = _build_spec(str(bundle))
    spec = replace(base, job=replace(base.job, user="0:0"))
    client = _FakeDockerClient()

    with pytest.raises(SandboxFloorViolation, match="non_root_execution"):
        await start_sandbox_floor(spec, client=client)

    assert not client.networks.create_configs
    assert not client.containers.create_configs


async def test_start_sandbox_floor_refuses_unreadable_or_mismatched_bundle_file(tmp_path: Path) -> None:
    missing_client = _FakeDockerClient()
    with pytest.raises(SandboxFloorViolation, match="read_only_policy"):
        await start_sandbox_floor(_build_spec(str(tmp_path / "missing.json")), client=missing_client)
    assert not missing_client.networks.create_configs

    tampered = _bundle_file(tmp_path, b"not-the-baked-bundle")
    tampered_client = _FakeDockerClient()
    with pytest.raises(SandboxFloorViolation, match="read_only_policy"):
        await start_sandbox_floor(_build_spec(str(tampered)), client=tampered_client)
    assert not tampered_client.networks.create_configs


async def test_start_sandbox_floor_cleans_up_network_when_job_creation_fails(tmp_path: Path) -> None:
    bundle = _bundle_file(tmp_path)
    network = _FakeNetwork("net-id")
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(outcomes=[RuntimeError("job create failed")]),
    )

    with pytest.raises(RuntimeError, match="job create failed"):
        await start_sandbox_floor(_build_spec(str(bundle)), client=client)

    assert not client.containers.get_calls
    assert network.delete_calls == 1


async def test_start_sandbox_floor_cleans_up_created_job_when_sidecar_creation_fails(tmp_path: Path) -> None:
    bundle = _bundle_file(tmp_path)
    job = _FakeContainer("job-id")
    network = _FakeNetwork("net-id")
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(outcomes=[job, RuntimeError("sidecar create failed")]),
    )

    with pytest.raises(RuntimeError, match="sidecar create failed"):
        await start_sandbox_floor(_build_spec(str(bundle)), client=client)

    assert client.containers.get_calls == ["job-id"]
    assert job.delete_calls == [True]
    assert network.delete_calls == 1


async def test_start_sandbox_floor_cleans_up_both_containers_when_sidecar_start_fails(tmp_path: Path) -> None:
    bundle = _bundle_file(tmp_path)
    job = _FakeContainer("job-id")
    sidecar = _FakeContainer("sidecar-id", start_error=RuntimeError("sidecar start failed"))
    network = _FakeNetwork("net-id")
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(outcomes=[job, sidecar]),
    )

    with pytest.raises(RuntimeError, match="sidecar start failed"):
        await start_sandbox_floor(_build_spec(str(bundle)), client=client)

    assert client.containers.get_calls == ["job-id", "sidecar-id"]
    assert job.delete_calls == [True]
    assert sidecar.delete_calls == [True]
    assert network.delete_calls == 1


async def test_stop_sandbox_floor_removes_exact_containers_and_network() -> None:
    job = _FakeContainer("job-id")
    sidecar = _FakeContainer("sidecar-id")
    network = _FakeNetwork("net-id")
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(by_id={"job-id": job, "sidecar-id": sidecar}),
    )

    await stop_sandbox_floor(_started(), client=client)

    assert client.containers.get_calls == ["job-id", "sidecar-id"]
    assert job.delete_calls == [True]
    assert sidecar.delete_calls == [True]
    assert client.networks.get_calls == ["net-id"]
    assert network.delete_calls == 1


async def test_cleanup_treats_missing_resources_as_already_removed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="farna.core.sandbox_floor")
    not_found = _DockerNotFoundError("already gone")
    client = _FakeDockerClient(
        networks=_FakeNetworks(get_error=not_found),
        containers=_FakeContainers(get_error=not_found),
    )

    await stop_sandbox_floor(_started(), client=client)

    messages = [record.getMessage() for record in caplog.records]
    assert "sandbox_floor.container_already_removed" in messages
    assert "sandbox_floor.network_already_removed" in messages


async def test_cleanup_logs_and_continues_on_unexpected_errors(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="farna.core.sandbox_floor")
    job = _FakeContainer("job-id", delete_error=RuntimeError("job delete failed"))
    sidecar = _FakeContainer("sidecar-id", delete_error=RuntimeError("sidecar delete failed"))
    network = _FakeNetwork("net-id", delete_error=RuntimeError("network delete failed"))
    client = _FakeDockerClient(
        networks=_FakeNetworks(network),
        containers=_FakeContainers(by_id={"job-id": job, "sidecar-id": sidecar}),
    )

    await stop_sandbox_floor(_started(), client=client)

    assert client.containers.get_calls == ["job-id", "sidecar-id"]
    assert network.delete_calls == 1
    messages = [record.getMessage() for record in caplog.records]
    assert "sandbox_floor.container_cleanup_failed" in messages
    assert "sandbox_floor.network_cleanup_failed" in messages
