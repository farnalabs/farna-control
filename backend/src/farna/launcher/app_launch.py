"""Finder launch path for the macOS app bundle (FAR-3021).

A double-click on "Farna Control.app" starts ``Contents/MacOS/FarnaControl``
with no arguments. Before FAR-3021 that forwarded straight to the CLI, printed
usage and exited: the app was installed by dragging it into ``/Applications``,
which never runs ``install.sh``, so no LaunchAgent existed to start the stack.

This module turns a no-argument launch into the real app launch:

1. resolve the bundle root from the environment the compiled launcher exports;
2. read the data dir and the API port from ``state.json``;
3. if the stack is not healthy, install the per-user launchd LaunchAgent (the
   same seam ``install.sh`` uses) and let it boot;
4. poll ``/healthz/ready`` for up to five minutes, then open the UI.

The process stays in the Dock while it waits, so a slow first boot (initdb plus
migrations) is visible rather than a silent no-op. On failure a native dialog
points at ``<data dir>/launcher.log`` and the process exits non-zero.

Every side-effecting seam is injectable so the unit tests never sleep, spawn a
service or open a window.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error as urlerror
import urllib.request as urlrequest
from collections.abc import Callable
from pathlib import Path
from typing import Any

from farna.launcher.state import STATE_FILENAME

__all__ = ["main"]

#: The readiness path served by the bundled API (never the bare ``/healthz``).
HEALTH_PATH = "/healthz/ready"
#: How long to wait for a first boot before showing the failure dialog.
STARTUP_TIMEOUT_SECONDS = 300.0
#: Poll cadence for the readiness probe.
POLL_INTERVAL_SECONDS = 1.0
#: Per-request timeout for one readiness probe.
PROBE_TIMEOUT_SECONDS = 2.0
#: Operator/test override for the URL opener command.
OPEN_COMMAND_ENV = "FARNA_CONTROL_OPEN_COMMAND"
#: The macOS URL opener.
DEFAULT_OPEN_COMMAND = "/usr/bin/open"
#: The compiled launcher inside the app bundle.
BUNDLE_LAUNCHER_RELATIVE_PATH = Path("Contents") / "MacOS" / "FarnaControl"

HealthProbe = Callable[[int], bool]


class LaunchError(RuntimeError):
    """Raised when the launch cannot proceed (surfaced through the dialog)."""


def bundle_root_from_env() -> Path:
    """Return the app bundle root from the environment the launcher exports.

    The compiled launcher exports ``FARNA_CONTROL_FRONTEND_DIST``
    (``<bundle>/frontend-dist``) and ``FARNA_CONTROL_BUNDLED_BIN_DIR``
    (``<bundle>/bin``); either parent is the bundle root.
    """
    for name in ("FARNA_CONTROL_FRONTEND_DIST", "FARNA_CONTROL_BUNDLED_BIN_DIR"):
        value = os.environ.get(name)
        if value:
            return Path(value).parent
    raise LaunchError(
        "cannot locate the Farna Control app bundle: neither FARNA_CONTROL_FRONTEND_DIST nor FARNA_CONTROL_BUNDLED_BIN_DIR is set; launch the app from Finder or use the farna-control CLI",
    )


def bundle_launcher(bundle_root: Path) -> Path:
    """Return the compiled launcher path inside the bundle."""
    return bundle_root / BUNDLE_LAUNCHER_RELATIVE_PATH


def default_data_dir() -> Path:
    """The platform-native launcher data directory (imported lazily)."""
    from farna.launcher.entry import default_data_dir as resolve

    return resolve()


def default_launchd_plist_path() -> Path:
    """The per-user LaunchAgent location (imported lazily)."""
    from farna.launcher.service import default_launchd_plist_path as resolve

    return resolve()


def install_launch_agent(*, executable: Path, unit_path: Path, data_dir: Path) -> None:
    """Install and load the LaunchAgent through the shared service seam."""
    from farna.launcher.service import install

    install(executable=executable, unit_path=unit_path, data_dir=data_dir)


def read_api_port(state_path: Path) -> int | None:
    """Return ``payload.api_port`` from ``state.json``, or ``None`` if absent.

    A present-but-invalid file is a hard error: the launcher must not guess a
    port. A missing file is not an error - the stack has simply not booted yet.
    """
    if not state_path.exists():
        return None
    try:
        envelope: Any = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LaunchError(f"could not read {state_path}: {exc}") from exc
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    if not isinstance(payload, dict):
        raise LaunchError(f"{state_path} is not a launcher state envelope")
    port = payload.get("api_port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise LaunchError(f"{state_path} payload.api_port is not a valid TCP port: {port!r}")
    return port


def probe_ready(port: int, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """Return whether the loopback API reports ready on *port*."""
    url = f"http://127.0.0.1:{port}{HEALTH_PATH}"
    try:
        with urlrequest.urlopen(url, timeout=timeout) as response:  # nosec B310 - loopback health probe
            status: int = int(response.status)
            return 200 <= status < 300
    except (urlerror.URLError, OSError, ValueError):
        return False


def open_url(port: int) -> None:
    """Open the UI at *port* with the platform opener (override for tests)."""
    url = f"http://127.0.0.1:{port}/"
    command = os.environ.get(OPEN_COMMAND_ENV) or DEFAULT_OPEN_COMMAND
    try:
        argv = [*shlex.split(command), url]
    except ValueError as exc:
        raise LaunchError(f"invalid {OPEN_COMMAND_ENV}: {exc}") from exc
    try:
        subprocess.run(argv, check=False)  # noqa: S603 - operator-controlled opener
    except OSError as exc:
        raise LaunchError(f"could not open {url}: {exc}") from exc


def _applescript_string(value: str) -> str:
    """Quote *value* as an AppleScript string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def show_failure_dialog(message: str) -> None:
    """Show a native failure dialog (best effort; the caller still exits non-zero)."""
    script = f'display dialog {_applescript_string(message)} with title "Farna Control" buttons {{"OK"}} default button "OK"'
    try:
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True, text=True)  # noqa: S603,S607 - fixed system tool
    except OSError as exc:
        sys.stderr.write(f"Farna Control launcher: could not show a dialog ({exc}): {message}\n")


def _wait_until_ready(
    state_path: Path,
    *,
    probe: HealthProbe,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    timeout: float,
    interval: float,
) -> int | None:
    """Poll the state file and readiness endpoint until ready or timed out."""
    deadline = clock() + timeout
    while True:
        try:
            port = read_api_port(state_path)
        except LaunchError:
            port = None
        if port is not None and probe(port):
            return port
        if clock() >= deadline:
            return None
        sleep(interval)


def _abort(message: str, data_dir: Path | None, dialog: Callable[[str], None]) -> int:
    """Surface *message* (naming the launcher log) and return a failure code."""
    if data_dir is not None:
        message = f"{message}. See {data_dir / 'launcher.log'} for details."
    sys.stderr.write(f"Farna Control launcher: {message}\n")
    dialog(message)
    return 1


def main(
    *,
    data_dir: Path | None = None,
    probe: HealthProbe | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    installer: Callable[..., object] | None = None,
    opener: Callable[[int], None] | None = None,
    dialog: Callable[[str], None] | None = None,
    timeout: float = STARTUP_TIMEOUT_SECONDS,
    interval: float = POLL_INTERVAL_SECONDS,
) -> int:
    """Launch the app from a Finder double-click; return the process exit code."""
    probe = probe if probe is not None else probe_ready
    sleep = sleep if sleep is not None else time.sleep
    clock = clock if clock is not None else time.monotonic
    installer = installer if installer is not None else install_launch_agent
    opener = opener if opener is not None else open_url
    dialog = dialog if dialog is not None else show_failure_dialog

    try:
        resolved_data_dir = data_dir if data_dir is not None else default_data_dir()
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
        launcher = bundle_launcher(bundle_root_from_env())
    except (LaunchError, OSError) as exc:
        return _abort(str(exc), data_dir, dialog)

    state_path = resolved_data_dir / STATE_FILENAME
    try:
        initial_port = read_api_port(state_path)
    except LaunchError as exc:
        return _abort(str(exc), resolved_data_dir, dialog)

    if initial_port is None or not probe(initial_port):
        try:
            installer(
                executable=launcher,
                unit_path=default_launchd_plist_path(),
                data_dir=resolved_data_dir,
            )
        except (LaunchError, OSError, RuntimeError) as exc:
            return _abort(f"could not start the Farna Control service: {exc}", resolved_data_dir, dialog)

    port = _wait_until_ready(
        state_path,
        probe=probe,
        clock=clock,
        sleep=sleep,
        timeout=timeout,
        interval=interval,
    )
    if port is None:
        return _abort("Farna Control did not become ready", resolved_data_dir, dialog)

    try:
        opener(port)
    except (LaunchError, OSError) as exc:
        return _abort(str(exc), resolved_data_dir, dialog)
    return 0
