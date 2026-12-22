"""Docker host-workspace bind mount tests (FAR-3546)."""

from __future__ import annotations

from pathlib import Path

import pytest

from farna.core.runtime_provider import RuntimeProviderError
from farna.core.runtime_provider.docker import DockerRuntimeProvider


def _base_config(**kwargs: object) -> dict[str, object]:
    return DockerRuntimeProvider._build_container_config(
        "runner:latest",
        1024,
        ["A=1"],
        "modulo-runner-workspace",
        {"label": "value"},
        **kwargs,  # type: ignore[arg-type]
    )


def test_no_host_workspace_keeps_tmpfs_defaults_and_no_bind() -> None:
    config = _base_config()
    host_config = config["HostConfig"]
    assert isinstance(host_config, dict)
    assert "Binds" not in host_config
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
