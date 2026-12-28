"""Live base-cell runtime inspection for the EXEC-04 enforcement sidecar.

Starts a real local Docker job container plus its enforcement sidecar from a
digest-pinned image and asserts the pair satisfies the six-name enforcement
floor from live runtime data (container inspect snapshots and in-container
probes), never from mocks.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid

import aiodocker
import pytest

from farna.core.bundled_runner.policy_bundle_guard import (
    POLICY_BUNDLE_CONTAINER_PATH,
    install_read_only_policy_bundle,
)
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.core.runtime_provider.enforcement_sidecar import (
    ENFORCEMENT_FLOOR_PROPERTIES,
    ENFORCEMENT_SIDECAR_ROLE,
    ENFORCEMENT_SIDECAR_ROLE_LABEL,
    ContainerProbe,
    EnforcementFloorViolation,
    ImageDigestPinRequiredError,
    inspect_enforcement_floor,
    is_digest_pinned_image_ref,
)
from farna.core.workspace_labels import RUN_ID
from farna.policy_bundle_pin import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    control_plane_policy_bundle_pin,
)

pytestmark = pytest.mark.integration

_IMAGE = "postgres:16-alpine"
_PROVIDER_SECRET = "sk-live-enforcement-sidecar-provider-secret"


async def _pinned_image_ref() -> str:
    """Derive a digest-pinned ref for the locally available base-cell image."""
    async with aiodocker.Docker() as docker:
        try:
            info = await docker.images.inspect(_IMAGE)
        except aiodocker.exceptions.DockerError as exc:
            if getattr(exc, "status", None) != 404:
                raise
            await docker.images.pull(_IMAGE)
            info = await docker.images.inspect(_IMAGE)
        repo_digests = info.get("RepoDigests") or []
        assert repo_digests, "base-cell image has no RepoDigests to pin"
        pinned = str(repo_digests[0])
        assert is_digest_pinned_image_ref(pinned)
        return pinned


async def _exec_in_container(
    container_id: str,
    command: list[str],
    *,
    bound_seconds: float = 30.0,
) -> tuple[int, str, str]:
    """Run one bounded command in an arbitrary container via aiodocker."""

    async def _run() -> tuple[int, str, str]:
        async with aiodocker.Docker() as docker:
            container = await docker.containers.get(container_id)
            exec_instance = await container.exec(cmd=command)
            stream = exec_instance.start(detach=False)
            if inspect.isawaitable(stream):
                stream = await stream
            stdout = bytearray()
            stderr = bytearray()
            try:
                while True:
                    frame = await stream.read_out()
                    if frame is None:
                        break
                    channel = getattr(frame, "stream", None)
                    data = getattr(frame, "data", None) or b""
                    if channel == 1:
                        stdout += data
                    else:
                        stderr += data
                info = await exec_instance.inspect()
            finally:
                closed = stream.close()
                if inspect.isawaitable(closed):
                    await closed
        raw_exit = info.get("ExitCode")
        exit_code = int(raw_exit) if raw_exit is not None else -1
        return exit_code, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

    return await asyncio.wait_for(_run(), timeout=bound_seconds)


async def _assert_container_gone(container_id: str) -> None:
    async with aiodocker.Docker() as docker:
        with pytest.raises(aiodocker.exceptions.DockerError) as excinfo:
            await docker.containers.get(container_id)
        assert excinfo.value.status == 404


async def test_live_base_cell_job_container_with_enforcement_sidecar_satisfies_floor() -> None:
    """Inspect live job + sidecar containers and every floor property."""
    pinned = await _pinned_image_ref()
    provider = DockerRuntimeProvider()
    captured: list[str] = []
    try:
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            image_ref=pinned,
            resource_limits={"memory_mb": 256},
            egress_policy="none",
            workspace_metadata={RUN_ID: str(uuid.uuid4())},
            secret_values=(_PROVIDER_SECRET,),
            enforcement_sidecar=True,
        )
        ref = await provider.create_workspace(spec)
        job_id = provider._workspaces[ref]
        sidecar_id = provider.enforcement_sidecar_id(ref)
        assert sidecar_id is not None
        captured.extend([sidecar_id, job_id])

        async with aiodocker.Docker() as docker:
            job_snapshot = await (await docker.containers.get(job_id)).show()
            sidecar_snapshot = await (await docker.containers.get(sidecar_id)).show()
            assert job_snapshot["State"]["Status"] == "running"
            assert sidecar_snapshot["State"]["Status"] == "running"
            assert job_snapshot["Config"]["Image"] == pinned
            assert sidecar_snapshot["Config"]["Image"] == pinned
            assert sidecar_snapshot["HostConfig"]["NetworkMode"] == f"container:{job_id}"
            assert sidecar_snapshot["Config"]["Labels"][ENFORCEMENT_SIDECAR_ROLE_LABEL] == ENFORCEMENT_SIDECAR_ROLE
            assert job_snapshot["Image"] == sidecar_snapshot["Image"]
            job_image_info = await docker.images.inspect(pinned)
            sidecar_image_info = await docker.images.inspect(pinned)
            job_repo_digests = [str(digest) for digest in (job_image_info.get("RepoDigests") or [])]
            sidecar_repo_digests = [str(digest) for digest in (sidecar_image_info.get("RepoDigests") or [])]
            assert pinned in job_repo_digests
            assert pinned in sidecar_repo_digests

        job_uid_result = await provider.exec_command(ref, ["id", "-u"], cmd_timeout=30)
        assert job_uid_result.exit_code == 0, job_uid_result.stderr
        job_uid = int(job_uid_result.stdout.strip())
        job_env_result = await provider.exec_command(ref, ["sh", "-c", "tr '\\0' '\\n' < /proc/1/environ"], cmd_timeout=30)
        assert job_env_result.exit_code == 0, job_env_result.stderr
        job_mount_result = await provider.exec_command(ref, ["cat", "/proc/self/mountinfo"], cmd_timeout=30)
        assert job_mount_result.exit_code == 0, job_mount_result.stderr

        sidecar_uid_code, sidecar_uid_out, sidecar_uid_err = await _exec_in_container(sidecar_id, ["id", "-u"])
        assert sidecar_uid_code == 0, sidecar_uid_err
        sidecar_uid = int(sidecar_uid_out.strip())
        sidecar_env_code, sidecar_env_out, sidecar_env_err = await _exec_in_container(sidecar_id, ["sh", "-c", "tr '\\0' '\\n' < /proc/1/environ"])
        assert sidecar_env_code == 0, sidecar_env_err
        sidecar_mount_code, sidecar_mount_out, sidecar_mount_err = await _exec_in_container(sidecar_id, ["cat", "/proc/self/mountinfo"])
        assert sidecar_mount_code == 0, sidecar_mount_err

        await install_read_only_policy_bundle(
            provider,
            ref,
            pin=control_plane_policy_bundle_pin(),
            bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE,
        )
        write_result = await provider.exec_command(
            ref,
            ["sh", "-c", f"printf x >> {POLICY_BUNDLE_CONTAINER_PATH}"],
            cmd_timeout=30,
        )
        assert write_result.exit_code != 0

        job_probe = ContainerProbe(
            uid=job_uid,
            environment=tuple(job_env_result.stdout.splitlines()),
            mountinfo=job_mount_result.stdout,
            policy_write_denied=write_result.exit_code != 0,
        )
        sidecar_probe = ContainerProbe(
            uid=sidecar_uid,
            environment=tuple(sidecar_env_out.splitlines()),
            mountinfo=sidecar_mount_out,
            policy_write_denied=None,
        )

        report = inspect_enforcement_floor(
            job_snapshot=job_snapshot,
            sidecar_snapshot=sidecar_snapshot,
            job_image_repo_digests=job_repo_digests,
            sidecar_image_repo_digests=sidecar_repo_digests,
            pinned_image_ref=pinned,
            job_probe=job_probe,
            sidecar_probe=sidecar_probe,
            secret_values=(_PROVIDER_SECRET,),
        )
        assert report.job_container_present is True
        assert report.sidecar_present is True
        assert report.digest_match is True
        assert report.properties == tuple((name, True) for name in ENFORCEMENT_FLOOR_PROPERTIES)
        assert not report.missing()
        report.assert_floor()

        surfaces = (
            str(job_snapshot),
            str(sidecar_snapshot),
            job_env_result.stdout,
            sidecar_env_out,
            job_mount_result.stdout,
            sidecar_mount_out,
        )
        for surface in surfaces:
            assert _PROVIDER_SECRET not in surface
    finally:
        await provider.close()
        for container_id in captured:
            await _assert_container_gone(container_id)


async def test_live_workspace_without_enforcement_sidecar_reports_missing_floor() -> None:
    """Negative control: a default workspace has no sidecar and misses the floor."""
    pinned = await _pinned_image_ref()
    provider = DockerRuntimeProvider()
    captured: list[str] = []
    try:
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            image_ref=pinned,
            resource_limits={"memory_mb": 256},
            egress_policy="none",
            enforcement_sidecar=False,
        )
        ref = await provider.create_workspace(spec)
        job_id = provider._workspaces[ref]
        captured.append(job_id)
        assert provider.enforcement_sidecar_id(ref) is None

        async with aiodocker.Docker() as docker:
            job_snapshot = await (await docker.containers.get(job_id)).show()
            image_info = await docker.images.inspect(pinned)
            job_repo_digests = [str(digest) for digest in (image_info.get("RepoDigests") or [])]

        uid_result = await provider.exec_command(ref, ["id", "-u"], cmd_timeout=30)
        assert uid_result.exit_code == 0, uid_result.stderr
        env_result = await provider.exec_command(ref, ["sh", "-c", "tr '\\0' '\\n' < /proc/1/environ"], cmd_timeout=30)
        assert env_result.exit_code == 0, env_result.stderr
        mount_result = await provider.exec_command(ref, ["cat", "/proc/self/mountinfo"], cmd_timeout=30)
        assert mount_result.exit_code == 0, mount_result.stderr
        job_probe = ContainerProbe(
            uid=int(uid_result.stdout.strip()),
            environment=tuple(env_result.stdout.splitlines()),
            mountinfo=mount_result.stdout,
            policy_write_denied=False,
        )

        report = inspect_enforcement_floor(
            job_snapshot=job_snapshot,
            sidecar_snapshot=None,
            job_image_repo_digests=job_repo_digests,
            sidecar_image_repo_digests=(),
            pinned_image_ref=pinned,
            job_probe=job_probe,
            sidecar_probe=None,
        )
        assert report.job_container_present is True
        assert report.sidecar_present is False
        assert report.digest_match is False
        assert report.missing() == ENFORCEMENT_FLOOR_PROPERTIES
        with pytest.raises(EnforcementFloorViolation):
            report.assert_floor()
    finally:
        await provider.close()
        for container_id in captured:
            await _assert_container_gone(container_id)


async def test_live_tag_only_image_ref_refused_before_creating_containers() -> None:
    """Negative control: a tag-only ref fails closed before any container exists."""
    provider = DockerRuntimeProvider()
    try:
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            image_ref=_IMAGE,
            resource_limits={"memory_mb": 256},
            egress_policy="none",
            enforcement_sidecar=True,
        )
        with pytest.raises(ImageDigestPinRequiredError) as excinfo:
            await provider.create_workspace(spec)
        assert _IMAGE in str(excinfo.value)
        assert not provider._workspaces
        assert not provider._sidecars
    finally:
        await provider.close()
