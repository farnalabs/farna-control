"""OS service management for the single-install launcher (FAR-674, ADR 031).

Management surface for a user-scoped service running ``farna-control start`` in
the FOREGROUND as the installing user. Linux uses a **systemd USER unit**;
macOS uses a **launchd LaunchAgent**. Windows service management remains a
TODO(P3) seam and refuses loudly here. This module describes the service
support seam; it does not claim that a signed or notarized macOS artifact is
published.

SERVICE-MODE CONTRACT (co-design with the OS manager, locked by tests):

* **The in-app supervisor runs IDENTICALLY in service mode.** The
  supervisor owns CHILD restart — backoff, the sliding-window crash cap,
  and ordered teardown — exactly as in the foreground; the OS manager owns
  ONLY the launcher's own restart. The unit is written so the two layers
  never fight (see below).
* **Terminal degraded leaves the service STOPPED.** When the in-app crash
  cap trips, the launcher exits with :data:`policy.DEGRADED_EXIT_CODE`
  (75), which the unit lists in ``SuccessExitStatus``: systemd records the
  exit as SUCCESS, so ``Restart=on-failure`` does NOT fire and the service
  stays stopped until the operator resumes with
  ``farna-control start --clear-degraded``. There is no exit code that would make
  systemd out-restart the launcher's own cap.
* **Co-designed restart budget.** The unit's ``StartLimitIntervalSec``/
  ``StartLimitBurst`` mirror :data:`policy.CRASH_WINDOW_SECONDS`/
  :data:`policy.CRASH_CAP` — systemd tolerates exactly as many launcher
  crashes inside the launcher's own window as the launcher itself
  tolerates, so neither layer oustrips the other.

Remaining facts this module encodes:

* Data dir: the user-scoped default (``~/.local/share/farna-control/data`` via
  the entry's ``default_data_dir``; an existing ``~/.local/share/modulo/data``
  is kept for a pre-rename install, FAR-3046) — machine-wide dirs are a future
  extension per ADR 031, so the unit runs plain ``farna-control start`` with no
  override.
* Executable assumption (documented seam): the INSTALLED launcher, resolved
  from ``sys.argv[0]`` (a wheel/venv install whose console-script entry point
  is executing) or, for the native Linux tarball/.deb whose bundle launcher runs
  ``python3 -c`` (so ``sys.argv[0]`` is ``-c``), from
  ``$FARNA_CONTROL_INSTALL_ROOT/current/launcher`` — falling back to the
  ``farna-control`` shim, then the legacy ``modulo`` script on PATH.
  Frozen/zipapp deployments would need a different resolution; not supported
  here.
* Linger: ``loginctl enable-linger`` typically requires privileges — this
  module tries ``pkexec`` first and, on failure, PRINTS the documented
  ``sudo loginctl enable-linger <user>`` fallback command instead of
  failing the install (``service status`` surfaces the linger state).
* Elevated first boot is REFUSED (ACL-poisoning guard): a user unit
  installed as root would run the bundled Postgres as root and brick the
  data dir's ownership on every later unprivileged boot.
"""

from __future__ import annotations

import contextlib
import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from farna.db.alignment import EXIT_DATABASE_AHEAD
from farna.launcher import policy
from farna.launcher.env_contract import INSTALL_ROOT_ENV, read_env
from farna.launcher.platform import is_windows

# The published console-script name for a wheel/venv install (also historically
# the unit's ExecStart program). The native Linux tarball and .deb install a
# ``farna-control`` shim instead, so PATH resolution tries that FIRST (FAR-3029).
CONSOLE_SCRIPT_NAME = "modulo"
CONSOLE_SCRIPT_NAME_CURRENT = "farna-control"
# Every Linux wrapper (bundle launcher, install.sh shim, deb wrapper) exports the
# install root; the launcher inside it is the authoritative executable.
INSTALL_ROOT_LAUNCHER_RELATIVE_PATH = Path("current") / "launcher"
# The current systemd user unit and the pre-rename (FAR-3046) unit it migrates.
UNIT_FILENAME = "farna-control.service"
LEGACY_UNIT_FILENAME = "modulo.service"
LAUNCHD_LABEL = "dev.farna.control.launcher"
LAUNCHD_PLIST_FILENAME = f"{LAUNCHD_LABEL}.plist"
# The pre-rebrand LaunchAgent retired by the FAR-3021 migration (read-only
# reference: the migration unloads and removes it, never installs it).
LEGACY_LAUNCHD_LABEL = "run.modulo.launcher"
LEGACY_LAUNCHD_PLIST_FILENAME = f"{LEGACY_LAUNCHD_LABEL}.plist"
# The macOS system launchctl and the bound for every management command.
LAUNCHCTL = "/bin/launchctl"
MANAGEMENT_COMMAND_TIMEOUT_SECONDS = 30.0
LAUNCHCTL_INSTALL_ATTEMPTS = 3
LAUNCHCTL_RETRY_DELAY_SECONDS = 1.0
# PID-1 systemd marker; on hosts without it, `systemctl --user` is probed.
SYSTEMD_MARKER_PATH = Path("/run/systemd/system")

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]

__all__ = [
    "CONSOLE_SCRIPT_NAME",
    "CONSOLE_SCRIPT_NAME_CURRENT",
    "LAUNCHD_LABEL",
    "LAUNCHD_PLIST_FILENAME",
    "LEGACY_LAUNCHD_LABEL",
    "LEGACY_LAUNCHD_PLIST_FILENAME",
    "LEGACY_UNIT_FILENAME",
    "UNIT_FILENAME",
    "ServiceError",
    "ServiceInstallResult",
    "ServiceUninstallResult",
    "assert_linux",
    "assert_not_elevated",
    "assert_systemd_available",
    "default_launchd_plist_path",
    "default_unit_path",
    "install",
    "render_launchd_plist",
    "render_unit",
    "resolve_executable",
    "resolve_username",
    "status",
    "uninstall",
]


class ServiceError(RuntimeError):
    """Raised when the service surface cannot proceed (surfaced to the CLI)."""


@dataclass
class ServiceInstallResult:
    """Outcome of ``farna-control service install``."""

    unit_path: Path
    executable: Path
    enabled: bool
    started: bool
    linger_enabled: bool
    warnings: list[str] = field(default_factory=list)


@dataclass
class ServiceUninstallResult:
    """Outcome of ``farna-control service uninstall`` (best-effort by design)."""

    unit_removed: bool
    stopped: bool
    disabled: bool
    linger_disabled: bool
    warnings: list[str] = field(default_factory=list)


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one bounded management command (argv-only, no shell) and capture output."""
    try:
        return subprocess.run(  # noqa: S603 — argv built from module constants only
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=MANAGEMENT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            argv,
            124,
            "",
            f"command timed out after {int(MANAGEMENT_COMMAND_TIMEOUT_SECONDS)}s: {exc}",
        )


def assert_linux() -> None:
    """Refuse unsupported service platforms loudly (Windows = TODO(P3))."""
    if is_windows():
        raise ServiceError("Windows service lifecycle requires Task Scheduler validation with the native installer (FAR-2229); use `farna-control start` directly until that validation is complete")
    if sys.platform not in ("linux", "darwin"):
        raise ServiceError(f"The service install is not implemented on {sys.platform} yet; use `farna-control start` directly meanwhile.")


def assert_not_elevated() -> None:
    """Refuse an elevated install (ACL-poisoning guard, mirrors the doctor)."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid == 0:
        raise ServiceError("refusing to install the service as root/sudo: a root-owned user unit runs the launcher and bundled Postgres as root and bricks the data dir's ownership for every later unprivileged boot — install as the unprivileged user that owns the data dir")


def assert_systemd_available(runner: CommandRunner, *, marker_path: Path = SYSTEMD_MARKER_PATH) -> None:
    """Refuse non-systemd hosts with the remedy first (FAR-3042)."""
    if marker_path.is_dir():
        return
    no_systemd = "This machine has no systemd, so `farna-control service install` cannot run. Run the app directly instead:\n  farna-control start --detach"
    try:
        probe = runner(["systemctl", "--user", "is-system-running"])
    except OSError as exc:
        raise ServiceError(no_systemd) from exc
    if probe.returncode != 0:
        raise ServiceError(no_systemd)


def resolve_executable(argv0: str | None = None) -> Path:
    """Resolve the INSTALLED launcher executable.

    The unit must run the installed binary, not a temp/dev path. There are two
    shapes to handle (FAR-3029):

    * a wheel/venv install, where ``sys.argv[0]`` is the executing console
      script, so that path is the authoritative answer;
    * the native Linux tarball or ``.deb``, whose bundle launcher runs the CLI
      through ``python3 -c ...``: inside it ``sys.argv[0]`` is ``-c``, which is
      not an executable file. Every such wrapper exports
      ``FARNA_CONTROL_INSTALL_ROOT``; ``<root>/current/launcher`` is then the
      real executable.

    When neither the argv0 candidate nor the install-root launcher resolves,
    fall back to PATH: the current ``farna-control`` shim first, then the legacy
    ``modulo`` console script.
    """
    candidate = Path(argv0 if argv0 is not None else sys.argv[0] or CONSOLE_SCRIPT_NAME)
    resolved = candidate.expanduser().resolve()
    if resolved.is_file() and os.access(resolved, os.X_OK):
        return resolved

    install_root = read_env(os.environ, INSTALL_ROOT_ENV)
    if install_root:
        launcher = Path(install_root).expanduser() / INSTALL_ROOT_LAUNCHER_RELATIVE_PATH
        with contextlib.suppress(OSError):
            launcher = launcher.resolve()
        if launcher.is_file() and os.access(launcher, os.X_OK):
            return launcher

    for name in (CONSOLE_SCRIPT_NAME_CURRENT, CONSOLE_SCRIPT_NAME):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    raise ServiceError(f"could not resolve the installed `farna-control` executable (sys.argv[0] is not an executable file, no {INSTALL_ROOT_ENV} launcher resolved and no `farna-control` is on PATH) — install the farna-control Linux tarball or .deb (or the wheel) and retry")


def resolve_username() -> str:
    """The installing (and service-running) user.

    ``getpass.getuser`` is the cross-platform resolver (POSIX uid → name,
    Windows env vars). This keeps the service module importable everywhere for
    the test seams even though Windows service management remains unsupported.
    """
    import getpass

    return str(getpass.getuser())


def default_launchd_plist_path() -> Path:
    """The launchd user LaunchAgent location for the installing user."""
    return Path.home() / "Library" / "LaunchAgents" / LAUNCHD_PLIST_FILENAME


def default_unit_path() -> Path:
    """The systemd user-unit or launchd LaunchAgent location for the installing user."""
    if sys.platform == "darwin":
        return default_launchd_plist_path()
    return Path.home() / ".config" / "systemd" / "user" / UNIT_FILENAME


def default_legacy_unit_path() -> Path:
    """The pre-rename Linux systemd user unit (the FAR-3046 migration source)."""
    return Path.home() / ".config" / "systemd" / "user" / LEGACY_UNIT_FILENAME


def _legacy_unit_path_for(target: Path) -> Path:
    """The pre-rename unit beside *target* (same directory)."""
    return target.parent / LEGACY_UNIT_FILENAME


def _retire_legacy_unit(runner: CommandRunner, target: Path, warnings: list[str]) -> None:
    """Best-effort stop/disable/remove a pre-rename ``modulo.service`` unit.

    A pre-rename install keeps its user unit under the OLD name; installing or
    uninstalling the new unit must not leave it enabled and running alongside
    (FAR-3046). A missing legacy unit is not an error; every failure is warned,
    never raised, and the actual unit file is removed only when it exists.
    """
    legacy = _legacy_unit_path_for(target)
    if legacy == target or not legacy.exists():
        return
    stop = _systemctl(runner, ["stop", LEGACY_UNIT_FILENAME])
    if stop.returncode != 0:
        detail = (stop.stderr or stop.stdout or "").strip()
        warnings.append(f"`systemctl --user stop {LEGACY_UNIT_FILENAME}` failed while retiring the legacy unit; leaving {legacy} in place so a still-running legacy service is not left without a unit file: {detail or stop.returncode}")
        # Do not unlink a unit we could not stop: removing it now would leave a
        # running legacy service with no unit file, or one running alongside the
        # new unit with no way to stop it via systemd (FAR-3046 review).
        return
    disable = _systemctl(runner, ["disable", LEGACY_UNIT_FILENAME])
    if disable.returncode != 0:
        detail = (disable.stderr or disable.stdout or "").strip()
        warnings.append(f"`systemctl --user disable {LEGACY_UNIT_FILENAME}` failed while retiring the legacy unit (may already be gone): {detail or disable.returncode}")
    try:
        legacy.unlink(missing_ok=True)
    except OSError as exc:
        warnings.append(f"could not remove the legacy unit {legacy}: {exc}")


def render_launchd_plist(executable: Path, *, data_dir: Path | None = None) -> str:
    """Render the shared macOS LaunchAgent contract used by CLI and installer."""
    arguments = [str(executable), "start"]
    payload = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": arguments,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ProcessType": "Interactive",
    }
    if data_dir is not None:
        arguments.extend(["--data-dir", str(data_dir)])
        # launchd otherwise sends stdout/stderr to /dev/null.  Keep the
        # launcher in its foreground service mode, but make pre-child-spawn
        # failures observable and give relative-path consumers a stable cwd.
        payload.update(
            {
                "WorkingDirectory": str(data_dir),
                "StandardOutPath": str(data_dir / "launcher.log"),
                "StandardErrorPath": str(data_dir / "launcher.log"),
            }
        )
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def render_unit(executable: Path) -> str:
    """Render the user unit (pure — locked byte-for-byte by tests).

    Carries the service-mode contract in its comments: the in-app
    supervisor owns child restart, systemd owns only the launcher restart,
    the degraded exit code is listed as SUCCESS, and the restart budget
    mirrors the launcher's own crash cap (all values single-sourced from
    :mod:`farna.launcher.policy`).
    """
    lines = [
        "[Unit]",
        "Description=Farna Control single-install launcher (bundled Postgres/Redis + API)",
        "After=network-online.target",
        "Wants=network-online.target",
        "# Co-designed with the launcher's own crash cap (farna.launcher.policy): the",
        "# in-app supervisor restarts failing children with backoff and trips its terminal",
        "# degraded state within this same window, so systemd's restart budget must not",
        "# out-shout it.",
        f"StartLimitIntervalSec={int(policy.CRASH_WINDOW_SECONDS)}s",
        f"StartLimitBurst={int(policy.CRASH_CAP)}",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={executable} start",
        "# The in-app supervisor owns CHILD restart (backoff + crash cap + ordered",
        "# teardown); systemd owns ONLY the launcher's own restart.",
        "Restart=on-failure",
        f"RestartSec={int(policy.SERVICE_RESTART_SECONDS)}s",
        f"# Terminal degraded (crash cap exhausted) exits {int(policy.DEGRADED_EXIT_CODE)} on",
        "# purpose; listing it as success makes systemd leave the service STOPPED instead",
        "# of fighting the launcher's own cap. Resume with `farna-control start --clear-degraded`.",
        f"SuccessExitStatus={int(policy.DEGRADED_EXIT_CODE)}",
        # FAR-2659: a database from a newer release is refused with its own
        # status. Retrying cannot fix a mismatched database/app pairing, so
        # systemd must NOT restart the launcher into the same refusal: the
        # unit is left FAILED (not "success") until the operator resolves it.
        f"RestartPreventExitStatus={int(EXIT_DATABASE_AHEAD)}",
        "KillSignal=SIGTERM",
        "TimeoutStopSec=90s",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _systemctl(runner: CommandRunner, args: list[str]) -> subprocess.CompletedProcess[str]:
    return runner(["systemctl", "--user", *args])


def install(
    *,
    runner: CommandRunner | None = None,
    unit_path: Path | None = None,
    executable: Path | None = None,
    data_dir: Path | None = None,
    linger_argv_builder: Callable[[str], list[str]] | None = None,
) -> ServiceInstallResult:
    """Install, enable + start the user service (systemd or launchd); enable linger (best-effort)."""
    runner = runner if runner is not None else _default_runner
    assert_linux()
    assert_not_elevated()
    resolved_executable = executable if executable is not None else resolve_executable()
    if not resolved_executable.is_absolute():
        raise ServiceError(f"the resolved modulo executable must be absolute for ExecStart: {resolved_executable}")

    if sys.platform == "darwin":
        target = unit_path if unit_path is not None else default_launchd_plist_path()
        return _install_launchd(runner, target, resolved_executable, data_dir=data_dir)

    assert_systemd_available(runner)
    target = unit_path if unit_path is not None else default_unit_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    # Retire a pre-rename unit BEFORE writing the new one, so a legacy service
    # cannot keep running alongside it (FAR-3046).
    _retire_legacy_unit(runner, target, warnings)
    target.write_text(render_unit(resolved_executable), encoding="utf-8")
    with contextlib.suppress(OSError):
        target.chmod(0o644)

    reload_result = _systemctl(runner, ["daemon-reload"])
    enable_result = _systemctl(runner, ["enable", "--now", UNIT_FILENAME])
    enabled = enable_result.returncode == 0
    if not enabled:
        detail = (enable_result.stderr or enable_result.stdout or "").strip()
        warnings.append(f"`systemctl --user enable --now` failed: {detail or enable_result.returncode}")
    linger_enabled = _enable_linger(runner, warnings, linger_argv_builder=linger_argv_builder)
    if reload_result.returncode != 0:
        detail = (reload_result.stderr or reload_result.stdout or "").strip()
        warnings.append(f"`systemctl --user daemon-reload` failed: {detail or reload_result.returncode}")
    return ServiceInstallResult(
        unit_path=target,
        executable=resolved_executable,
        enabled=enabled,
        started=enabled,  # enable --now starts the unit when enable succeeds
        linger_enabled=linger_enabled,
        warnings=warnings,
    )


def _load_launch_agent(runner: CommandRunner, target: Path) -> subprocess.CompletedProcess[str]:
    """Unload then ``launchctl load -w`` with a bounded retry; return the last result."""
    last = runner([LAUNCHCTL, "unload", str(target)])
    for attempt in range(1, LAUNCHCTL_INSTALL_ATTEMPTS + 1):
        last = runner([LAUNCHCTL, "load", "-w", str(target)])
        if last.returncode == 0:
            return last
        if attempt < LAUNCHCTL_INSTALL_ATTEMPTS:
            time.sleep(LAUNCHCTL_RETRY_DELAY_SECONDS)
            runner([LAUNCHCTL, "unload", str(target)])
    return last


def _install_launchd(
    runner: CommandRunner,
    target: Path,
    executable: Path,
    data_dir: Path | None = None,
) -> ServiceInstallResult:
    """Write the shared LaunchAgent, then load it with ``launchctl load -w``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_launchd_plist(executable, data_dir=data_dir), encoding="utf-8")
    with contextlib.suppress(OSError):
        target.chmod(0o644)

    warnings: list[str] = []
    load_result = _load_launch_agent(runner, target)
    enabled = load_result.returncode == 0
    if not enabled:
        detail = (load_result.stderr or load_result.stdout or "").strip()
        warnings.append(f"`launchctl load -w` failed: {detail or load_result.returncode}")
    return ServiceInstallResult(
        unit_path=target,
        executable=executable,
        enabled=enabled,
        started=enabled,
        linger_enabled=True,
        warnings=warnings,
    )


def _enable_linger(runner: CommandRunner, warnings: list[str], *, linger_argv_builder: Callable[[str], list[str]] | None) -> bool:
    """``loginctl enable-linger`` via pkexec; prints the sudo fallback on failure."""
    username = resolve_username()
    argv = (
        linger_argv_builder(username)
        if linger_argv_builder is not None
        else [
            "pkexec",
            "loginctl",
            "enable-linger",
            username,
        ]
    )
    try:
        result = runner(argv)
    except OSError as exc:
        warnings.append(f"linger could not be granted non-interactively ({exc}): run `sudo loginctl enable-linger {username}` so the service survives logout")
        return False
    if result.returncode == 0:
        return True
    detail = (result.stderr or result.stdout or "").strip()
    warnings.append(f"`pkexec loginctl enable-linger {username}` did not succeed ({detail or result.returncode}); documented fallback: `sudo loginctl enable-linger {username}` (linger keeps the user service alive after logout)")
    return False


def uninstall(
    *,
    runner: CommandRunner | None = None,
    unit_path: Path | None = None,
    linger_argv_builder: Callable[[str], list[str]] | None = None,
) -> ServiceUninstallResult:
    """Stop, disable, remove the unit/LaunchAgent, disable linger (best-effort, warned)."""
    runner = runner if runner is not None else _default_runner
    assert_linux()
    target = unit_path if unit_path is not None else default_unit_path()

    if sys.platform == "darwin":
        return _uninstall_launchd(runner, target)

    return _uninstall_systemd(runner, target, linger_argv_builder)


def _uninstall_launchd(runner: CommandRunner, target: Path) -> ServiceUninstallResult:
    """Unload the LaunchAgent, then remove its plist (best-effort, warned)."""
    warnings: list[str] = []
    unload_result = runner(["launchctl", "unload", "-w", str(target)])
    stopped = unload_result.returncode == 0
    if not stopped:
        detail = (unload_result.stderr or unload_result.stdout or "").strip()
        warnings.append(f"`launchctl unload -w` failed (service may not be loaded): {detail}")
    removed = _remove_target(target, warnings)
    return ServiceUninstallResult(
        unit_removed=removed,
        stopped=stopped,
        disabled=stopped,
        linger_disabled=True,
        warnings=warnings,
    )


def _uninstall_systemd(
    runner: CommandRunner,
    target: Path,
    linger_argv_builder: Callable[[str], list[str]] | None,
) -> ServiceUninstallResult:
    """Stop, disable + remove the systemd user unit; disable linger (best-effort)."""
    username = resolve_username()
    warnings: list[str] = []
    stopped, disabled = _stop_and_disable(runner, warnings)
    removed = _remove_target(target, warnings)
    # Also retire a pre-rename unit so an uninstall leaves nothing behind.
    _retire_legacy_unit(runner, target, warnings)
    _systemctl(runner, ["daemon-reload"])
    linger_disabled = _disable_linger(runner, username, linger_argv_builder, warnings)
    if not linger_disabled and not warnings:
        warnings.append(f"could not disable linger non-interactively — run `sudo loginctl disable-linger {username}` if wanted")
    return ServiceUninstallResult(
        unit_removed=removed,
        stopped=stopped,
        disabled=disabled,
        linger_disabled=linger_disabled,
        warnings=warnings,
    )


def _stop_and_disable(runner: CommandRunner, warnings: list[str]) -> tuple[bool, bool]:
    """Stop + disable the user unit, warning on either failure."""
    stop_result = _systemctl(runner, ["stop", UNIT_FILENAME])
    disable_result = _systemctl(runner, ["disable", UNIT_FILENAME])
    for name, result in (("stop", stop_result), ("disable", disable_result)):
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            warnings.append(f"`systemctl --user {name}` failed (unit may already be gone): {detail}")
    return stop_result.returncode == 0, disable_result.returncode == 0


def _remove_target(target: Path, warnings: list[str]) -> bool:
    """Remove the unit/plist file; a failure is warned, never raised."""
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        warnings.append(f"could not remove {target}: {exc}")
        return False
    return True


def _disable_linger(
    runner: CommandRunner,
    username: str,
    linger_argv_builder: Callable[[str], list[str]] | None,
    warnings: list[str],
) -> bool:
    """``loginctl disable-linger`` via pkexec; a failure is warned, never raised."""
    linger_argv = (
        linger_argv_builder(username)
        if linger_argv_builder is not None
        else [
            "pkexec",
            "loginctl",
            "disable-linger",
            username,
        ]
    )
    try:
        linger_result = runner(linger_argv)
    except OSError as exc:
        warnings.append(f"linger disable was not attempted ({exc}); run `sudo loginctl disable-linger {username}`")
        return False
    return linger_result.returncode == 0


def status(
    *,
    runner: CommandRunner | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Unit state + linger state + launcher health (read-only)."""
    runner = runner if runner is not None else _default_runner
    assert_linux()
    from farna.launcher.entry import default_data_dir

    target = default_unit_path()
    resolved_data_dir: Path | None
    try:
        resolved_data_dir = data_dir if data_dir is not None else default_data_dir()
    except RuntimeError:
        resolved_data_dir = None

    if sys.platform == "darwin":
        return _launchd_status(runner, target, resolved_data_dir)
    return _systemd_status(runner, target, resolved_data_dir)


def _launcher_status(resolved_data_dir: Path | None) -> dict[str, Any]:
    """The launcher's own health block, or a loud error when there is no data dir."""
    if resolved_data_dir is None:
        return {"error": "no usable default data dir on this platform"}
    from farna.launcher.supervisor import collect_status

    return collect_status(resolved_data_dir)


def _launchd_status(runner: CommandRunner, target: Path, resolved_data_dir: Path | None) -> dict[str, Any]:
    """LaunchAgent state: active when launchctl knows the label, enabled when loaded or installed."""
    list_result = runner(["launchctl", "list", LAUNCHD_LABEL])
    loaded = list_result.returncode == 0
    return {
        "unit": LAUNCHD_PLIST_FILENAME,
        "unit_path": str(target),
        "enabled": "enabled" if loaded or target.is_file() else "disabled",
        "active": "active" if loaded else "inactive",
        "linger": "not_applicable (macOS LaunchAgent starts on login)",
        "launcher": _launcher_status(resolved_data_dir),
    }


def _systemd_status(runner: CommandRunner, target: Path, resolved_data_dir: Path | None) -> dict[str, Any]:
    """Systemd user-unit state + linger state + launcher health."""
    payload: dict[str, Any] = {"unit": UNIT_FILENAME, "unit_path": str(target)}
    legacy = _legacy_unit_path_for(target)
    if legacy.is_file():
        payload["legacy_unit"] = str(legacy)
    enabled_result = _systemctl(runner, ["is-enabled", UNIT_FILENAME])
    payload["enabled"] = (enabled_result.stdout or "").strip() or f"exit {enabled_result.returncode}"
    active_result = _systemctl(runner, ["is-active", UNIT_FILENAME])
    payload["active"] = (active_result.stdout or "").strip() or f"exit {active_result.returncode}"
    username = resolve_username()
    linger_result = runner(["loginctl", "show-user", username, "--property=Linger"])
    linger_output = (linger_result.stdout or "").strip()
    payload["linger"] = "enabled" if "Linger=yes" in linger_output else "disabled/unknown"
    payload["launcher"] = _launcher_status(resolved_data_dir)
    return payload
