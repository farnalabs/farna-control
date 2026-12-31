"""Unit tests for the systemd service install surface (FAR-674).

Locks: the unit content (exec path, restart budget co-designed with the
launcher's crash cap, SuccessExitStatus degraded contract), the
non-Linux/non-systemd refusals, the elevated-install refusal, the
install/uninstall/status round-trips over the runner seam, the pkexec
linger attempt with the documented sudo fallback, and a POSIX-only
fake-bin round-trip with mocked ``systemctl``/``loginctl``/``pkexec`` on
PATH (real systemd integration is CI's job).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from farna.launcher import policy as policy_module
from farna.launcher.service import (
    LAUNCHD_LABEL,
    LAUNCHD_PLIST_FILENAME,
    LEGACY_UNIT_FILENAME,
    SCHTASKS_EXE,
    WINDOWS_TASK_NAME,
    WINDOWS_TASK_NOT_FOUND_SENTINEL,
    WINDOWS_TASK_XML_FILENAME,
    ServiceError,
    assert_not_elevated,
    assert_supported_platform,
    assert_systemd_available,
    default_launchd_plist_path,
    default_unit_path,
    default_windows_task_xml_path,
    install,
    is_process_elevated,
    render_launchd_plist,
    render_unit,
    render_windows_task_xml,
    resolve_executable,
    resolve_username,
    resolve_windows_user_id,
    status,
    uninstall,
)


class FakeRunner:
    """Records argvs and returns canned results per prefix."""

    def __init__(self, results: dict[tuple[str, ...], tuple[int, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self._results = results if results is not None else {}

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        for prefix, (code, out) in self._results.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def linux_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runner-seam tests exercise Linux logic on any OS."""
    if sys.platform != "linux":
        monkeypatch.setattr(sys, "platform", "linux")


def _executable(tmp_path: Path) -> Path:
    executable = tmp_path / "bin" / "modulo"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    return executable


# ---------------------------------------------------------------------------
# Unit content (service-mode contract)
# ---------------------------------------------------------------------------


def test_unit_runs_the_installed_binary_in_foreground(tmp_path: Path) -> None:
    executable = tmp_path / "venv" / "bin" / "modulo"
    unit = render_unit(executable)
    assert f"ExecStart={executable} start" in unit
    assert "Type=simple" in unit
    assert "WantedBy=default.target" in unit


def test_unit_checks_the_upgrade_marker_before_start(tmp_path: Path) -> None:
    """systemd runs the read-only marker check before ExecStart starts the stack."""
    executable = tmp_path / "bin" / "farna-control"
    unit = render_unit(executable)
    pre_check = f"ExecStartPre={executable} start --check-upgrade-marker"
    start = f"ExecStart={executable} start"
    assert pre_check in unit
    assert unit.index(pre_check) < unit.index(start)


def test_unit_owns_launchers_restart_not_children(tmp_path: Path) -> None:
    unit = render_unit(tmp_path / "modulo")
    assert "Restart=on-failure" in unit
    # Documented in the unit itself: the in-app supervisor owns child restart.
    assert "in-app supervisor owns CHILD restart" in unit


def test_unit_exit_code_contract_marks_terminal_degraded(tmp_path: Path) -> None:
    """Degraded exit is listed in SuccessExitStatus so systemd stays STOPPED."""
    unit = render_unit(tmp_path / "modulo")
    assert f"SuccessExitStatus={policy_module.DEGRADED_EXIT_CODE}" in unit
    # The launcher's degraded exit is conceptually a stop, not a failure for
    # the OS manager: it is neither 0 nor the generic boot-failure 1.
    assert policy_module.DEGRADED_EXIT_CODE not in (0, 1)


def test_unit_start_limit_budget_mirrors_the_launcher_crash_cap(tmp_path: Path) -> None:
    unit = render_unit(tmp_path / "modulo")
    assert f"StartLimitIntervalSec={int(policy_module.CRASH_WINDOW_SECONDS)}s" in unit
    assert f"StartLimitBurst={policy_module.CRASH_CAP}" in unit


def test_unit_restart_sec_comes_from_the_shared_policy(tmp_path: Path) -> None:
    """RestartSec comes from the shared policy module, not an inline number."""
    unit = render_unit(tmp_path / "modulo")
    assert f"RestartSec={int(policy_module.SERVICE_RESTART_SECONDS)}s" in unit


def test_render_launchd_plist_escapes_special_path_characters_and_preserves_argv(tmp_path: Path) -> None:
    import plistlib

    executable = tmp_path / "dir with spaces" / "modulo<&>"
    plist_str = render_launchd_plist(executable)
    parsed = plistlib.loads(plist_str.encode("utf-8"))
    assert parsed["ProgramArguments"] == [str(executable), "start"]
    assert "&amp;" in plist_str
    assert "&lt;" in plist_str
    assert "&gt;" in plist_str


def test_render_launchd_plist_pure_string_and_keys(tmp_path: Path) -> None:
    import plistlib

    executable = tmp_path / "bin" / "modulo"
    plist_str = render_launchd_plist(executable)
    assert isinstance(plist_str, str)
    assert '<?xml version="1.0" encoding="UTF-8"?>' in plist_str
    assert f"<string>{LAUNCHD_LABEL}</string>" in plist_str
    assert str(executable) in plist_str
    assert "<string>start</string>" in plist_str
    assert "<key>RunAtLoad</key>" in plist_str
    assert "<key>KeepAlive</key>" in plist_str
    assert "<key>SuccessfulExit</key>" in plist_str
    assert "<key>ProcessType</key>" in plist_str

    parsed = plistlib.loads(plist_str.encode("utf-8"))
    assert parsed["Label"] == LAUNCHD_LABEL
    assert parsed["ProgramArguments"] == [str(executable), "start"]
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ProcessType"] == "Interactive"


# ---------------------------------------------------------------------------
# Platform + manager guards
# ---------------------------------------------------------------------------


def test_macos_is_refused_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS was formerly refused loudly, but is now accepted under FAR-678."""
    monkeypatch.setattr(sys, "platform", "darwin")
    assert_supported_platform()


def test_windows_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2347: Windows user-scope Task Scheduler service is now supported."""
    monkeypatch.setattr(sys, "platform", "win32")
    assert_supported_platform()


def test_non_systemd_host_refuses_with_the_remedy_first(tmp_path: Path) -> None:
    """FAR-3042: the message leads with the remedy, not the missing marker."""
    missing_marker = tmp_path / "no-systemd-here"
    runner = FakeRunner({("systemctl", "--user", "is-system-running"): (1, "off")})
    with pytest.raises(ServiceError, match="This machine has no systemd") as raised:
        assert_systemd_available(runner, marker_path=missing_marker)
    message = str(raised.value)
    assert "`farna-control service install` cannot run" in message
    assert "farna-control start --detach" in message
    assert "systemctl" not in message
    assert "/run/systemd/system" not in message
    assert "USER unit" not in message


def test_systemd_probe_oserror_uses_the_same_remedy_first_message(tmp_path: Path) -> None:
    """FAR-3042: a missing `systemctl` binary reads exactly like a non-systemd host."""
    missing_marker = tmp_path / "no-systemd-here"

    def _raising(_argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("systemctl not found")

    with pytest.raises(ServiceError, match="This machine has no systemd") as raised:
        assert_systemd_available(_raising, marker_path=missing_marker)
    message = str(raised.value)
    assert "farna-control start --detach" in message
    assert "[Errno 2]" not in message
    assert "self-supervising" not in message


def test_systemd_marker_present_short_circuits(tmp_path: Path) -> None:
    marker = tmp_path / "systemd-system"
    marker.mkdir()
    runner = FakeRunner()
    assert_systemd_available(runner, marker_path=marker)
    assert not runner.calls  # marker decided; no probe needed


def test_elevated_install_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import os as os_module

    monkeypatch.setattr(os_module, "getuid", lambda: 0, raising=False)
    with pytest.raises(ServiceError, match="root/sudo"):
        assert_not_elevated()


# ---------------------------------------------------------------------------
# Executable resolution
# ---------------------------------------------------------------------------


def test_resolve_executable_uses_argv0(tmp_path: Path) -> None:
    name = "modulo.exe" if sys.platform == "win32" else "modulo"
    fake = tmp_path / "bin" / name
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    assert resolve_executable(str(fake)) == fake


def test_resolve_executable_falls_back_to_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    # PATH holds ONLY the fake dir, so the legacy binary-name fallback is
    # deterministic (no host `farna-control` shim can shadow it).
    name = "modulo.exe" if sys.platform == "win32" else "modulo"
    fake = fake_bin / name
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    assert resolve_executable(str(tmp_path / "missing")) == fake.resolve()


def test_resolve_executable_without_any_candidate_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
    monkeypatch.setenv("PATH", str(empty_bin))
    with pytest.raises(ServiceError, match="could not resolve"):
        resolve_executable(str(tmp_path / "missing"))


def test_resolve_executable_uses_the_install_root_launcher_when_argv0_is_dash_c(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3029: the bundle launcher runs ``python3 -c`` so argv[0] is ``-c``.

    The native tarball/deb wrappers export FARNA_CONTROL_INSTALL_ROOT; the
    executable there is the real launcher, not a file called ``-c``.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    root = tmp_path / "install-root"
    launcher = root / "current" / "launcher"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    # PATH must not matter: the install-root launcher resolves before it.
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))

    assert resolve_executable("-c") == launcher.resolve()


def test_resolve_executable_falls_back_to_the_farna_control_shim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3029: the tar/deb install a ``farna-control`` shim, not the retired name."""
    monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    name = "farna-control.exe" if sys.platform == "win32" else "farna-control"
    shim = fake_bin / name
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    assert resolve_executable("-c") == shim.resolve()


def _farna_control_shim(tmp_path: Path) -> Path:
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    name = "farna-control.exe" if sys.platform == "win32" else "farna-control"
    shim = fake_bin / name
    shim.write_text("#!/bin/sh\n", encoding="utf-8")
    shim.chmod(0o755)
    return shim


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX execute-bit semantics: os.access(X_OK) is true for any existing file on Windows, so a 0644 file cannot model a non-executable launcher",
)
def test_resolve_executable_skips_a_non_executable_install_root_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3029: an install-root launcher that exists but is NOT executable is
    skipped (the ``and`` second operand is False) and PATH wins."""
    root = tmp_path / "install-root"
    launcher = root / "current" / "launcher"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o644)
    shim = _farna_control_shim(tmp_path)
    monkeypatch.setenv("PATH", str(shim.parent))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))

    assert resolve_executable("-c") == shim.resolve()


def test_resolve_executable_skips_a_missing_install_root_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3029: an install root whose ``current/launcher`` is absent short-circuits
    the ``is_file`` check and falls back to PATH."""
    root = tmp_path / "install-root"
    root.mkdir()
    shim = _farna_control_shim(tmp_path)
    monkeypatch.setenv("PATH", str(shim.parent))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))

    assert resolve_executable("-c") == shim.resolve()


@pytest.mark.parametrize("invocation", ["script", "module"])
def test_resolve_executable_windows_ignores_script_argv0_and_uses_bundle_launcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    invocation: str,
) -> None:
    """C1: the Task Scheduler must launch the installed .exe, never main.py or -m."""
    monkeypatch.setattr(sys, "platform", "win32")
    root = tmp_path / "install-root"
    launcher = root / "bin" / "modulo.exe"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("stub", encoding="utf-8")
    script = tmp_path / "main.py"
    script.write_text("stub", encoding="utf-8")
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))
    argv0 = str(script) if invocation == "script" else "-m"

    assert resolve_executable(argv0) == launcher.resolve()


def test_resolve_executable_windows_skips_empty_argv0_and_uses_bundle_launcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", [""])
    root = tmp_path / "install-root"
    launcher = root / "bin" / "modulo.exe"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("stub", encoding="utf-8")
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))

    assert resolve_executable() == launcher.resolve()


def _stub_windows_which(monkeypatch: pytest.MonkeyPatch) -> None:
    """Emulate the Windows ``shutil.which`` on a host without ``_winapi``.

    ``shutil.which`` reaches for ``_winapi`` whenever ``sys.platform`` is faked
    to ``"win32"`` on Linux, so the PATH lookup is replaced with an exact-name
    scan (the console-script names already carry their ``.exe`` suffix).
    """
    from farna.launcher import service as service_module

    def which(name: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
        search = os.environ.get("PATH", "") if path is None else path
        for entry in search.split(os.pathsep):
            candidate = Path(entry) / name
            if entry and candidate.is_file() and os.access(candidate, mode):
                return str(candidate)
        return None

    monkeypatch.setattr(service_module.shutil, "which", which)


def test_resolve_executable_windows_path_fallback_accepts_only_exe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _stub_windows_which(monkeypatch)
    monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    plain_shim = fake_bin / "modulo"
    plain_shim.write_text("stub", encoding="utf-8")
    plain_shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    with pytest.raises(ServiceError, match="could not resolve"):
        resolve_executable("-m")

    exe_shim = fake_bin / "modulo.exe"
    exe_shim.write_text("stub", encoding="utf-8")
    exe_shim.chmod(0o755)
    assert resolve_executable("-m") == exe_shim.resolve()


def test_resolve_executable_windows_missing_bundle_exe_raises_clearly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _stub_windows_which(monkeypatch)
    root = tmp_path / "install-root"
    legacy_launcher = root / "current" / "launcher"
    legacy_launcher.parent.mkdir(parents=True)
    legacy_launcher.write_text("stub", encoding="utf-8")
    empty_bin = tmp_path / "empty"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))

    with pytest.raises(ServiceError, match="Windows launcher"):
        resolve_executable("-m")


# ---------------------------------------------------------------------------
# Install / uninstall / status round-trips (runner seam)
# ---------------------------------------------------------------------------


def test_install_refuses_a_relative_executable(linux_only: None, tmp_path: Path) -> None:
    with pytest.raises(ServiceError, match="must be absolute"):
        install(runner=FakeRunner(), unit_path=tmp_path / "u" / "farna-control.service", executable=Path("relative") / "modulo")


def test_install_round_trip_writes_enables_and_enables_linger(linux_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    unit_path = tmp_path / "systemd" / "user" / "farna-control.service"
    runner = FakeRunner()
    linger_seen: list[list[str]] = []

    def linger_argv(username: str) -> list[str]:
        linger_seen.append(["pkexec", "loginctl", "enable-linger", username])
        return linger_seen[-1]

    result = install(
        runner=runner,
        unit_path=unit_path,
        executable=executable,
        linger_argv_builder=linger_argv,
    )
    assert result.unit_path == unit_path
    assert result.enabled is True
    assert result.started is True
    assert result.linger_enabled is True
    assert not result.warnings
    content = unit_path.read_text(encoding="utf-8")
    assert f"ExecStart={executable} start" in content
    reloaded = [argv for argv in runner.calls if argv[:3] == ["systemctl", "--user", "daemon-reload"]]
    assert reloaded
    assert ["systemctl", "--user", "enable", "--now", "farna-control.service"] in [list(argv) for argv in runner.calls]
    assert linger_seen[0][3] == resolve_username()


def test_install_linger_pkexec_failure_prints_sudo_fallback(linux_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    runner = FakeRunner({("pkexec", "loginctl"): (1, "not authorized")})
    result = install(
        runner=runner,
        unit_path=tmp_path / "u" / "farna-control.service",
        executable=executable,
    )
    assert result.linger_enabled is False
    assert result.enabled is True  # the install still succeeded
    assert any("sudo loginctl enable-linger" in warning for warning in result.warnings)


def test_install_daemon_reload_failure_is_warned(linux_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    runner = FakeRunner({("systemctl", "--user", "daemon-reload"): (5, "")})
    result = install(
        runner=runner,
        unit_path=tmp_path / "u" / "farna-control.service",
        executable=executable,
    )
    assert any("daemon-reload" in warning for warning in result.warnings)


def test_uninstall_round_trip_stops_disables_and_disables_linger(linux_only: None, tmp_path: Path) -> None:
    unit_path = tmp_path / "systemd" / "user" / "farna-control.service"
    unit_path.parent.mkdir(parents=True)
    unit_path.write_text(render_unit(tmp_path / "modulo"), encoding="utf-8")
    runner = FakeRunner()
    linger_users: list[str] = []
    result = uninstall(
        runner=runner,
        unit_path=unit_path,
        linger_argv_builder=lambda user: (linger_users.append(user), ["pkexec", "loginctl", "disable-linger", user])[1],
    )
    assert result.stopped is True
    assert result.disabled is True
    assert result.unit_removed is True
    assert result.linger_disabled is True
    assert not unit_path.exists()
    assert runner.calls[0] == ["systemctl", "--user", "stop", "farna-control.service"]
    assert runner.calls[1] == ["systemctl", "--user", "disable", "farna-control.service"]
    assert linger_users == [resolve_username()]


def test_uninstall_tolerates_a_missing_unit(linux_only: None, tmp_path: Path) -> None:
    runner = FakeRunner({("systemctl", "--user", "stop"): (1, "not loaded")})
    result = uninstall(
        runner=runner,
        unit_path=tmp_path / "gone" / "farna-control.service",
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "disable-linger", user],
    )
    assert result.unit_removed is True  # unlink(missing_ok=True)
    assert result.stopped is False


def test_status_surfaces_enabled_active_linger_and_launcher_health(linux_only: None, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    collected: list[Path] = []

    def fake_collect(data_dir: Path) -> dict[str, object]:
        collected.append(data_dir)
        return {"data_dir": str(data_dir), "initialized": False}

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(supervisor_module, "collect_status", fake_collect)
        runner = FakeRunner(
            {
                ("systemctl", "--user", "is-enabled"): (0, "enabled\n"),
                ("loginctl", "show-user"): (0, "Linger=yes\n"),
            }
        )
        payload = status(runner=runner, data_dir=tmp_path / "data")
    finally:
        monkeypatch.undo()
    assert payload["enabled"] == "enabled"
    assert payload["linger"] == "enabled"
    assert payload["unit"] == "farna-control.service"
    assert collected == [tmp_path / "data"]


# ---------------------------------------------------------------------------
# Fake-bin round-trip on PATH (POSIX CI; real systemd is CI's job)
# ---------------------------------------------------------------------------

requires_posix = pytest.mark.skipif(sys.platform == "win32", reason="fake-shell executables need POSIX")


@requires_posix
def test_install_against_a_fake_systemd_bin_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The PATH-runner invokes the real-looking fake `systemctl`/`pkexec`."""
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    log = fake_bin / "calls.log"
    log_literal = str(log)

    def get_executable_script() -> str:
        return f"#!/bin/sh\necho \"$@\" >> '{log_literal}'\n"

    systemctl = fake_bin / "systemctl"
    systemctl.write_text(get_executable_script(), encoding="utf-8")
    systemctl.chmod(0o755)
    pkexec = fake_bin / "pkexec"
    pkexec.write_text(get_executable_script(), encoding="utf-8")
    pkexec.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(fake_bin), os.environ.get("PATH", "")]))

    executable = _executable(tmp_path)
    unit_path = tmp_path / "systemd" / "user" / "farna-control.service"
    import farna.launcher.service as service_module

    result = service_module.install(unit_path=unit_path, executable=executable)
    assert result.enabled is True
    assert result.linger_enabled is True
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "--user enable --now farna-control.service" in calls
    assert any(call == "loginctl enable-linger " + resolve_username() for call in calls)
    assert unit_path.exists()


# ---------------------------------------------------------------------------
# macOS launchd (Darwin) round-trips
# ---------------------------------------------------------------------------


@pytest.fixture
def darwin_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runner-seam tests exercising macOS launchd logic."""
    monkeypatch.setattr(sys, "platform", "darwin")


def test_launchd_label_is_the_farna_control_namespace() -> None:
    """FAR-3021: the LaunchAgent label and plist carry the Farna Control name."""
    from farna.launcher import service as service_module

    assert LAUNCHD_LABEL == "dev.farna.control.launcher"
    assert LAUNCHD_PLIST_FILENAME == "dev.farna.control.launcher.plist"
    assert service_module.LEGACY_LAUNCHD_LABEL != LAUNCHD_LABEL
    assert service_module.LEGACY_LAUNCHD_LABEL.endswith(".launcher")
    assert f"{service_module.LEGACY_LAUNCHD_LABEL}.plist" == service_module.LEGACY_LAUNCHD_PLIST_FILENAME


def test_darwin_install_round_trip(darwin_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    unit_path = tmp_path / "LaunchAgents" / LAUNCHD_PLIST_FILENAME
    runner = FakeRunner()

    result = install(
        runner=runner,
        unit_path=unit_path,
        executable=executable,
        data_dir=tmp_path / "data",
    )
    assert result.unit_path == unit_path
    assert result.enabled is True
    assert result.started is True
    assert result.linger_enabled is True
    assert not result.warnings
    assert unit_path.exists()
    content = unit_path.read_text(encoding="utf-8")
    assert str(executable) in content
    assert ["/bin/launchctl", "unload", str(unit_path)] in [list(argv) for argv in runner.calls]
    assert ["/bin/launchctl", "load", "-w", str(unit_path)] in [list(argv) for argv in runner.calls]


def test_render_launchd_plist_includes_data_dir_when_provided(tmp_path: Path) -> None:
    import plistlib

    plist = plistlib.loads(render_launchd_plist(tmp_path / "modulo", data_dir=tmp_path / "data").encode("utf-8"))
    assert plist["ProgramArguments"] == [str(tmp_path / "modulo"), "start", "--data-dir", str(tmp_path / "data")]
    assert plist["WorkingDirectory"] == str(tmp_path / "data")
    assert plist["StandardOutPath"] == str(tmp_path / "data" / "launcher.log")
    assert plist["StandardErrorPath"] == str(tmp_path / "data" / "launcher.log")


def test_darwin_install_load_failure(darwin_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    unit_path = tmp_path / "LaunchAgents" / LAUNCHD_PLIST_FILENAME
    runner = FakeRunner({("/bin/launchctl", "load"): (1, "load failed")})

    result = install(
        runner=runner,
        unit_path=unit_path,
        executable=executable,
    )
    assert result.enabled is False
    assert result.started is False
    assert any("launchctl load -w" in warning for warning in result.warnings)


def test_darwin_install_retries_the_load(darwin_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3021: a transient launchctl load failure is retried (unload + load)."""
    from farna.launcher import service as service_module

    executable = _executable(tmp_path)
    unit_path = tmp_path / "LaunchAgents" / LAUNCHD_PLIST_FILENAME
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[:2] == ["/bin/launchctl", "load"]:
            loads = sum(1 for call in calls if call[:2] == ["/bin/launchctl", "load"])
            return subprocess.CompletedProcess(argv, 1 if loads == 1 else 0, "", "load failed" if loads == 1 else "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(service_module.time, "sleep", lambda _seconds: None)
    result = install(runner=runner, unit_path=unit_path, executable=executable)

    assert result.enabled is True
    load_indexes = [index for index, call in enumerate(calls) if call[:2] == ["/bin/launchctl", "load"]]
    assert len(load_indexes) == 2
    assert calls[load_indexes[0] + 1][:2] == ["/bin/launchctl", "unload"]


def test_default_runner_bounds_each_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3021: launchctl/systemctl management calls cannot hang the launcher."""
    from farna.launcher import service as service_module

    seen: dict[str, object] = {}

    def timeout(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(service_module.subprocess, "run", timeout)
    result = service_module._default_runner(["systemctl", "--user", "status"])

    assert seen["timeout"] == service_module.MANAGEMENT_COMMAND_TIMEOUT_SECONDS
    assert result.returncode == 124
    assert "timed out" in result.stderr


def test_darwin_uninstall_round_trip(darwin_only: None, tmp_path: Path) -> None:
    unit_path = tmp_path / "LaunchAgents" / LAUNCHD_PLIST_FILENAME
    unit_path.parent.mkdir(parents=True)
    unit_path.write_text("<plist></plist>", encoding="utf-8")
    runner = FakeRunner()

    result = uninstall(
        runner=runner,
        unit_path=unit_path,
    )
    assert result.stopped is True
    assert result.disabled is True
    assert result.unit_removed is True
    assert result.linger_disabled is True
    assert not unit_path.exists()
    assert runner.calls[0] == ["launchctl", "unload", "-w", str(unit_path)]


def test_darwin_uninstall_tolerates_missing_unit(darwin_only: None, tmp_path: Path) -> None:
    unit_path = tmp_path / "missing" / LAUNCHD_PLIST_FILENAME
    runner = FakeRunner({("launchctl", "unload"): (1, "not loaded")})

    result = uninstall(
        runner=runner,
        unit_path=unit_path,
    )
    assert result.stopped is False
    assert result.disabled is False
    assert result.unit_removed is True
    assert any("launchctl unload -w" in warning for warning in result.warnings)


def test_darwin_status(darwin_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    fake_plist = tmp_path / "LaunchAgents" / LAUNCHD_PLIST_FILENAME
    fake_plist.parent.mkdir(parents=True)
    fake_plist.write_text("<plist></plist>", encoding="utf-8")
    monkeypatch.setattr(
        "farna.launcher.service.default_unit_path",
        lambda: fake_plist,
    )

    def fake_collect(data_dir: Path) -> dict[str, object]:
        return {"data_dir": str(data_dir), "initialized": True}

    monkeypatch.setattr(supervisor_module, "collect_status", fake_collect)
    runner = FakeRunner({("launchctl", "list"): (0, f"123 0 {LAUNCHD_LABEL}")})
    payload = status(runner=runner, data_dir=tmp_path / "data")

    assert payload["unit"] == LAUNCHD_PLIST_FILENAME
    assert payload["unit_path"] == str(fake_plist)
    assert payload["active"] == "active"
    assert payload["enabled"] == "enabled"
    assert payload["linger"] == "not_applicable (macOS LaunchAgent starts on login)"
    assert payload["launcher"] == {"data_dir": str(tmp_path / "data"), "initialized": True}


def test_darwin_default_unit_path(darwin_only: None) -> None:
    assert default_unit_path() == default_launchd_plist_path()
    assert default_launchd_plist_path() == Path.home() / "Library" / "LaunchAgents" / LAUNCHD_PLIST_FILENAME


def test_assert_supported_platform_refuses_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    """A platform that is neither Linux, macOS nor Windows is refused loudly."""
    monkeypatch.setattr(sys, "platform", "freebsd14")
    with pytest.raises(ServiceError, match="not implemented on freebsd14"):
        assert_supported_platform()


def test_install_enable_failure_is_warned(linux_only: None, tmp_path: Path) -> None:
    """A failing `enable --now` still returns a result, with the failure warned."""
    executable = _executable(tmp_path)
    runner = FakeRunner({("systemctl", "--user", "enable"): (1, "unit is masked")})
    result = install(
        runner=runner,
        unit_path=tmp_path / "u" / "farna-control.service",
        executable=executable,
    )
    assert result.enabled is False
    assert result.started is False
    assert any("enable --now" in warning and "unit is masked" in warning for warning in result.warnings)


def test_uninstall_linger_oserror_is_warned(linux_only: None, tmp_path: Path) -> None:
    """A missing pkexec warns and documents the sudo fallback instead of raising."""
    executable = tmp_path / "modulo"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:1] == ["pkexec"]:
            raise OSError("pkexec not found")
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = uninstall(runner=runner, unit_path=tmp_path / "u" / "farna-control.service")
    assert result.linger_disabled is False
    assert any("sudo loginctl disable-linger" in warning for warning in result.warnings)


def test_uninstall_warns_when_linger_disable_fails_without_other_warnings(linux_only: None, tmp_path: Path) -> None:
    """A silent linger failure still earns the documented sudo fallback warning."""
    runner = FakeRunner({("pkexec", "loginctl", "disable-linger"): (1, "Access denied")})
    result = uninstall(runner=runner, unit_path=tmp_path / "u" / "farna-control.service")
    assert result.stopped is True
    assert result.disabled is True
    assert result.unit_removed is True
    assert result.linger_disabled is False
    assert any("could not disable linger non-interactively" in warning for warning in result.warnings)


def test_uninstall_warns_when_the_unit_cannot_be_removed(linux_only: None, tmp_path: Path) -> None:
    """A unit path that cannot be unlinked is warned and reported unremoved, never raised."""
    unit_path = tmp_path / "u" / "farna-control.service"
    unit_path.mkdir(parents=True)
    result = uninstall(runner=FakeRunner(), unit_path=unit_path)
    assert result.unit_removed is False
    assert any("could not remove" in warning for warning in result.warnings)


def test_status_reports_error_when_no_default_data_dir(linux_only: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """No usable default data dir surfaces the loud error block instead of raising."""
    from farna.launcher import entry as entry_module

    def refuse() -> Path:
        raise RuntimeError("no usable default data dir")

    monkeypatch.setattr(entry_module, "default_data_dir", refuse)
    payload = status(runner=FakeRunner())
    assert payload["launcher"] == {"error": "no usable default data dir on this platform"}


# ---------------------------------------------------------------------------
# FAR-3046: the pre-rename legacy unit is migrated
# ---------------------------------------------------------------------------


def _unit_dir_with_legacy(tmp_path: Path) -> tuple[Path, Path, Path]:
    unit_dir = tmp_path / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    new_unit = unit_dir / "farna-control.service"
    legacy = unit_dir / LEGACY_UNIT_FILENAME
    legacy.write_text("[Unit]\nDescription=legacy unit\n", encoding="utf-8")
    return unit_dir, new_unit, legacy


def test_install_retires_a_legacy_unit_before_writing_the_new_one(linux_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    runner = FakeRunner()

    install(
        runner=runner,
        unit_path=new_unit,
        executable=executable,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "enable-linger", user],
    )

    assert not legacy.exists()
    assert new_unit.exists()
    argv = [list(call) for call in runner.calls]
    stop = ["systemctl", "--user", "stop", LEGACY_UNIT_FILENAME]
    disable = ["systemctl", "--user", "disable", LEGACY_UNIT_FILENAME]
    enable = ["systemctl", "--user", "enable", "--now", "farna-control.service"]
    assert stop in argv
    assert disable in argv
    assert argv.index(stop) < argv.index(enable)


def test_uninstall_removes_both_the_new_and_legacy_units(linux_only: None, tmp_path: Path) -> None:
    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    new_unit.write_text(render_unit(tmp_path / "modulo"), encoding="utf-8")
    runner = FakeRunner()

    result = uninstall(
        runner=runner,
        unit_path=new_unit,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "disable-linger", user],
    )

    assert result.unit_removed is True
    assert not new_unit.exists()
    assert not legacy.exists()
    argv = [list(call) for call in runner.calls]
    assert ["systemctl", "--user", "stop", LEGACY_UNIT_FILENAME] in argv
    assert ["systemctl", "--user", "disable", LEGACY_UNIT_FILENAME] in argv


def test_status_notes_a_legacy_unit(linux_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module
    import farna.launcher.supervisor as supervisor_module

    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    new_unit.write_text("x", encoding="utf-8")
    monkeypatch.setattr(service_module, "default_unit_path", lambda: new_unit)
    monkeypatch.setattr(supervisor_module, "collect_status", lambda _data_dir: {"initialized": False})

    payload = status(runner=FakeRunner(), data_dir=tmp_path / "data")

    assert payload["unit"] == "farna-control.service"
    assert payload["legacy_unit"] == str(legacy)


def test_install_warns_when_the_legacy_unit_cannot_be_stopped(linux_only: None, tmp_path: Path) -> None:
    """A legacy unit that could not be stopped is KEPT, not unlinked (FAR-3046 review).

    Unlinking the unit file while the old service may still be running would
    leave it running with no unit file, or running alongside the new unit with
    no way to stop it via systemd, so the file stays for a retry.
    """
    executable = _executable(tmp_path)
    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    runner = FakeRunner({("systemctl", "--user", "stop"): (1, "no such unit")})

    result = install(
        runner=runner,
        unit_path=new_unit,
        executable=executable,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "enable-linger", user],
    )

    assert any(f"stop {LEGACY_UNIT_FILENAME}" in warning for warning in result.warnings)
    assert legacy.exists()
    argv = [list(call) for call in runner.calls]
    # `_stop_and_disable` is reused for the legacy unit, so `disable` is still
    # attempted; the file is kept because the stop failed.
    assert ["systemctl", "--user", "disable", LEGACY_UNIT_FILENAME] in argv


def test_install_warns_when_the_legacy_unit_cannot_be_disabled(linux_only: None, tmp_path: Path) -> None:
    """A failed disable is warned; the file is still removed after a clean stop."""
    executable = _executable(tmp_path)
    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    runner = FakeRunner({("systemctl", "--user", "disable"): (1, "no such unit")})

    result = install(
        runner=runner,
        unit_path=new_unit,
        executable=executable,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "enable-linger", user],
    )

    assert any(f"disable {LEGACY_UNIT_FILENAME}" in warning for warning in result.warnings)
    assert not legacy.exists()


def test_install_does_not_retire_the_target_when_it_is_named_like_the_legacy_unit(linux_only: None, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    target = tmp_path / "systemd" / "user" / LEGACY_UNIT_FILENAME
    target.parent.mkdir(parents=True)
    target.write_text("old", encoding="utf-8")
    runner = FakeRunner()

    install(
        runner=runner,
        unit_path=target,
        executable=executable,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "enable-linger", user],
    )

    argv = [list(call) for call in runner.calls]
    assert ["systemctl", "--user", "stop", LEGACY_UNIT_FILENAME] not in argv
    assert target.exists()


def test_install_warns_when_the_legacy_unit_cannot_be_removed(linux_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    executable = _executable(tmp_path)
    _unit_dir, new_unit, legacy = _unit_dir_with_legacy(tmp_path)
    real_unlink = Path.unlink

    def fake_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == legacy:
            raise OSError("locked")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    result = install(
        runner=FakeRunner(),
        unit_path=new_unit,
        executable=executable,
        linger_argv_builder=lambda user: ["pkexec", "loginctl", "enable-linger", user],
    )

    assert any("could not remove" in warning and LEGACY_UNIT_FILENAME in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# FAR-2347: Windows user-scope Task Scheduler service
# ---------------------------------------------------------------------------

_WINDOWS_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
_WINDOWS_QUERY_PREFIX = ("powershell.exe", "-NoProfile", "-NonInteractive", "-Command")


@pytest.fixture
def windows_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Runner-seam tests exercise Windows Task Scheduler logic on any OS."""
    import farna.launcher.service as service_module

    monkeypatch.setattr(sys, "platform", "win32")
    local_app_data = tmp_path / "LocalAppData"
    local_app_data.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(service_module, "resolve_windows_user_id", lambda: "TESTDOMAIN\\tester")
    monkeypatch.setattr(service_module, "is_process_elevated", lambda: False)


def _windows_launcher(tmp_path: Path) -> Path:
    launcher = tmp_path / "bin" / "farna-control.exe"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("stub", encoding="utf-8")
    return launcher


def test_resolve_windows_user_id_uses_domain_and_username(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERDOMAIN", "GUENTER")
    monkeypatch.setenv("USERNAME", "dunca")

    assert resolve_windows_user_id() == "GUENTER\\dunca"


@pytest.mark.parametrize(
    ("domain", "username"),
    [
        (None, "dunca"),
        ("GUENTER", None),
        ("", "dunca"),
        ("GUENTER", ""),
        ("   ", "dunca"),
        ("GUENTER", "   "),
    ],
)
def test_resolve_windows_user_id_requires_domain_and_username(
    monkeypatch: pytest.MonkeyPatch,
    domain: str | None,
    username: str | None,
) -> None:
    if domain is None:
        monkeypatch.delenv("USERDOMAIN", raising=False)
    else:
        monkeypatch.setenv("USERDOMAIN", domain)
    if username is None:
        monkeypatch.delenv("USERNAME", raising=False)
    else:
        monkeypatch.setenv("USERNAME", username)

    with pytest.raises(ServiceError, match="USERDOMAIN and USERNAME"):
        resolve_windows_user_id()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (r"C:\data", r"C:\data"),
        (r"C:\data dir", '"C:\\data dir"'),
        ("C:\\data dir\\", '"C:\\data dir\\\\"'),
        ('say "hi"', '"say \\"hi\\""'),
    ],
)
def test_windows_quote_argument_uses_c_runtime_quoting(value: str, expected: str) -> None:
    import farna.launcher.service as service_module

    assert service_module._windows_quote_argument(value) == expected


def test_render_windows_task_xml_contract_and_purity(tmp_path: Path) -> None:
    from defusedxml import ElementTree

    executable = tmp_path / "bin" / "farna-control.exe"
    xml = render_windows_task_xml(executable)
    assert xml == render_windows_task_xml(executable)
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    root = ElementTree.fromstring(xml.encode("utf-8"))
    assert root.tag == "{http://schemas.microsoft.com/windows/2004/02/mit/task}Task"
    assert root.find(".//t:LogonTrigger", _WINDOWS_TASK_NS) is not None
    principal = root.find(".//t:Principals/t:Principal", _WINDOWS_TASK_NS)
    assert principal is not None
    assert principal.findtext("t:LogonType", namespaces=_WINDOWS_TASK_NS) == "InteractiveToken"
    assert principal.findtext("t:RunLevel", namespaces=_WINDOWS_TASK_NS) == "LeastPrivilege"
    settings = root.find(".//t:Settings", _WINDOWS_TASK_NS)
    assert settings is not None
    assert settings.findtext("t:MultipleInstancesPolicy", namespaces=_WINDOWS_TASK_NS) == "IgnoreNew"
    assert settings.findtext("t:ExecutionTimeLimit", namespaces=_WINDOWS_TASK_NS) == "PT0S"
    assert root.find(".//t:Settings/t:RestartOnFailure", _WINDOWS_TASK_NS) is None
    assert "RestartOnFailure" not in xml
    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=_WINDOWS_TASK_NS) == str(executable)
    assert root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=_WINDOWS_TASK_NS) == "start"


def test_render_windows_task_xml_escapes_special_paths_and_quotes_spaced_data_dir(tmp_path: Path) -> None:
    from defusedxml import ElementTree

    executable = tmp_path / "dir with spaces" / "farna<&>control.exe"
    data_dir = tmp_path / "data dir & more"
    xml = render_windows_task_xml(executable, data_dir=data_dir, user_id="user<&>")
    assert "&amp;" in xml
    assert "&lt;" in xml
    assert "&gt;" in xml
    root = ElementTree.fromstring(xml.encode("utf-8"))
    assert root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=_WINDOWS_TASK_NS) == str(executable)
    assert root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=_WINDOWS_TASK_NS) == f'start --data-dir "{data_dir}"'
    user_ids = [node.text for node in root.findall(".//t:UserId", _WINDOWS_TASK_NS)]
    assert user_ids == ["user<&>", "user<&>"]


def test_render_windows_task_xml_unquoted_data_dir_without_spaces(tmp_path: Path) -> None:
    from defusedxml import ElementTree

    data_dir = tmp_path / "data"
    xml = render_windows_task_xml(tmp_path / "bin" / "farna-control.exe", data_dir=data_dir)
    root = ElementTree.fromstring(xml.encode("utf-8"))
    assert root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=_WINDOWS_TASK_NS) == f"start --data-dir {data_dir}"


def test_default_windows_task_xml_path_uses_localappdata(windows_only: None) -> None:
    expected = Path(os.environ["LOCALAPPDATA"]) / "Farna Control" / "service" / WINDOWS_TASK_XML_FILENAME
    assert default_windows_task_xml_path() == expected
    assert default_unit_path() == expected


def test_default_windows_task_xml_path_requires_localappdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    with pytest.raises(ServiceError, match="LOCALAPPDATA"):
        default_windows_task_xml_path()


def test_windows_install_writes_xml_registers_and_starts(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    data_dir = tmp_path / "data"
    runner = FakeRunner()

    result = install(runner=runner, unit_path=target, executable=executable, data_dir=data_dir)

    assert result.unit_path == target
    assert result.executable == executable
    assert result.enabled is True
    assert result.started is True
    assert result.linger_enabled is None
    assert not result.warnings
    content = target.read_text(encoding="utf-8")
    assert "<UserId>TESTDOMAIN\\tester</UserId>" in content
    assert f"<Command>{executable}</Command>" in content
    assert f"<Arguments>start --data-dir {data_dir}</Arguments>" in content
    assert [list(call) for call in runner.calls] == [
        [SCHTASKS_EXE, "/Create", "/TN", WINDOWS_TASK_NAME, "/XML", str(target), "/F"],
        [SCHTASKS_EXE, "/Run", "/TN", WINDOWS_TASK_NAME],
    ]


def test_windows_install_defaults_to_localappdata_task_xml(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    runner = FakeRunner()

    result = install(runner=runner, executable=executable)

    expected = Path(os.environ["LOCALAPPDATA"]) / "Farna Control" / "service" / WINDOWS_TASK_XML_FILENAME
    assert result.unit_path == expected
    assert expected.is_file()
    assert "<Arguments>start</Arguments>" in expected.read_text(encoding="utf-8")
    assert [SCHTASKS_EXE, "/Create", "/TN", WINDOWS_TASK_NAME, "/XML", str(expected), "/F"] in [list(call) for call in runner.calls]


def test_windows_reinstall_replaces_existing_task_definition(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    target.parent.mkdir(parents=True)
    target.write_text("old task definition", encoding="utf-8")
    runner = FakeRunner()

    result = install(runner=runner, unit_path=target, executable=executable)

    assert result.enabled is True
    assert result.started is True
    assert not result.warnings
    content = target.read_text(encoding="utf-8")
    assert "old task definition" not in content
    assert f"<Command>{executable}</Command>" in content
    create_calls = [call for call in runner.calls if "/Create" in call]
    assert len(create_calls) == 1
    assert create_calls[0][-1] == "/F"


def test_windows_install_create_failure_warns_and_does_not_run(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    runner = FakeRunner({(SCHTASKS_EXE, "/Create"): (1, "Access denied")})

    result = install(runner=runner, unit_path=target, executable=executable)

    assert result.enabled is False
    assert result.started is False
    assert len(runner.calls) == 1
    assert not target.exists()
    assert any("schtasks /Create" in warning for warning in result.warnings)
    assert any("Access denied" in warning for warning in result.warnings)


def test_windows_install_create_failure_warns_when_xml_cleanup_fails(
    windows_only: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    runner = FakeRunner({(SCHTASKS_EXE, "/Create"): (1, "Access denied")})
    real_unlink = Path.unlink

    def fake_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == target:
            raise OSError("locked by another process")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    result = install(runner=runner, unit_path=target, executable=executable)

    assert result.enabled is False
    assert result.started is False
    assert target.exists()
    assert any("schtasks /Create" in warning for warning in result.warnings)
    assert any("could not remove" in warning and str(target) in warning for warning in result.warnings)


def test_windows_install_run_failure_warns(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    runner = FakeRunner({(SCHTASKS_EXE, "/Run"): (1, "already running")})

    result = install(runner=runner, unit_path=target, executable=executable)

    assert result.enabled is True
    assert result.started is False
    assert target.exists()
    assert [list(call) for call in runner.calls] == [
        [SCHTASKS_EXE, "/Create", "/TN", WINDOWS_TASK_NAME, "/XML", str(target), "/F"],
        [SCHTASKS_EXE, "/Run", "/TN", WINDOWS_TASK_NAME],
    ]
    assert any("schtasks /Run" in warning for warning in result.warnings)
    assert any("already running" in warning for warning in result.warnings)


def test_windows_install_runner_oserror_is_warned(windows_only: None, tmp_path: Path) -> None:
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME

    def raising_runner(_argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("schtasks.exe not found")

    result = install(runner=raising_runner, unit_path=target, executable=executable)

    assert result.enabled is False
    assert result.started is False
    assert any("schtasks.exe not found" in warning for warning in result.warnings)


def test_windows_install_refuses_elevated_process(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module

    monkeypatch.setattr(service_module, "is_process_elevated", lambda: True)
    executable = _windows_launcher(tmp_path)
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    runner = FakeRunner()

    with pytest.raises(ServiceError, match="elevated"):
        install(runner=runner, unit_path=target, executable=executable)

    assert not runner.calls
    assert not target.exists()


def test_is_process_elevated_is_false_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert is_process_elevated() is False


def test_windows_elevation_uses_shell32_is_user_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    class _FakeShell32:
        def __init__(self, answer: int) -> None:
            self._answer = answer

        def IsUserAnAdmin(self) -> int:  # noqa: N802 - mirrors the Win32 API name
            return self._answer

    class _FakeWindll:
        def __init__(self, answer: int) -> None:
            self.shell32 = _FakeShell32(answer)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(service_module.ctypes, "windll", _FakeWindll(1), raising=False)
    assert is_process_elevated() is True
    monkeypatch.setattr(service_module.ctypes, "windll", _FakeWindll(0), raising=False)
    assert is_process_elevated() is False


def test_windows_elevation_fails_closed_without_windll(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(service_module.ctypes, "windll", raising=False)
    assert is_process_elevated() is True


def test_windows_elevation_fails_closed_without_shell32(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    class _EmptyWindll:
        pass

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(service_module.ctypes, "windll", _EmptyWindll(), raising=False)
    assert is_process_elevated() is True


def test_windows_elevation_fails_closed_when_probe_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    class _RaisingShell32:
        def IsUserAnAdmin(self) -> int:  # noqa: N802 - mirrors the Win32 API name
            raise OSError("probe failed")

    class _RaisingWindll:
        shell32 = _RaisingShell32()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(service_module.ctypes, "windll", _RaisingWindll(), raising=False)
    assert is_process_elevated() is True


def test_windows_uninstall_ends_deletes_and_removes_xml(windows_only: None, tmp_path: Path) -> None:
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    target.parent.mkdir(parents=True)
    target.write_text("<Task/>", encoding="utf-8")
    runner = FakeRunner()

    result = uninstall(runner=runner, unit_path=target)

    assert result.stopped is True
    assert result.disabled is True
    assert result.unit_removed is True
    assert result.linger_disabled is True
    assert not result.warnings
    assert not target.exists()
    assert [list(call) for call in runner.calls] == [
        [SCHTASKS_EXE, "/End", "/TN", WINDOWS_TASK_NAME],
        [SCHTASKS_EXE, "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"],
    ]


def test_windows_uninstall_tolerates_missing_task_and_file(windows_only: None, tmp_path: Path) -> None:
    target = tmp_path / "gone" / WINDOWS_TASK_XML_FILENAME
    runner = FakeRunner(
        {
            (SCHTASKS_EXE, "/End"): (1, "task is not running"),
            (SCHTASKS_EXE, "/Delete"): (1, "cannot find the task"),
        }
    )

    result = uninstall(runner=runner, unit_path=target)

    assert result.stopped is False
    assert result.disabled is False
    assert result.unit_removed is True
    assert any("schtasks /End" in warning for warning in result.warnings)
    assert any("schtasks /Delete" in warning for warning in result.warnings)
    assert any("cannot find the task" in warning for warning in result.warnings)


def test_windows_uninstall_warns_when_xml_cannot_be_removed(windows_only: None, tmp_path: Path) -> None:
    target = tmp_path / "tasks" / WINDOWS_TASK_XML_FILENAME
    target.parent.mkdir(parents=True)
    target.write_text("<Task/>", encoding="utf-8")
    real_unlink = Path.unlink

    def fake_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == target:
            raise OSError("locked by another process")
        real_unlink(self, *args, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(Path, "unlink", fake_unlink)
        result = uninstall(runner=FakeRunner(), unit_path=target)
    finally:
        monkeypatch.undo()

    assert result.stopped is True
    assert result.disabled is True
    assert result.unit_removed is False
    assert any("could not remove" in warning for warning in result.warnings)


def test_windows_uninstall_runner_oserror_is_warned(windows_only: None, tmp_path: Path) -> None:
    target = tmp_path / "gone" / WINDOWS_TASK_XML_FILENAME

    def raising_runner(_argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("schtasks.exe not found")

    result = uninstall(runner=raising_runner, unit_path=target)

    assert result.stopped is False
    assert result.disabled is False
    assert result.unit_removed is True
    assert any("schtasks.exe not found" in warning for warning in result.warnings)


def test_windows_status_running(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"data_dir": str(data_dir), "initialized": True})
    runner = FakeRunner({_WINDOWS_QUERY_PREFIX: (0, "Running\n")})

    payload = status(runner=runner, data_dir=tmp_path / "data")

    expected_path = Path(os.environ["LOCALAPPDATA"]) / "Farna Control" / "service" / WINDOWS_TASK_XML_FILENAME
    assert payload["unit"] == WINDOWS_TASK_NAME
    assert payload["unit_path"] == str(expected_path)
    assert payload["enabled"] == "enabled"
    assert payload["active"] == "active"
    assert "state_error" not in payload
    assert payload["linger"] == "not_applicable (Windows Task Scheduler runs at logon)"
    assert payload["launcher"] == {"data_dir": str(tmp_path / "data"), "initialized": True}
    assert runner.calls[0][:4] == list(_WINDOWS_QUERY_PREFIX)
    assert len(runner.calls[0]) == 5


def test_windows_status_maps_enum_states(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"initialized": False})
    cases = (
        ("Ready\n", "enabled", "inactive", None),
        ("Disabled\n", "disabled", "inactive", None),
        ("Queued\n", "enabled", "active", None),
        ("Running\n", "enabled", "active", None),
        ("Bogus\n", "unknown", "unknown", "Bogus"),
    )
    for raw_state, expected_enabled, expected_active, error_fragment in cases:
        runner = FakeRunner({_WINDOWS_QUERY_PREFIX: (0, raw_state)})
        payload = status(runner=runner, data_dir=tmp_path / "data")
        assert payload["enabled"] == expected_enabled
        assert payload["active"] == expected_active
        if error_fragment is None:
            assert "state_error" not in payload
        else:
            assert error_fragment in payload["state_error"]


def test_windows_status_missing_task(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"initialized": False})
    runner = FakeRunner({_WINDOWS_QUERY_PREFIX: (0, f"{WINDOWS_TASK_NOT_FOUND_SENTINEL}\n")})

    payload = status(runner=runner, data_dir=tmp_path / "data")

    assert payload["enabled"] == "disabled"
    assert payload["active"] == "inactive"
    assert "state_error" not in payload


def test_windows_status_query_failure_is_unknown(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"initialized": False})
    runner = FakeRunner({_WINDOWS_QUERY_PREFIX: (2, "")})

    payload = status(runner=runner, data_dir=tmp_path / "data")

    assert payload["enabled"] == "unknown"
    assert payload["active"] == "unknown"
    assert "exit code 2" in payload["state_error"]


def test_windows_status_empty_query_output_is_unknown(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"initialized": False})
    runner = FakeRunner({_WINDOWS_QUERY_PREFIX: (0, "")})

    payload = status(runner=runner, data_dir=tmp_path / "data")

    assert payload["enabled"] == "unknown"
    assert payload["active"] == "unknown"
    assert payload["state_error"] == "Task Scheduler query returned no state"


def test_windows_status_query_oserror_is_unknown(windows_only: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: {"initialized": False})

    def raising_runner(_argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("powershell not found")

    payload = status(runner=raising_runner, data_dir=tmp_path / "data")

    assert payload["enabled"] == "unknown"
    assert payload["active"] == "unknown"
    assert "powershell not found" in payload["state_error"]
