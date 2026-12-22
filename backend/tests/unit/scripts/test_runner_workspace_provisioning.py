"""Provisioning checks for the default runner workspace folder (FAR-3546)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[4]
_COMPOSE = _REPO_ROOT / "docker-compose.yml"
_COMPOSE_LOCAL = _REPO_ROOT / "docker-compose.local.yml"
_COMPOSE_PROD = _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
_WINDOWS_ISS = next((_REPO_ROOT / "deploy" / "windows").glob("*.iss"))
_LINUX_INSTALLER = _REPO_ROOT / "scripts" / "install.sh"
_MACOS_INSTALLER = _REPO_ROOT / "scripts" / "macos" / "install.sh"

_WORKSPACE_ENV = "FARNA_CONTROL_LOCAL_WORKSPACE_DIR"
_WORKSPACE_HOST_ENV = "FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR"
_COMPOSE_WORKSPACE_PATH = "/var/lib/farna/workspace"
_HOST_PATH_EXPR = "${FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR:-${PWD:-.}/local/workspace}"
_COMPOSE_MOUNT = f"{_HOST_PATH_EXPR}:{_COMPOSE_WORKSPACE_PATH}"
_INIT_MOUNT = f"{_HOST_PATH_EXPR}:/workspace"

#: (compose file, app services, expected workspace owner uid) per stack.
_STACKS = [
    (_COMPOSE, ("backend", "saq-runner", "saq-system"), 10001),
    (_COMPOSE_LOCAL, ("saq-runner", "saq-system"), 10001),
    (_COMPOSE_PROD, ("farna-control",), 33),
]


def _compose(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict)
    return data


def test_compose_workspace_init_provisions_writable_host_folder() -> None:
    """Every stack ships the one-shot root init that owns/chmods the shared folder."""
    for path, app_services, owner_uid in _STACKS:
        compose = _compose(path)
        services = compose["services"]
        init = services.get("workspace-init")
        assert isinstance(init, dict), f"{path.name}: missing workspace-init one-shot service"
        assert init["image"] == "postgres:16-alpine", f"{path.name}: init must reuse the stack's postgres image"
        assert init["user"] == "0:0", f"{path.name}: init must run as root to chown the bind mount"
        assert init["restart"] == "no", f"{path.name}: one-shot init must not restart"
        assert init["entrypoint"] == ["/bin/sh", "-c"]
        command = str(init["command"])
        assert f"chown {owner_uid}:1001 /workspace" in command, f"{path.name}: expected owner {owner_uid}:1001"
        assert "chmod 0770 /workspace" in command
        assert "mkdir -p /workspace" in command
        assert init["volumes"] == [_INIT_MOUNT], f"{path.name}: init must mount the same host path expression"
        for name in app_services:
            depends = services[name].get("depends_on") or {}
            assert depends.get("workspace-init", {}).get("condition") == "service_completed_successfully", f"{path.name}:{name} must wait for workspace-init"


@pytest.mark.parametrize(("path", "services"), [(p, s) for p, s, _owner in _STACKS])
def test_compose_mounts_and_exposes_the_default_workspace(path: Path, services: tuple[str, ...]) -> None:
    compose = _compose(path)
    for name in services:
        service = compose["services"][name]
        environment = service.get("environment", {})
        assert environment.get(_WORKSPACE_ENV) == _COMPOSE_WORKSPACE_PATH, f"{path.name}:{name} must expose {_WORKSPACE_ENV}"
        assert environment.get(_WORKSPACE_HOST_ENV) == _HOST_PATH_EXPR, f"{path.name}:{name} must expose the daemon-visible host path"
        volumes = service.get("volumes", [])
        assert _COMPOSE_MOUNT in volumes, f"{path.name}:{name} must mount the shared host folder at {_COMPOSE_WORKSPACE_PATH}"


def test_windows_installer_creates_persistent_workspace_dir() -> None:
    source = _WINDOWS_ISS.read_text(encoding="utf-8")
    assert "[Dirs]" in source
    assert r'Name: "{userprofile}\.farna-control\workspace"' in source
    assert "uninsneveruninstall" in source


@pytest.mark.posix_only
@pytest.mark.parametrize("installer", [_LINUX_INSTALLER, _MACOS_INSTALLER])
def test_native_installer_scripts_are_valid_bash(installer: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    result = subprocess.run([bash, "-n", str(installer)], capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 - resolved absolute bash and repo script
    assert result.returncode == 0, result.stderr


def test_native_installers_create_default_workspace_and_export_path() -> None:
    linux = _LINUX_INSTALLER.read_text(encoding="utf-8")
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-${HOME}/.farna-control/workspace" in linux
    assert 'mkdir -p -- "${WORKSPACE_DIR}"' in linux
    assert 'export FARNA_CONTROL_LOCAL_WORKSPACE_DIR="${WORKSPACE_DIR}"' in linux
    # Guarded so an existing folder is never clobbered.
    assert 'if [[ ! -d "${WORKSPACE_DIR}" ]]; then' in linux

    macos = _MACOS_INSTALLER.read_text(encoding="utf-8")
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-$HOME/.farna-control/workspace" in macos
    assert 'mkdir -p "$WORKSPACE_DIR"' in macos
    assert 'if [[ ! -d "$WORKSPACE_DIR" ]]; then' in macos
