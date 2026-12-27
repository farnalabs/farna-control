"""Docker host-workspace bind mount tests (FAR-3546)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.runtime_provider import RuntimeProviderError, WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider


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
