"""Provisioning checks for the default runner workspace folder (FAR-3546)."""

from __future__ import annotations

import os
import shutil
import stat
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
_DEFAULT_HOST_PATH_EXPR = "${PWD:-.}/local/workspace"
_COMPOSE_MOUNT = f"{_HOST_PATH_EXPR}:{_COMPOSE_WORKSPACE_PATH}"
_INIT_MOUNT = f"{_HOST_PATH_EXPR}:/workspace"
_LOCAL_HOME_EXPR = "${HOME:?HOME is required for the local compose workspace path - set HOME or use docker-compose.yml}"
_LOCAL_HOME_WS = f"{_LOCAL_HOME_EXPR}/.farna-control/workspace"
_LOCAL_SAME_PATH_MOUNT = f"{_LOCAL_HOME_WS}:{_LOCAL_HOME_WS}"

#: (compose file, app services, expected workspace owner uid, expected workspace env,
#: expected mount, init volumes) per stack.
_STACKS = [
    (_COMPOSE, ("backend", "saq-runner", "saq-system"), 10001, _COMPOSE_WORKSPACE_PATH, _COMPOSE_MOUNT, [_INIT_MOUNT]),
    (_COMPOSE_LOCAL, ("saq-runner", "saq-system"), 10001, _LOCAL_HOME_WS, _LOCAL_SAME_PATH_MOUNT, [f"{_LOCAL_HOME_EXPR}:/host-home"]),
    (_COMPOSE_PROD, ("farna-control",), 33, _COMPOSE_WORKSPACE_PATH, _COMPOSE_MOUNT, [_INIT_MOUNT]),
]


def _compose(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict)
    return data


def _init_command(compose: dict) -> str:
    command = compose["services"]["workspace-init"]["command"]
    raw = "".join(str(part) for part in command) if isinstance(command, list) else str(command)
    # Compose treats ``$VAR`` in YAML as interpolation and collapses it at
    # ``docker compose`` time; ``$$`` is its escape for a shell-side dollar.
    # The raw YAML therefore carries ``$$`` and the container receives ``$``.
    return raw.replace("$$", "$")


def test_compose_workspace_init_provisions_writable_host_folder() -> None:
    """Every stack ships the best-effort one-shot init that prepares the shared folder."""
    for path, app_services, owner_uid, _env, _mount, init_volumes in _STACKS:
        compose = _compose(path)
        services = compose["services"]
        init = services.get("workspace-init")
        assert isinstance(init, dict), f"{path.name}: missing workspace-init one-shot service"
        assert init["image"] == "postgres:16-alpine", f"{path.name}: init must reuse the stack's postgres image"
        assert init["user"] == "0:0", f"{path.name}: init must run as root to chown the bind mount"
        assert init["restart"] == "no", f"{path.name}: one-shot init must not restart"
        assert init["entrypoint"] == ["/bin/sh", "-c"]
        raw_command = "".join(str(part) for part in init["command"]) if isinstance(init["command"], list) else str(init["command"])
        assert "$$target" in raw_command, f"{path.name}: shell variables must be Compose-escaped ($$) or Compose strips them"
        command = _init_command(compose)
        assert 'chown "${app_uid}:1001" "$target"' in command, f"{path.name}: expected owner {owner_uid}:1001"
        assert 'chmod 2770 "$target"' in command, f"{path.name}: setgid group-writable directory mode"
        assert 'mkdir -p "$target"' in command
        assert "leaving folder ownership and mode untouched" in command, f"{path.name}: custom folder must not be rewritten"
        assert "WARNING could not prepare" in command, f"{path.name}: best-effort failure must be visible"
        assert "exit 0" in command
        environment = init.get("environment") or {}
        assert environment.get("WORKSPACE_APP_UID") == str(owner_uid), f"{path.name}: init must chown the stack's app uid"
        if path == _COMPOSE_LOCAL:
            assert environment.get("WORKSPACE_TARGET") == "/host-home/.farna-control/workspace"
            assert environment.get("WORKSPACE_OWNER_FROM_DIR") == "/host-home"
        else:
            assert environment.get("WORKSPACE_HOST_PATH") == _HOST_PATH_EXPR
            assert environment.get("WORKSPACE_DEFAULT_PATH") == _DEFAULT_HOST_PATH_EXPR
        assert init["volumes"] == init_volumes, f"{path.name}: init must mount the shared host folder"
        for name in app_services:
            service = services[name]
            depends = service.get("depends_on") or {}
            assert "workspace-init" not in depends, f"{path.name}:{name} must NOT hard-depend on workspace-init (non-blocking init)"
            assert service.get("group_add") == ["1001"], f"{path.name}:{name} must join the Docker runner group 1001"
            entrypoint = service.get("entrypoint") or []
            assert any("umask 0002" in str(part) for part in entrypoint), f"{path.name}:{name} must run with umask 0002 for group-writable files"
            if name == "backend":
                assert service.get("command") == ["./entrypoint.sh"], f"{path.name}:{name} must keep the image CMD explicit (overriding entrypoint drops it)"


@pytest.mark.parametrize(("path", "services", "expected_env", "expected_mount"), [(p, s, e, m) for p, s, _owner, e, m, _init in _STACKS])
def test_compose_mounts_and_exposes_the_default_workspace(
    path: Path,
    services: tuple[str, ...],
    expected_env: str,
    expected_mount: str,
) -> None:
    compose = _compose(path)
    for name in services:
        service = compose["services"][name]
        environment = service.get("environment", {})
        assert environment.get(_WORKSPACE_ENV) == expected_env, f"{path.name}:{name} must expose {_WORKSPACE_ENV}"
        if path == _COMPOSE_LOCAL:
            assert _WORKSPACE_HOST_ENV not in environment, f"{path.name}:{name} uses a same-path mount, not a host mapping"
        else:
            assert environment.get(_WORKSPACE_HOST_ENV) == _HOST_PATH_EXPR, f"{path.name}:{name} must expose the daemon-visible host path"
        volumes = service.get("volumes", [])
        assert expected_mount in volumes, f"{path.name}:{name} must mount the shared host folder"


def test_local_compose_shares_the_host_api_default_workspace_path() -> None:
    """The host-run API's default ~/.farna-control/workspace must resolve identically in workers."""
    compose = _compose(_COMPOSE_LOCAL)
    init = compose["services"]["workspace-init"]
    assert init["volumes"] == [f"{_LOCAL_HOME_EXPR}:/host-home"]
    for name in ("saq-runner", "saq-system"):
        service = compose["services"][name]
        assert service["environment"][_WORKSPACE_ENV] == _LOCAL_HOME_WS
        assert _LOCAL_SAME_PATH_MOUNT in service["volumes"]


@pytest.mark.posix_only
def test_workspace_init_script_is_best_effort_and_only_touches_dedicated_default(tmp_path: Path) -> None:
    """Execute the shipped init command: custom path skipped, failures logged, exit 0."""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("sh not available")
    compose = _compose(_COMPOSE)
    target = tmp_path / "workspace-target"
    script = _init_command(compose).replace("/workspace", str(target))

    # Custom operator-supplied folder: untouched, no mkdir/chown/chmod.
    custom = subprocess.run(  # noqa: S603 - resolved shell and repo-authored script
        [sh, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "WORKSPACE_APP_UID": "10001",
            "WORKSPACE_HOST_PATH": "/srv/custom/workspace",
            "WORKSPACE_DEFAULT_PATH": "/srv/default/workspace",
        },
    )
    assert custom.returncode == 0
    assert "leaving folder ownership and mode untouched" in custom.stderr
    assert not target.exists()

    # Failure (rootless chown / read-only bind): warning + exit 0, stack not blocked.
    fail_bin = tmp_path / "fail-bin"
    fail_bin.mkdir()
    chown_fail = fail_bin / "chown"
    chown_fail.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    chown_fail.chmod(0o755)
    failed = subprocess.run(  # noqa: S603 - resolved shell and repo-authored script
        [sh, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "PATH": f"{fail_bin}:{os.environ.get('PATH', '')}",
            "WORKSPACE_APP_UID": "10001",
            "WORKSPACE_HOST_PATH": "/srv/default/workspace",
            "WORKSPACE_DEFAULT_PATH": "/srv/default/workspace",
        },
    )
    assert failed.returncode == 0
    assert "WARNING could not prepare" in failed.stderr

    # Success: records the chown/chmod it applies to the dedicated default folder.
    ok_bin = tmp_path / "ok-bin"
    ok_bin.mkdir()
    log = tmp_path / "calls.log"
    for name in ("chown", "chmod"):
        shim = ok_bin / name
        shim.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n', encoding="utf-8")
        shim.chmod(0o755)
    succeeded = subprocess.run(  # noqa: S603 - resolved shell and repo-authored script
        [sh, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "PATH": f"{ok_bin}:{os.environ.get('PATH', '')}",
            "WORKSPACE_APP_UID": "10001",
            "WORKSPACE_HOST_PATH": "/srv/default/workspace",
            "WORKSPACE_DEFAULT_PATH": "/srv/default/workspace",
        },
    )
    assert succeeded.returncode == 0
    assert "prepared" in succeeded.stdout
    calls = log.read_text(encoding="utf-8")
    assert f"chown 10001:1001 {target}" in calls
    assert f"chmod 2770 {target}" in calls


@pytest.mark.posix_only
def test_setgid_directory_and_umask_0002_yield_group_writable_files(tmp_path: Path) -> None:
    """The permission model: setgid dir inherits group, umask 0002 sets group rw."""
    folder = tmp_path / "shared-workspace"
    folder.mkdir()
    folder.chmod(0o2770)
    directory_mode = stat.S_IMODE(folder.stat().st_mode)
    assert directory_mode & stat.S_ISGID
    assert directory_mode & 0o020
    previous_umask = os.umask(0o002)
    try:
        created = folder / "from-one-user.txt"
        created.write_text("data", encoding="utf-8")
    finally:
        os.umask(previous_umask)
    file_stat = created.stat()
    assert file_stat.st_gid == folder.stat().st_gid
    assert stat.S_IMODE(file_stat.st_mode) & 0o020, "group write bit must be set so the other runtime user can edit"


def test_windows_installer_creates_persistent_workspace_dir() -> None:
    source = _WINDOWS_ISS.read_text(encoding="utf-8")
    assert "[Dirs]" in source
    # %USERPROFILE% is the directory Python's Path.home() resolves for the
    # launcher default. {userpf} is the user's Program Files folder
    # (%LOCALAPPDATA%\Programs), so it would create a stray folder and leave
    # the real default uncreated.
    assert r'Name: "{%USERPROFILE}\.farna-control\workspace"' in source
    assert r'Name: "{userpf}' not in source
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
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-${_workspace_dir_persisted:-${HOME}/.farna-control/workspace}}" in linux
    assert 'mkdir -p -- "${WORKSPACE_DIR}"' in linux
    assert 'export FARNA_CONTROL_LOCAL_WORKSPACE_DIR="${WORKSPACE_DIR}"' in linux
    # Guarded so an existing folder is never clobbered.
    assert 'if [[ ! -d "${WORKSPACE_DIR}" ]]; then' in linux
    # The resolved folder is persisted into config.env so the service agrees.
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR=%s" in linux
    assert "_workspace_dir_persisted" in linux

    macos = _MACOS_INSTALLER.read_text(encoding="utf-8")
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-${_workspace_dir_persisted:-$HOME/.farna-control/workspace}}" in macos
    assert 'mkdir -p "$WORKSPACE_DIR"' in macos
    assert 'if [[ ! -d "$WORKSPACE_DIR" ]]; then' in macos
    # The resolved folder is persisted into config.env so the LaunchAgent agrees.
    assert "persist_local_workspace_dir" in macos
    assert 'persist_local_workspace_dir "$DATA_DIR/config.env"' in macos
    assert "FARNA_CONTROL_LOCAL_WORKSPACE_DIR=%s" in macos
    assert "_workspace_dir_persisted" in macos
