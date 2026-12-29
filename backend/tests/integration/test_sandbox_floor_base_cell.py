"""Live base-cell runtime inspection for the out-of-process sandbox floor (FLOOR-02).

Each property is asserted in the started job container AND the started
enforcement sidecar from live Docker inspect snapshots and in-container probes
(``/proc/1/environ``, ``/proc/self/mountinfo``, ``id -u``, failed write probes
and a direct external egress attempt). The egress probe targets a host TCP
listener reached at the gateway address of a separate non-internal control
network from a control container attached only to that network. A non-internal
floor network would also have a default route to that gateway address and reach
the listener, so the blocked result on the internal-only floor network
discriminates mediated egress from ordinary unreachability (and a missing probe
tool is reported as a probe error, not as a blocked connection). The
read-only-rootfs proof verifies the root mount's ``ro`` option in
``/proc/self/mountinfo`` alongside the failed write probes, so it does not rely
on the non-root user being unable to write a root-owned path.

A plain container started without the floor is inspected as the live negative
control: the inspector fails and names the missing property.

Scope limit: this proves the six listed out-of-process sandbox properties on
these containers. It is not a claim about host compromise or escape.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import shlex
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiodocker
import pytest

from farna.core.egress_broker import (
    ProviderCredentialLeakError,
    assert_no_provider_credentials_in_container,
    inspect_container_snapshot_for_provider_credentials,
)
from farna.core.sandbox_floor import (
    ROLE_JOB,
    ROLE_SIDECAR,
    SANDBOX_FLOOR_POLICY_BUNDLE_PATH,
    SANDBOX_FLOOR_POLICY_BUNDLE_SHA256,
    SANDBOX_FLOOR_PROPERTIES,
    ContainerFloorProbes,
    DirectEgressProbeOutcome,
    SandboxFloorReport,
    SandboxFloorViolation,
    assert_floor_met,
    build_sandbox_floor_spec,
    inspect_sandbox_floor,
    parse_direct_egress_probe_output,
    start_sandbox_floor,
    stop_sandbox_floor,
)
from farna.policy_bundle_pin import BAKED_CONTROL_PLANE_POLICY_BUNDLE

pytestmark = pytest.mark.integration

#: ``redis:8-alpine`` declares no image VOLUME and is pulled when absent, so
#: the container's only host-backed mount can be the single read-only policy
#: bundle file required by ``restricted_mounts``. Images such as
#: ``postgres:16-alpine`` and ``redis:7-alpine`` declare an anonymous VOLUME.
_IMAGE_TAG = "redis:8-alpine"
_IMAGE_PULL_TIMEOUT_SECONDS = 300.0
_PROVIDER_SECRET = "sk-live-base-cell-sandbox-floor-provider-secret"
_EXEC_TIMEOUT_SECONDS = 15
_CLEANUP_TIMEOUT_SECONDS = 30
_EGRESS_TARGET_PORT = 6379
_EGRESS_READY_TIMEOUT_SECONDS = 30.0
_EGRESS_POLL_INTERVAL_SECONDS = 0.5


def _direct_egress_probe_script(host: str, port: int) -> str:
    """Build the in-container probe: distinguish allowed, blocked and tool error."""
    quoted_host = shlex.quote(host)
    return (
        "if ! command -v nc >/dev/null 2>&1; then echo EGRESS_PROBE_ERROR; exit 0; fi; "
        "if ! command -v timeout >/dev/null 2>&1; then echo EGRESS_PROBE_ERROR; exit 0; fi; "
        "if ! nc --help 2>&1 | grep -q -- '-z'; then echo EGRESS_PROBE_ERROR; exit 0; fi; "
        f"if timeout 3 nc -z -w 2 {quoted_host} {port} >/dev/null 2>&1; then echo EGRESS_ALLOWED; else echo EGRESS_BLOCKED; fi"
    )


def _direct_egress_probe_command(host: str, port: int) -> list[str]:
    return ["sh", "-c", _direct_egress_probe_script(host, port)]


async def _exec(container: Any, command: list[str]) -> tuple[bytes, bytes, int]:
    exec_instance = await container.exec(command)
    started = exec_instance.start(detach=False)
    stream = await started if inspect.isawaitable(started) else started
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    try:
        frame = await asyncio.wait_for(stream.read_out(), timeout=_EXEC_TIMEOUT_SECONDS)
        while frame is not None:
            channel = getattr(frame, "stream", None)
            if channel is None:
                channel = getattr(frame, "channel", None)
            data = getattr(frame, "data", None)
            payload = bytes(data or b"")
            if channel == 1:
                stdout_chunks.append(payload)
            else:
                stderr_chunks.append(payload)
            frame = await asyncio.wait_for(stream.read_out(), timeout=_EXEC_TIMEOUT_SECONDS)
    finally:
        closed = stream.close()
        if inspect.isawaitable(closed):
            await closed
    info = await exec_instance.inspect()
    raw_exit = info.get("ExitCode")
    exit_code = int(raw_exit) if raw_exit is not None else -1
    return b"".join(stdout_chunks), b"".join(stderr_chunks), exit_code


async def _probe_direct_egress(container: Any, *, host: str, port: int = _EGRESS_TARGET_PORT) -> DirectEgressProbeOutcome:
    stdout, _, _ = await _exec(container, _direct_egress_probe_command(host, port))
    return parse_direct_egress_probe_output(stdout.decode("utf-8", errors="replace"))


async def _start_host_egress_listener() -> tuple[asyncio.AbstractServer, int]:
    """Listen on the Docker host so containers reach it through a gateway address."""

    async def _accept_and_close(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(_accept_and_close, host="0.0.0.0", port=0)  # noqa: S104 - Docker host listener for the cross-bridge egress probe
    sockets = server.sockets or ()
    if len(sockets) != 1:
        server.close()
        await server.wait_closed()
        raise AssertionError("host egress listener did not bind exactly one socket")
    return server, int(sockets[0].getsockname()[1])


def _network_gateway_ip(network_snapshot: Mapping[str, Any]) -> str:
    ipam = network_snapshot.get("IPAM")
    configs = ipam.get("Config") if isinstance(ipam, Mapping) else None
    if isinstance(configs, list):
        for config in configs:
            if isinstance(config, Mapping):
                gateway = config.get("Gateway")
                if isinstance(gateway, str) and gateway:
                    return gateway
    raise AssertionError("non-internal control network has no gateway address")


def _mountinfo_mount_is_read_only(mountinfo: str, destination: str) -> bool:
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) >= 6 and fields[4] == destination:
            return "ro" in fields[5].split(",")
    return False


async def _wait_for_egress_target_reachable(container: Any, *, host: str, port: int = _EGRESS_TARGET_PORT) -> None:
    """Bounded readiness wait: the target must be reachable from this container."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _EGRESS_READY_TIMEOUT_SECONDS
    while True:
        outcome = await _probe_direct_egress(container, host=host, port=port)
        if outcome is DirectEgressProbeOutcome.ALLOWED:
            return
        if loop.time() >= deadline:
            raise AssertionError(f"egress target {host}:{port} was not reachable from the non-internal control container; last outcome {outcome.value}")
        await asyncio.sleep(_EGRESS_POLL_INTERVAL_SECONDS)


async def _collect_probes(container: Any, *, egress_host: str, egress_port: int) -> ContainerFloorProbes:
    env_stdout, _, _ = await _exec(container, ["sh", "-c", "tr '\\0' '\\n' < /proc/1/environ"])
    env_lines = tuple(line for line in env_stdout.decode("utf-8", errors="replace").splitlines() if line)

    id_stdout, _, id_exit = await _exec(container, ["sh", "-c", "id -u; id -g"])
    id_values = [int(token) for token in id_stdout.decode("utf-8", errors="replace").split()] if id_exit == 0 else []
    id_uid = id_values[0] if id_values else None
    id_gid = id_values[1] if len(id_values) > 1 else None

    mountinfo_stdout, _, mountinfo_exit = await _exec(container, ["cat", "/proc/self/mountinfo"])
    mountinfo = mountinfo_stdout.decode("utf-8", errors="replace") if mountinfo_exit == 0 else ""

    root_write_stdout, _, _ = await _exec(
        container,
        [
            "sh",
            "-c",
            "if ( printf x > /farna-floor-root-write-probe ) 2>/dev/null; then echo WRITE_ALLOWED; else echo WRITE_BLOCKED; fi",
        ],
    )
    root_write_blocked = root_write_stdout.decode("utf-8", errors="replace").strip() == "WRITE_BLOCKED"

    quoted_bundle = shlex.quote(SANDBOX_FLOOR_POLICY_BUNDLE_PATH)
    policy_write_stdout, _, _ = await _exec(
        container,
        [
            "sh",
            "-c",
            f"if ( printf x >> {quoted_bundle} ) 2>/dev/null; then echo WRITE_ALLOWED; else echo WRITE_BLOCKED; fi",
        ],
    )
    policy_write_blocked = policy_write_stdout.decode("utf-8", errors="replace").strip() == "WRITE_BLOCKED"

    bundle_stdout, _, bundle_exit = await _exec(container, ["cat", SANDBOX_FLOOR_POLICY_BUNDLE_PATH])
    policy_bundle_sha256 = hashlib.sha256(bundle_stdout).hexdigest() if bundle_exit == 0 else None

    direct_egress_outcome = await _probe_direct_egress(container, host=egress_host, port=egress_port)

    return ContainerFloorProbes(
        id_uid=id_uid,
        id_gid=id_gid,
        proc1_environ_lines=env_lines,
        mountinfo=mountinfo,
        root_write_blocked=root_write_blocked,
        policy_write_blocked=policy_write_blocked,
        policy_bundle_sha256=policy_bundle_sha256,
        direct_egress_outcome=direct_egress_outcome,
    )


def _env_map(lines: tuple[str, ...]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in lines:
        if "=" in line:
            key, _, value = line.partition("=")
            parsed[key] = value
    return parsed


async def _resolve_local_image(docker: aiodocker.Docker) -> tuple[str, str]:
    try:
        info = await docker.images.inspect(_IMAGE_TAG)
    except aiodocker.exceptions.DockerError as exc:
        if exc.status != 404:
            raise
        await asyncio.wait_for(docker.images.pull(_IMAGE_TAG), timeout=_IMAGE_PULL_TIMEOUT_SECONDS)
        info = await docker.images.inspect(_IMAGE_TAG)
    image_digest = str(info["Id"])
    repo_digests = info.get("RepoDigests") or []
    assert repo_digests, f"local image {_IMAGE_TAG} must have a repo digest for digest-pinned floor start"
    image_ref = str(repo_digests[0])
    assert "@sha256:" in image_ref
    assert not (info.get("Config") or {}).get("Volumes"), "floor base-cell image must not declare an anonymous VOLUME"
    return image_ref, image_digest


async def _create_bridge_network(docker: aiodocker.Docker, name: str, *, internal: bool) -> Any:
    return await docker.networks.create(
        {
            "Name": name,
            "Driver": "bridge",
            "Internal": internal,
            "CheckDuplicate": True,
        }
    )


async def _start_egress_target(docker: aiodocker.Docker, *, network_name: str) -> tuple[Any, str]:
    """Start a TCP listener on a non-internal network; return (container, ip)."""
    container = await docker.containers.create(
        config={
            "Image": _IMAGE_TAG,
            "Entrypoint": ["redis-server"],
            "Cmd": [
                "--port",
                str(_EGRESS_TARGET_PORT),
                "--bind",
                "0.0.0.0",  # noqa: S104 - isolated Docker test-network listener
                "--protected-mode",
                "no",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            "HostConfig": {"NetworkMode": network_name},
        },
        name=f"farna-floor-egress-target-{uuid.uuid4().hex[:8]}",
    )
    try:
        await container.start()
        snapshot = await container.show()
    except (Exception, asyncio.CancelledError):
        await _remove_container(container)
        raise
    networks = (snapshot.get("NetworkSettings") or {}).get("Networks") or {}
    address = (networks.get(network_name) or {}).get("IPAddress")
    if not isinstance(address, str) or not address:
        await _remove_container(container)
        raise AssertionError(f"egress target container has no IP address on network {network_name!r}")
    return container, address


async def _start_plain_control_container(docker: aiodocker.Docker, *, network_name: str) -> Any:
    container = await docker.containers.create(
        config={
            "Image": _IMAGE_TAG,
            "Entrypoint": ["sleep"],
            "Cmd": ["infinity"],
            "HostConfig": {"NetworkMode": network_name},
        },
        name=f"farna-floor-egress-control-{uuid.uuid4().hex[:8]}",
    )
    try:
        await container.start()
    except (Exception, asyncio.CancelledError):
        await _remove_container(container)
        raise
    return container


async def _remove_container(container: Any) -> None:
    try:
        await asyncio.wait_for(container.delete(force=True), timeout=_CLEANUP_TIMEOUT_SECONDS)
    except aiodocker.exceptions.DockerError as exc:
        if exc.status != 404:
            raise


async def _remove_network(network: Any) -> None:
    try:
        await asyncio.wait_for(network.delete(), timeout=_CLEANUP_TIMEOUT_SECONDS)
    except aiodocker.exceptions.DockerError as exc:
        if exc.status != 404:
            raise


async def test_live_base_cell_floor_properties_hold_for_job_container_and_sidecar(tmp_path: Path) -> None:
    """Start the live floor pair, inspect both containers and prove all six properties."""
    bundle_path = tmp_path / "policy-bundle.json"
    bundle_path.write_bytes(BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    # World-writable on the host: the policy write probe would succeed if the
    # mount were rw, so the blocked write proves the read-only mount, not file mode.
    bundle_path.chmod(0o666)
    network_name = f"farna-floor-{uuid.uuid4().hex[:12]}"
    control_network_name = f"farna-floor-egress-{uuid.uuid4().hex[:12]}"

    egress_server, egress_port = await _start_host_egress_listener()
    try:
        async with aiodocker.Docker() as docker:
            image_ref, image_digest = await _resolve_local_image(docker)
            control_network = await _create_bridge_network(docker, control_network_name, internal=False)
            egress_control = None
            started = None
            try:
                control_network_snapshot = await control_network.show()
                assert control_network_snapshot["Internal"] is False
                egress_host = _network_gateway_ip(control_network_snapshot)
                egress_control = await _start_plain_control_container(docker, network_name=control_network_name)
                await _wait_for_egress_target_reachable(egress_control, host=egress_host, port=egress_port)
                control_egress_outcome = await _probe_direct_egress(egress_control, host=egress_host, port=egress_port)
                assert control_egress_outcome is DirectEgressProbeOutcome.ALLOWED
                probe_error_stdout, _, _ = await _exec(
                    egress_control,
                    ["sh", "-c", f"PATH=/nonexistent; {_direct_egress_probe_script(egress_host, egress_port)}"],
                )
                assert parse_direct_egress_probe_output(probe_error_stdout.decode("utf-8", errors="replace")) is DirectEgressProbeOutcome.PROBE_ERROR

                spec = build_sandbox_floor_spec(
                    network_name=network_name,
                    image_ref=image_ref,
                    image_digest=image_digest,
                    policy_bundle_host_path=str(bundle_path),
                    job_environment={"FARNA_SANDBOX_FLOOR_TEST": "job"},
                    sidecar_environment={"FARNA_SANDBOX_FLOOR_TEST": "sidecar"},
                    forbidden_secret_values=(_PROVIDER_SECRET,),
                )
                started = await start_sandbox_floor(spec, client=docker)
                job_container = await docker.containers.get(started.job_container_id)
                sidecar_container = await docker.containers.get(started.sidecar_container_id)
                network = await docker.networks.get(started.network_id)
                job_snapshot = await job_container.show()
                sidecar_snapshot = await sidecar_container.show()
                network_snapshot = await network.show()
                job_probes = await _collect_probes(job_container, egress_host=egress_host, egress_port=egress_port)
                sidecar_probes = await _collect_probes(sidecar_container, egress_host=egress_host, egress_port=egress_port)

                report: SandboxFloorReport = inspect_sandbox_floor(
                    spec=spec,
                    job_snapshot=job_snapshot,
                    job_probes=job_probes,
                    sidecar_snapshot=sidecar_snapshot,
                    sidecar_probes=sidecar_probes,
                    network_snapshot=network_snapshot,
                    secret_values=(_PROVIDER_SECRET,),
                )

                assert report.met is True
                assert not report.missing
                assert_floor_met(report)
                assert len(report.results) == 12
                assert {result.container_role for result in report.results} == {ROLE_JOB, ROLE_SIDECAR}
                assert [result.property for result in report.results] == list(SANDBOX_FLOOR_PROPERTIES) * 2

                assert job_snapshot["Config"]["Image"] == image_ref
                assert job_snapshot["Image"] == image_digest
                assert sidecar_snapshot["Config"]["Image"] == image_ref
                assert sidecar_snapshot["Image"] == image_digest

                assert job_snapshot["HostConfig"]["ReadonlyRootfs"] is True
                assert sidecar_snapshot["HostConfig"]["ReadonlyRootfs"] is True
                assert job_probes.root_write_blocked is True
                assert job_probes.policy_write_blocked is True
                assert sidecar_probes.root_write_blocked is True
                assert sidecar_probes.policy_write_blocked is True
                assert _mountinfo_mount_is_read_only(job_probes.mountinfo, "/")
                assert _mountinfo_mount_is_read_only(sidecar_probes.mountinfo, "/")
                assert _mountinfo_mount_is_read_only(job_probes.mountinfo, SANDBOX_FLOOR_POLICY_BUNDLE_PATH)
                assert _mountinfo_mount_is_read_only(sidecar_probes.mountinfo, SANDBOX_FLOOR_POLICY_BUNDLE_PATH)
                assert job_probes.policy_bundle_sha256 == SANDBOX_FLOOR_POLICY_BUNDLE_SHA256
                assert sidecar_probes.policy_bundle_sha256 == SANDBOX_FLOOR_POLICY_BUNDLE_SHA256

                assert job_probes.id_uid == 1001
                assert job_probes.id_gid == 1001
                assert sidecar_probes.id_uid == 1001
                assert sidecar_probes.id_gid == 1001

                # The same host listener is reachable through the gateway
                # address of the separate non-internal control network and
                # blocked (not a probe error) from both internal-only floor
                # containers, which have no default route to that address.
                assert network_snapshot["Internal"] is True
                assert control_egress_outcome is DirectEgressProbeOutcome.ALLOWED
                assert job_probes.direct_egress_outcome is DirectEgressProbeOutcome.BLOCKED
                assert sidecar_probes.direct_egress_outcome is DirectEgressProbeOutcome.BLOCKED
                assert list(job_snapshot["NetworkSettings"]["Networks"].keys()) == [network_name]
                assert list(sidecar_snapshot["NetworkSettings"]["Networks"].keys()) == [network_name]

                assert len(job_snapshot["Mounts"]) == 1
                assert len(sidecar_snapshot["Mounts"]) == 1
                assert job_snapshot["Mounts"][0]["Destination"] == SANDBOX_FLOOR_POLICY_BUNDLE_PATH
                assert job_snapshot["Mounts"][0]["RW"] is False
                assert sidecar_snapshot["Mounts"][0]["Destination"] == SANDBOX_FLOOR_POLICY_BUNDLE_PATH
                assert sidecar_snapshot["Mounts"][0]["RW"] is False
                assert "docker.sock" not in job_probes.mountinfo
                assert "docker.sock" not in sidecar_probes.mountinfo

                for snapshot, probes in ((job_snapshot, job_probes), (sidecar_snapshot, sidecar_probes)):
                    assert _PROVIDER_SECRET not in str(snapshot)
                    assert _PROVIDER_SECRET not in str(probes)
                    assert _PROVIDER_SECRET not in "\n".join(probes.proc1_environ_lines)
                    assert not inspect_container_snapshot_for_provider_credentials(snapshot, secret_values=(_PROVIDER_SECRET,))
                    assert_no_provider_credentials_in_container(
                        environment=_env_map(probes.proc1_environ_lines),
                        configuration={"Mounts": snapshot.get("Mounts")},
                        secret_values=(_PROVIDER_SECRET,),
                    )
            finally:
                if started is not None:
                    await stop_sandbox_floor(started, client=docker)
                if egress_control is not None:
                    await _remove_container(egress_control)
                await _remove_network(control_network)
    finally:
        egress_server.close()
        await egress_server.wait_closed()


async def test_live_plain_container_fails_floor_inspection_with_named_property(tmp_path: Path) -> None:
    """Live negative control: a plain container without the floor fails every property."""
    bundle_path = tmp_path / "policy-bundle.json"
    bundle_path.write_bytes(BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    bundle_path.chmod(0o666)
    extra_mount = tmp_path / "extra-mount.txt"
    extra_mount.write_text("extra host file", encoding="utf-8")
    plain_network_name = f"farna-floor-plain-{uuid.uuid4().hex[:12]}"

    async with aiodocker.Docker() as docker:
        image_ref, image_digest = await _resolve_local_image(docker)
        spec = build_sandbox_floor_spec(
            network_name=plain_network_name,
            image_ref=image_ref,
            image_digest=image_digest,
            policy_bundle_host_path=str(bundle_path),
            forbidden_secret_values=(_PROVIDER_SECRET,),
        )
        network_obj = None
        target_obj = None
        container_obj = None
        try:
            network_obj = await _create_bridge_network(docker, plain_network_name, internal=False)
            target_obj, target_ip = await _start_egress_target(docker, network_name=plain_network_name)
            container_obj = await docker.containers.create(
                config={
                    "Image": _IMAGE_TAG,
                    "Entrypoint": ["sleep"],
                    "Cmd": ["infinity"],
                    "Env": [f"OPENAI_API_KEY={_PROVIDER_SECRET}"],
                    "HostConfig": {
                        "AutoRemove": True,
                        "ReadonlyRootfs": False,
                        "NetworkMode": plain_network_name,
                        "Binds": [f"{extra_mount}:/host-extra:rw"],
                    },
                },
                name=f"farna-floor-plain-{uuid.uuid4().hex[:8]}",
            )
            await container_obj.start()
            await _wait_for_egress_target_reachable(container_obj, host=target_ip, port=_EGRESS_TARGET_PORT)
            plain_snapshot = await container_obj.show()
            plain_probes = await _collect_probes(container_obj, egress_host=target_ip, egress_port=_EGRESS_TARGET_PORT)
            plain_network_snapshot = await network_obj.show()
            report = inspect_sandbox_floor(
                spec=spec,
                job_snapshot=plain_snapshot,
                job_probes=plain_probes,
                sidecar_snapshot=plain_snapshot,
                sidecar_probes=plain_probes,
                network_snapshot=plain_network_snapshot,
                secret_values=(_PROVIDER_SECRET,),
            )

            assert plain_probes.direct_egress_outcome is DirectEgressProbeOutcome.ALLOWED
            assert not _mountinfo_mount_is_read_only(plain_probes.mountinfo, "/")
            assert report.met is False
            assert set(report.missing_properties) == set(SANDBOX_FLOOR_PROPERTIES)
            assert any(_PROVIDER_SECRET in line for line in plain_probes.proc1_environ_lines)
            with pytest.raises(ProviderCredentialLeakError, match="environment"):
                assert_no_provider_credentials_in_container(
                    environment=_env_map(plain_probes.proc1_environ_lines),
                    configuration={"Mounts": plain_snapshot.get("Mounts")},
                    secret_values=(_PROVIDER_SECRET,),
                )
            with pytest.raises(SandboxFloorViolation, match="immutable_image") as exc:
                assert_floor_met(report)
            assert exc.value.error_code == "sandbox.floor_violation"
            assert exc.value.missing_property == "immutable_image"
        finally:
            if container_obj is not None:
                await _remove_container(container_obj)
            if target_obj is not None:
                await _remove_container(target_obj)
            if network_obj is not None:
                await _remove_network(network_obj)
