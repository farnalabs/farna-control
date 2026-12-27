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


async def test_host_workspace_managed_input_clones_into_selected_folder_and_survives_teardown(
    runner_image: str,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    folder.chmod(0o777)
    (folder / "repo").mkdir()
    (folder / "repo").chmod(0o777)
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
        mapped = provider.map_workspace_input_dest(ref, "repo")
        assert mapped == "/workspace/repo"
        assert provider.map_agent_text(ref, "see /home/user/repo/file.txt") == "see /workspace/repo/file.txt"
        result = await provider.exec_command(ref, ["sh", "-c", "printf managed > /workspace/repo/file.txt"], cmd_timeout=30)
        assert result.exit_code == 0, result.stderr
    finally:
        await provider.destroy_workspace(ref)
        await provider.close()

    assert (folder / "repo" / "file.txt").read_text(encoding="utf-8") == "managed"


async def test_host_workspace_relative_output_is_harvested_into_control_tmpfs(
    runner_image: str,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    folder.chmod(0o777)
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
        (folder / "target.txt").write_text("host-target", encoding="utf-8")
        link = folder / "output.json"
        link.symlink_to("target.txt")
        pre = await provider.exec_command(ref, ["sh", "-c", "true"], cmd_timeout=30)
        assert pre.exit_code == 0, pre.stderr
        assert link.is_symlink()
        assert (folder / "target.txt").read_text(encoding="utf-8") == "host-target"
        link.unlink()

        run = await provider.exec_command(ref, ["sh", "-c", 'printf \'{"summary":"ok"}\' > output.json'], cmd_timeout=30)
        assert run.exit_code == 0, run.stderr
        assert await provider.read_file(ref, "/home/user/output.json") == b'{"summary":"ok"}'
        assert not (folder / "output.json").exists()
    finally:
        await provider.destroy_workspace(ref)
        await provider.close()

    assert not (folder / "output.json").exists()
    assert (folder / "target.txt").read_text(encoding="utf-8") == "host-target"
