"""Docker host-workspace bind mount tests (FAR-3546)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import farna.core.runtime_provider.docker as docker_module
from farna.core import container_paths, sandbox_floor
from farna.core.runtime_provider import RuntimeProviderError, WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.core.runtime_provider.workspace_layout import (
    BRIDGE_CMD_FILENAME,
    BRIDGE_CONFIG_FILENAME,
    BRIDGE_SCRIPT_FILENAME,
)


def _base_config(**kwargs: object) -> dict[str, object]:
    return DockerRuntimeProvider._build_container_config(
        "runner:latest",
        1024,
        ["A=1"],
        "workspace-net",
        {"label": "value"},
        **kwargs,  # type: ignore[arg-type]  # loose override bundle in test helper
    )


def test_no_host_workspace_keeps_tmpfs_defaults_and_no_bind() -> None:
    config = _base_config()
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert "Binds" not in host_config
    assert "Umask" not in host_config
    assert "WorkingDir" not in config
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert "/home/user" in tmpfs
    assert "/tmp" in tmpfs
    assert config["Env"] == ["A=1"]


def test_docker_tmpfs_mount_uses_shared_container_tmp_path(monkeypatch: pytest.MonkeyPatch) -> None:
    assert docker_module.CONTAINER_TMP is container_paths.CONTAINER_TMP
    assert container_paths.CONTAINER_TMP in sandbox_floor.SANDBOX_FLOOR_TMPFS_DESTINATIONS
    monkeypatch.setattr(docker_module, "CONTAINER_TMP", "/shared-tmp-test")
    config = _base_config()
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert "/shared-tmp-test" in tmpfs
    assert "/tmp" not in tmpfs


def test_host_workspace_is_the_only_rw_bind_mount(tmp_path: Path) -> None:
    folder = tmp_path / "with space"
    folder.mkdir()
    config = _base_config(host_workspace_path=str(folder), host_workspace_read_only=False)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{folder.resolve().as_posix()}:/workspace:rw"]
    assert host_config["Umask"] == 0o0002
    assert config["WorkingDir"] == "/workspace"
    env = config["Env"]
    assert isinstance(env, list)
    assert "FARNA_CONTROL_WORKSPACE_DIR=/workspace" in env
    assert "A=1" in env
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert "/home/user" in tmpfs


def test_host_workspace_read_only_mount(tmp_path: Path) -> None:
    folder = tmp_path / "readonly"
    folder.mkdir()
    config = _base_config(host_workspace_path=str(folder), host_workspace_read_only=True)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{folder.resolve().as_posix()}:/workspace:ro"]


def test_host_workspace_daemon_mapping_uses_host_source_without_app_existence_check(tmp_path: Path) -> None:
    host_source = str(tmp_path / "daemon-visible")
    config = _base_config(host_workspace_path=host_source, host_workspace_daemon_mapped=True)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{host_source}:/workspace:rw"]


def test_invalid_daemon_mapping_path_is_refused() -> None:
    with pytest.raises(RuntimeProviderError, match="workspace_path_not_absolute"):
        _base_config(host_workspace_path="relative/workspace", host_workspace_daemon_mapped=True)


def test_root_workspace_is_refused() -> None:
    with pytest.raises(RuntimeProviderError, match="workspace_path_root_forbidden"):
        _base_config(host_workspace_path="/")


def test_missing_workspace_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RuntimeProviderError, match="workspace_path_not_found"):
        _base_config(host_workspace_path=str(tmp_path / "missing"))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/home/user/project", "/home/user/project"),
        ("C:\\Users\\me\\project", "C:/Users/me/project"),
    ],
)
def test_bind_source_normalises_backslashes(raw: str, expected: str) -> None:
    assert DockerRuntimeProvider._docker_bind_source(raw) == expected


async def test_create_workspace_forwards_bind_mount_workdir_and_read_only_flag(tmp_path: Path) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    created: dict[str, object] = {}

    class _FakeContainer:
        id = "cid-host-workspace"

        async def start(self) -> None:
            created["started"] = True

    class _FakeContainers:
        async def create(self, *, config: dict[str, object], name: str) -> _FakeContainer:
            created["config"] = config
            created["name"] = name
            return _FakeContainer()

    client = SimpleNamespace(containers=_FakeContainers())
    provider = DockerRuntimeProvider(docker_host="unix:///var/run/docker.sock")
    provider._get_client = AsyncMock(return_value=client)  # type: ignore[method-assign]  # fake Docker client in test
    provider._ensure_image_best_effort = AsyncMock(return_value=None)  # type: ignore[method-assign]  # skip image ensure in test
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="runner:latest",
        host_workspace_path=str(folder),
        host_workspace_read_only=True,
    )

    ref = await provider.create_workspace(spec)

    assert provider._workspaces[ref] == "cid-host-workspace"
    assert created["started"] is True
    config = created["config"]
    assert isinstance(config, dict)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{folder.resolve().as_posix()}:/workspace:ro"]
    assert config["WorkingDir"] == "/workspace"
    env = config["Env"]
    assert isinstance(env, list)
    assert "FARNA_CONTROL_WORKSPACE_DIR=/workspace" in env
    user = config["User"]
    assert user == "1001:1001"


def _fake_provider(created: dict[str, object]) -> DockerRuntimeProvider:
    """Provider wired to a fake Docker client that records the create config."""

    class _FakeContainer:
        id = "cid-host-workspace"

        async def start(self) -> None:
            created["started"] = True

    class _FakeContainers:
        async def create(self, *, config: dict[str, object], name: str) -> _FakeContainer:
            created["config"] = config
            created["name"] = name
            return _FakeContainer()

    provider = DockerRuntimeProvider(docker_host="unix:///var/run/docker.sock")
    provider._get_client = AsyncMock(return_value=SimpleNamespace(containers=_FakeContainers()))  # type: ignore[method-assign]  # fake Docker client in test
    provider._ensure_image_best_effort = AsyncMock(return_value=None)  # type: ignore[method-assign]  # skip image ensure in test
    return provider


async def test_create_workspace_forwards_read_write_host_workspace(tmp_path: Path) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    created: dict[str, object] = {}
    provider = _fake_provider(created)
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="runner:latest",
        host_workspace_path=str(folder),
        host_workspace_read_only=False,
    )

    ref = await provider.create_workspace(spec)

    assert provider._workspaces[ref] == "cid-host-workspace"
    assert ref in provider._host_workspaces
    config = created["config"]
    assert isinstance(config, dict)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{folder.resolve().as_posix()}:/workspace:rw"]
    assert host_config["Umask"] == 0o0002
    assert config["WorkingDir"] == "/workspace"


async def test_create_workspace_forwards_daemon_mapped_host_workspace() -> None:
    host_source = "/host/only/workspace"
    created: dict[str, object] = {}
    provider = _fake_provider(created)
    spec = WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="runner:latest",
        host_workspace_path=host_source,
        host_workspace_daemon_mapped=True,
    )

    ref = await provider.create_workspace(spec)

    assert provider._workspaces[ref] == "cid-host-workspace"
    config = created["config"]
    assert isinstance(config, dict)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert host_config["Binds"] == [f"{host_source}:/workspace:rw"]
    env = config["Env"]
    assert isinstance(env, list)
    assert "FARNA_CONTROL_WORKSPACE_DIR=/workspace" in env


def test_host_workspace_control_tmpfs_is_private_per_run(tmp_path: Path) -> None:
    folder = tmp_path / "host-folder"
    folder.mkdir()
    config = _base_config(host_workspace_path=str(folder))
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert tmpfs["/home/user"] == "size=512m,mode=0700,uid=1001,gid=1001"
    assert config["WorkingDir"] == "/workspace"
    binds = host_config["Binds"]
    assert binds == [f"{folder.resolve().as_posix()}:/workspace:rw"]
    assert all(":/home/user" not in bind for bind in binds)


def test_ephemeral_control_tmpfs_keeps_historical_mode() -> None:
    config = _base_config()
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert tmpfs["/home/user"] == "size=512m,mode=1777"


def test_docker_and_local_share_the_workspace_control_contract() -> None:
    from farna.core.runtime_provider import docker as docker_mod
    from farna.core.runtime_provider import local as local_mod
    from farna.core.runtime_provider.workspace_layout import CONTROL_HOME, WORKSPACE_MOUNT

    assert CONTROL_HOME == "/home/user"
    assert WORKSPACE_MOUNT == "/workspace"
    assert docker_mod._TMPFS_WORKDIR == CONTROL_HOME
    assert docker_mod._HOST_WORKSPACE_MOUNT == WORKSPACE_MOUNT
    assert local_mod.CONTROL_HOME == CONTROL_HOME
    assert local_mod.WORKSPACE_MOUNT == WORKSPACE_MOUNT


def test_host_workspace_control_tmpfs_follows_root_opt_in(tmp_path: Path) -> None:
    folder = tmp_path / "host-folder"
    folder.mkdir()
    config = _base_config(host_workspace_path=str(folder), allow_root_user=True)
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    tmpfs = host_config["Tmpfs"]
    assert isinstance(tmpfs, dict)
    assert tmpfs["/home/user"] == "size=512m,mode=0700,uid=0,gid=0"


class _FakeStream:
    def __init__(self, frames: list[object]) -> None:
        self._frames = list(frames)
        self.closed = False

    async def read_out(self) -> object:
        if not self._frames:
            return None
        item = self._frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class _FakeExecInstance:
    def __init__(self, frames: list[object] | None = None, exit_code: int = 0) -> None:
        self._exit_code = exit_code
        self.stream = _FakeStream(frames or [])

    def start(self, detach: bool = False) -> _FakeStream:
        return self.stream

    async def inspect(self) -> dict[str, object]:
        return {"ExitCode": self._exit_code}


class _FakeHarvestContainer:
    def __init__(self, results: list[object]) -> None:
        self._results = list(results)
        self.id = "cid-host-harvest"
        self.exec_calls: list[list[str]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def delete(self, *, force: bool = False) -> None:
        return None

    async def exec(self, *, cmd: list[str], environment: dict[str, str] | None = None) -> Any:
        self.exec_calls.append(cmd)
        result = self._results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class _FakeHarvestContainers:
    def __init__(self, container: _FakeHarvestContainer) -> None:
        self._container = container

    async def create(self, *, config: dict[str, object], name: str) -> _FakeHarvestContainer:
        return self._container

    async def get(self, container_id: str) -> _FakeHarvestContainer:
        return self._container


def _harvest_provider(container: _FakeHarvestContainer) -> DockerRuntimeProvider:
    provider = DockerRuntimeProvider(docker_host="unix:///var/run/docker.sock")
    provider._get_client = AsyncMock(return_value=SimpleNamespace(containers=_FakeHarvestContainers(container)))  # type: ignore[method-assign]  # fake Docker client in test
    provider._ensure_image_best_effort = AsyncMock(return_value=None)  # type: ignore[method-assign]  # skip image ensure in test
    return provider


def _host_spec(folder: Path) -> WorkspaceSpec:
    return WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="runner:latest",
        host_workspace_path=str(folder),
        host_workspace_read_only=False,
    )


async def test_host_backed_exec_command_probes_then_harvests_relative_output(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"ran")]), _FakeExecInstance([])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "printf payload > output.json"])

    assert result.stdout == "ran"
    assert len(container.exec_calls) == 3
    assert container.exec_calls[0][:2] == ["sh", "-c"]
    assert "if [ -e /workspace/output.json ]" in container.exec_calls[0][2]
    assert container.exec_calls[1] == ["sh", "-c", "printf payload > output.json"]
    assert container.exec_calls[2][:2] == ["sh", "-c"]
    assert "mv /workspace/output.json /home/user/output.json" in container.exec_calls[2][2]
    await provider.destroy_workspace(ref)
    assert ref not in provider._host_workspaces


async def test_host_backed_exec_command_skips_harvest_when_output_preexisted(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([(1, b"1")]), _FakeExecInstance([(1, b"ok")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert len(container.exec_calls) == 2


async def test_ephemeral_exec_command_does_not_probe_or_harvest() -> None:
    container = _FakeHarvestContainer([_FakeExecInstance([(1, b"ok")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(WorkspaceSpec(environment_profile_id=uuid.uuid4(), organisation_id=uuid.uuid4(), image_ref="runner:latest"))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert ref not in provider._host_workspaces
    assert container.exec_calls == [["sh", "-c", "true"]]


async def test_host_backed_preexist_check_failure_treats_output_as_preexisting(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([RuntimeError("probe failed"), _FakeExecInstance([(1, b"ok")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert len(container.exec_calls) == 2
    assert "host_workspace_output_preexist_check_failed" in caplog.text


async def test_host_backed_preexist_check_nonzero_exit_treats_output_as_preexisting(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([(1, b"")], exit_code=2), _FakeExecInstance([(1, b"ok")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert len(container.exec_calls) == 2
    assert "host_workspace_output_preexist_check_failed exit=2" in caplog.text


async def test_host_backed_harvest_nonzero_exit_logs_and_keeps_result(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"ok")]), _FakeExecInstance([(2, b"mv-failed")], exit_code=1)])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert len(container.exec_calls) == 3
    assert "host_workspace_output_harvest_failed exit=1" in caplog.text


async def test_host_backed_harvest_exception_logs_and_keeps_result(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"ok")]), RuntimeError("harvest boom")])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    result = await provider.exec_command(ref, ["sh", "-c", "true"])

    assert result.stdout == "ok"
    assert len(container.exec_calls) == 3
    assert "host_workspace_output_harvest_failed" in caplog.text


async def test_host_backed_file_primitives_do_not_probe_or_harvest(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer(
        [
            _FakeExecInstance([]),
            _FakeExecInstance([(1, b"aGVsbG8=")]),
            _FakeExecInstance([(1, b"a\nb\n")]),
            _FakeExecInstance([(1, b"regular file\t5\n")]),
        ]
    )
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    await provider.write_file(ref, "/home/user/prompt.md", b"hi")
    content = await provider.read_file(ref, "/home/user/prompt.md")
    listed = await provider.list_files(ref, "/home/user")
    info = await provider.get_info(ref, "/home/user/a.bin")

    assert content == b"hello"
    assert listed == ["/home/user/a", "/home/user/b"]
    assert info.size == 5
    assert info.is_dir is False
    assert len(container.exec_calls) == 4
    assert all("if [ -e /workspace/output.json ]" not in command[2] for command in container.exec_calls)
    assert all("mv /workspace/output.json /home/user/output.json" not in command[2] for command in container.exec_calls)
    assert "host_workspace_output" not in caplog.text
    await provider.destroy_workspace(ref)


async def test_host_backed_workspace_input_dest_maps_into_selected_workspace_and_rewrites_references(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))
    try:
        assert provider.map_agent_text(ref, "see /home/user/repo/file.txt") == "see /home/user/repo/file.txt"
        assert provider.map_agent_command(ref, "cat /home/user/repo/file.txt") == "cat /home/user/repo/file.txt"
        assert provider.map_agent_path(ref, "/home/user/repo/file.txt") == "/home/user/repo/file.txt"
        assert provider.map_sandbox_env(ref, {"INPUT": "/home/user/repo/file.txt"}) == {"INPUT": "/home/user/repo/file.txt"}
        assert provider.map_workspace_input_dest(ref, "repo") == "/workspace/repo"
        assert provider.map_workspace_input_dest(ref, " /home/user/repo/ ") == "/workspace/repo"
        assert provider.map_workspace_input_dest(ref, "/home/user/a/../repo") == "/workspace/repo"
        assert provider.map_agent_text(ref, "see /home/user/repo/file.txt and /home/user/prompt.md") == "see /workspace/repo/file.txt and /home/user/prompt.md"
        assert provider.map_agent_command(ref, "cat /home/user/repo/file.txt") == "cat /workspace/repo/file.txt"
        assert provider.map_agent_path(ref, "/home/user/repo/file.txt") == "/workspace/repo/file.txt"
        assert provider.map_agent_path(ref, "/home/user/prompt.md") == "/home/user/prompt.md"
        assert provider.map_agent_text(ref, "read /home/user/repo/../other.txt and /home/user/repo/sub/../file.txt") == "read /home/user/other.txt and /workspace/repo/file.txt"
        assert provider.map_agent_command(ref, "cat /home/user/repo/../other.txt") == "cat /home/user/other.txt"
        assert provider.map_agent_path(ref, "/home/user/repo/../other.txt") == "/home/user/other.txt"
        assert provider.map_agent_path(ref, "/home/user/repo/sub/../file.txt") == "/workspace/repo/file.txt"
        mapped_env = provider.map_sandbox_env(
            ref,
            {
                "INPUT": "/home/user/repo/file.txt",
                "ROOT": "/home/user/repo",
                "CONTROL": "/home/user/prompt.md",
                "ESCAPE": "/home/user/repo/../other.txt",
                "NESTED": "/home/user/repo/sub/../file.txt",
                "PLAIN": "plain",
                "NONE": None,
            },
        )
        assert mapped_env["INPUT"] == "/workspace/repo/file.txt"
        assert mapped_env["ROOT"] == "/workspace/repo"
        assert mapped_env["CONTROL"] == "/home/user/prompt.md"
        assert mapped_env["ESCAPE"] == "/home/user/other.txt"
        assert mapped_env["NESTED"] == "/workspace/repo/file.txt"
        assert mapped_env["PLAIN"] == "plain"
        assert mapped_env["NONE"] is None
        with pytest.raises(RuntimeProviderError, match="not a safe workspace subdirectory"):
            provider.map_workspace_input_dest(ref, "/home/user/../escape")
    finally:
        await provider.destroy_workspace(ref)
    assert ref not in provider._workspace_input_roots


async def test_ephemeral_workspace_input_dest_stays_at_container_home() -> None:
    container = _FakeHarvestContainer([])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(WorkspaceSpec(environment_profile_id=uuid.uuid4(), organisation_id=uuid.uuid4(), image_ref="runner:latest"))
    try:
        assert provider.map_workspace_input_dest(ref, "/home/user/repo") == "/home/user/repo"
        assert provider.map_workspace_input_dest(ref, "repo") == "/home/user/repo"
        assert provider.map_agent_text(ref, "see /home/user/repo") == "see /home/user/repo"
        assert provider.map_agent_command(ref, "cat /home/user/repo") == "cat /home/user/repo"
        assert provider.map_agent_path(ref, "/home/user/repo") == "/home/user/repo"
        assert provider.map_sandbox_env(ref, {"ROOT": "/home/user/repo"}) == {"ROOT": "/home/user/repo"}
    finally:
        await provider.destroy_workspace(ref)


def _seeded_host_provider() -> tuple[DockerRuntimeProvider, str]:
    provider = DockerRuntimeProvider(docker_host="unix:///var/run/docker.sock")
    provider._workspaces["host-ref"] = "cid-host"
    provider._host_workspaces.add("host-ref")
    return provider, "host-ref"


_RESERVED_CONTROL_DESTS = (
    "prompt.md",
    "/home/user/prompt.md",
    "schemas",
    ".farna",
    "/home/user/.farna/agent-bundle.json",
    "input.json",
    "output.json",
    "agent.log",
    "agent_command.sh",
    BRIDGE_SCRIPT_FILENAME,
    BRIDGE_CONFIG_FILENAME,
    BRIDGE_CMD_FILENAME,
    "agent-bundle.json",
    "bootstrap-error.json",
    "harness-command.sh",
    "runner-manifest.json",
)


@pytest.mark.parametrize("dest", _RESERVED_CONTROL_DESTS)
def test_host_backed_workspace_input_dest_rejects_reserved_control_names(dest: str) -> None:
    provider, ref = _seeded_host_provider()
    with pytest.raises(RuntimeProviderError, match="not a safe workspace subdirectory"):
        provider.map_workspace_input_dest(ref, dest)
    assert ref not in provider._workspace_input_roots


def test_host_backed_control_paths_precede_registered_and_injected_input_roots() -> None:
    provider, ref = _seeded_host_provider()
    assert provider.map_workspace_input_dest(ref, "repo") == "/workspace/repo"
    provider._workspace_input_roots[ref]["/home/user/prompt.md"] = "/workspace/shadow-prompt.md"
    provider._workspace_input_roots[ref]["/home/user/schemas"] = "/workspace/shadow-schemas"
    provider._workspace_input_roots[ref]["/home/user/.farna"] = "/workspace/shadow-farna"
    for logical in (
        "/home/user/prompt.md",
        "/home/user/schemas/node/input.active.json",
        "/home/user/.farna/agent-bundle.json",
    ):
        assert provider.map_agent_path(ref, logical) == logical
        assert provider.map_sandbox_env(ref, {"VALUE": logical})["VALUE"] == logical
        assert provider.map_agent_text(ref, f"read {logical}") == f"read {logical}"
        assert provider.map_agent_command(ref, f"cat {logical}") == f"cat {logical}"
    assert provider.map_agent_path(ref, "/home/user/repo/../prompt.md") == "/home/user/prompt.md"
    assert provider.map_sandbox_env(ref, {"VALUE": "/home/user/repo/../prompt.md"})["VALUE"] == "/home/user/prompt.md"
    assert provider.map_agent_text(ref, "read /home/user/repo/../prompt.md") == "read /home/user/prompt.md"
    assert provider.map_agent_command(ref, "cat /home/user/repo/../prompt.md") == "cat /home/user/prompt.md"
    assert provider.map_agent_path(ref, "/home/user/repo/file.txt") == "/workspace/repo/file.txt"
    assert provider.map_sandbox_env(ref, {"VALUE": "/home/user/repo/file.txt"})["VALUE"] == "/workspace/repo/file.txt"
    assert provider.map_agent_text(ref, "read /home/user/repo/file.txt") == "read /workspace/repo/file.txt"
    assert provider.map_agent_command(ref, "cat /home/user/repo/file.txt") == "cat /workspace/repo/file.txt"


async def test_local_and_docker_normalise_registered_input_escape_identically(tmp_path: Path) -> None:
    from farna.core.runtime_provider.local import LocalRuntimeProvider
    from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox

    folder = tmp_path / "host"
    folder.mkdir()
    local = LocalRuntimeProvider(max_concurrency=1, sandbox=make_fake_sandbox(tmp_path))
    local_ref = await local.create_workspace(
        WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            timeout_seconds=30,
            host_workspace_path=str(folder),
        )
    )
    docker, docker_ref = _seeded_host_provider()
    try:
        assert local.map_workspace_input_dest(local_ref, "repo") == "/workspace/repo"
        assert docker.map_workspace_input_dest(docker_ref, "repo") == "/workspace/repo"
        control_dir = Path(local._control_dirs[local_ref])
        escape = "/home/user/repo/../other.txt"
        nested = "/home/user/repo/sub/../file.txt"
        assert local.map_agent_path(local_ref, escape) == str(control_dir / "other.txt")
        assert docker.map_agent_path(docker_ref, escape) == "/home/user/other.txt"
        assert local.map_agent_path(local_ref, nested) == str(folder.resolve() / "repo" / "file.txt")
        assert docker.map_agent_path(docker_ref, nested) == "/workspace/repo/file.txt"
        assert local.map_sandbox_env(local_ref, {"VALUE": escape})["VALUE"] == str(control_dir / "other.txt")
        assert docker.map_sandbox_env(docker_ref, {"VALUE": escape})["VALUE"] == "/home/user/other.txt"
        assert str(control_dir / "other.txt") in local.map_agent_text(local_ref, f"read {escape}")
        assert docker.map_agent_text(docker_ref, f"read {escape}") == "read /home/user/other.txt"
        assert str(control_dir / "other.txt") in " ".join(local.sandbox_shell_argv(local_ref, f"cat {escape}"))
        assert docker.map_agent_command(docker_ref, f"cat {escape}") == "cat /home/user/other.txt"
    finally:
        await local.destroy_workspace(local_ref)


async def test_host_backed_stream_command_harvests_relative_output(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"chunk")]), _FakeExecInstance([])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    process = await provider.exec_command_stream(ref, ["sh", "-c", "write"])
    chunks = [chunk async for chunk in process.chunks]

    assert [chunk.data for chunk in chunks] == ["chunk"]
    assert process.exit_code == 0
    assert len(container.exec_calls) == 3
    assert "mv /workspace/output.json /home/user/output.json" in container.exec_calls[2][2]
    assert process.done.is_set()


async def test_host_backed_stream_command_skips_harvest_when_preexisting(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([(1, b"1")]), _FakeExecInstance([(1, b"chunk")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    process = await provider.exec_command_stream(ref, ["sh", "-c", "write"])
    chunks = [chunk async for chunk in process.chunks]

    assert [chunk.data for chunk in chunks] == ["chunk"]
    assert len(container.exec_calls) == 2


async def test_host_backed_cancellation_propagates_from_preexist_check_and_harvest(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([asyncio.CancelledError()])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))
    with pytest.raises(asyncio.CancelledError):
        await provider.exec_command(ref, ["sh", "-c", "true"])

    container2 = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"ok")]), asyncio.CancelledError()])
    provider2 = _harvest_provider(container2)
    ref2 = await provider2.create_workspace(_host_spec(folder))
    with pytest.raises(asyncio.CancelledError):
        await provider2.exec_command(ref2, ["sh", "-c", "true"])


async def test_ephemeral_stream_command_does_not_probe_or_harvest() -> None:
    container = _FakeHarvestContainer([_FakeExecInstance([(1, b"chunk")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(WorkspaceSpec(environment_profile_id=uuid.uuid4(), organisation_id=uuid.uuid4(), image_ref="runner:latest"))

    process = await provider.exec_command_stream(ref, ["sh", "-c", "write"])
    chunks = [chunk async for chunk in process.chunks]

    assert [chunk.data for chunk in chunks] == ["chunk"]
    assert container.exec_calls == [["sh", "-c", "write"]]


async def test_host_backed_stream_command_skips_harvest_on_stream_error_or_early_close(tmp_path: Path) -> None:
    folder = tmp_path / "host"
    folder.mkdir()
    container = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([RuntimeError("stream dropped")])])
    provider = _harvest_provider(container)
    ref = await provider.create_workspace(_host_spec(folder))

    process = await provider.exec_command_stream(ref, ["sh", "-c", "write"])
    chunks = [chunk async for chunk in process.chunks]

    assert not chunks
    assert process.error is not None
    assert len(container.exec_calls) == 2

    container2 = _FakeHarvestContainer([_FakeExecInstance([]), _FakeExecInstance([(1, b"first"), (1, b"second")])])
    provider2 = _harvest_provider(container2)
    ref2 = await provider2.create_workspace(_host_spec(folder))
    process2 = await provider2.exec_command_stream(ref2, ["sh", "-c", "write"])
    first = await process2.chunks.__anext__()
    assert first.data == "first"
    await process2.chunks.aclose()  # type: ignore[attr-defined]  # async generator aclose is not on the AsyncIterator interface
    assert len(container2.exec_calls) == 2
    assert process2.done.is_set()
