"""Docker-marked: host-backed workspace control isolation against a real engine.

Proves the shared workspace/control contract on a real Docker engine: the
selected host folder is bind-mounted at /workspace while /home/user is a
private per-run 0700 control tmpfs, so control artefacts never land in the
selected host folder and teardown leaves the host folder untouched.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider

pytestmark = [pytest.mark.docker]


async def test_host_workspace_separates_control_tmpfs_from_code_bind(
    runner_image: str,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    # Models a prepared allowlisted folder accessible to the Docker runner
    # user (uid/gid 1001) as workspace-init prepares the default folder.
    folder.chmod(0o777)
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")

    provider = DockerRuntimeProvider(default_image=runner_image)
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref=runner_image,
        egress_policy="none",
        host_workspace_path=str(folder),
        host_workspace_read_only=False,
    )
    ref = await provider.create_workspace(spec)
    try:
        result = await provider.exec_command(
            ref,
            ["sh", "-c", "printf repo > /workspace/repo.txt && printf prompt > /home/user/prompt.md && stat -c '%a' /home/user"],
            cmd_timeout=30,
        )
        assert result.exit_code == 0, result.stderr
        assert result.stdout.strip() == "700"
        assert await provider.read_file(ref, "/workspace/repo.txt") == b"repo"
        assert await provider.read_file(ref, "/home/user/prompt.md") == b"prompt"
        assert (folder / "repo.txt").read_bytes() == b"repo"
        assert not (folder / "prompt.md").exists()
    finally:
        await provider.destroy_workspace(ref)
        await provider.close()

    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert (folder / "repo.txt").read_bytes() == b"repo"
    assert not (folder / "prompt.md").exists()
