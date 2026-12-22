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
_COMPOSE_WORKSPACE_PATH = "/var/lib/farna/workspace"
_COMPOSE_MOUNT = "./local/workspace:/var/lib/farna/workspace"


def _compose(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize(
    ("path", "services"),
    [
        (_COMPOSE, ("backend", "saq-runner", "saq-system")),
        (_COMPOSE_LOCAL, ("saq-runner", "saq-system")),
        (_COMPOSE_PROD, ("farna-control",)),
    ],
)
def test_compose_mounts_and_exposes_the_default_workspace(path: Path, services: tuple[str, ...]) -> None:
    compose = _compose(path)
    for name in services:
        service = compose["services"][name]
        environment = service.get("environment", {})
        assert environment.get(_WORKSPACE_ENV) == _COMPOSE_WORKSPACE_PATH, f"{path.name}:{name} must expose {_WORKSPACE_ENV}"
        volumes = service.get("volumes", [])
        assert _COMPOSE_MOUNT in volumes, f"{path.name}:{name} must mount ./workspace at {_COMPOSE_WORKSPACE_PATH}"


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
