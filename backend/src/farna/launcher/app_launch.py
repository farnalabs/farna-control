"""Finder launch path for the macOS app bundle (FAR-3021).

A double-click on "Farna Control.app" starts ``Contents/MacOS/FarnaControl``
with no arguments. Before FAR-3021 that forwarded straight to the CLI, printed
usage and exited: the app was installed by dragging it into ``/Applications``,
which never runs ``install.sh``, so no LaunchAgent existed to start the stack.

This module turns a no-argument launch into the real app launch:

1. resolve the data dir (``FARNA_CONTROL_DATA_DIR`` first, else the platform
   default) and run the one-time pre-rebrand migration for the default;
2. resolve the app bundle root from the environment the compiled launcher
   exports and prove the launcher is a real executable;
3. read the API port from the HMAC-verified ``state.json``;
4. if the stack is not healthy, OR the running LaunchAgent serves a different
   app version than this bundle, install the per-user launchd LaunchAgent (the
   same seam ``install.sh`` uses) and let it boot the current bundle;
5. if the UI is wanted and the service is not ready, open a local boot splash
   immediately (:mod:`farna.launcher.splash`), poll ``/healthz/ready`` for up to
   five minutes, then redirect the browser (or open the UI directly when the
   service was already healthy).

The process stays in the Dock while it waits, so a slow first boot (initdb plus
migrations) is visible, and the splash gives the wait a face. ``--no-open`` /
``FARNA_CONTROL_NO_OPEN=1`` starts the service without any browser UI. On
failure a native dialog points at ``<data dir>/launcher.log`` and the process
exits non-zero.

Every side-effecting seam is injectable so the unit tests never sleep, spawn a
service or open a window.
"""

from __future__ import annotations

import http.client
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from farna.launcher.env_contract import DATA_DIR_ENV, read_env
from farna.launcher.splash import BootSplash
from farna.launcher.ui import (
    COMMAND_TIMEOUT_SECONDS,
    PROBE_TIMEOUT_SECONDS,
    LaunchError,
    open_url,
    probe_ready,
    read_api_port,
    url_for_port,
)

__all__ = ["main"]

#: How long to wait for a first boot before showing the failure dialog.
STARTUP_TIMEOUT_SECONDS = 300.0
#: Poll cadence for the readiness probe.
POLL_INTERVAL_SECONDS = 1.0
#: How long to wait for the browser to poll the ready splash before opening the UI.
SPLASH_REDIRECT_TIMEOUT_SECONDS = 10.0
#: Opt-out env var for the browser launch (matches ``scripts/macos/install.sh``).
NO_OPEN_ENV = "FARNA_CONTROL_NO_OPEN"
#: The macOS system launchctl.
LAUNCHCTL = "/bin/launchctl"
#: The compiled launcher inside the app bundle.
BUNDLE_LAUNCHER_RELATIVE_PATH = Path("Contents") / "MacOS" / "FarnaControl"
#: Body of the macOS notification shown while the service starts.
STARTING_NOTIFICATION_MESSAGE = "Starting Farna Control. The first run can take a minute."
#: Unauthenticated deployment endpoint that reports the RUNNING build version.
DEPLOYMENT_PATH = "/api/v1/deployment"

HealthProbe = Callable[[int], bool]
UnloadAgent = Callable[[Path], None]
IsLoaded = Callable[[], bool]
MovePath = Callable[[Path, Path], None]
Notify = Callable[[], None]
#: Reads an app version from an app root; returns ``None`` when it cannot be read.
VersionReader = Callable[[Path], str | None]
#: Reads the version the LIVE service reports on *port*; ``None`` when unreadable.
RunningVersionReader = Callable[[int], str | None]
#: Builds the boot splash server (tests monkeypatch this module global).
SplashFactory = Callable[[], BootSplash]
#: The boot splash server factory used by a Finder launch.
SPLASH_FACTORY: SplashFactory = BootSplash


def bundle_root_from_env() -> Path:
    """Return the app root from the environment the compiled launcher exports.

    The launcher exports ``FARNA_CONTROL_FRONTEND_DIST``
    (``<app>/Contents/Resources/bundle/frontend-dist``) and
    ``FARNA_CONTROL_BUNDLED_BIN_DIR`` (``<app>/Contents/Resources/bundle/bin``).
    Both are three levels below the app root, so ``parents[3]`` is the app.
    """
    for name in ("FARNA_CONTROL_FRONTEND_DIST", "FARNA_CONTROL_BUNDLED_BIN_DIR"):
        value = os.environ.get(name)
        if not value:
            continue
        try:
            return Path(value).parents[3]
        except IndexError as exc:
            raise LaunchError(f"{name}={value} is not inside <app>/Contents/Resources/bundle/...") from exc
    raise LaunchError(
        "cannot locate the Farna Control app bundle: neither FARNA_CONTROL_FRONTEND_DIST nor FARNA_CONTROL_BUNDLED_BIN_DIR is set; launch the app from Finder or use the farna-control CLI",
    )


def bundle_launcher(bundle_root: Path) -> Path:
    """Return the compiled launcher path inside the bundle."""
    return bundle_root / BUNDLE_LAUNCHER_RELATIVE_PATH


def validate_bundle_launcher(bundle_root: Path) -> Path:
    """Return the bundle launcher, refusing a missing or non-executable one."""
    launcher = bundle_launcher(bundle_root)
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise LaunchError(f"Farna Control bundle is missing its executable launcher: {launcher}")
    return launcher


def app_root_for_launcher(launcher: Path) -> Path:
    """Return the .app root for ``<app>/Contents/MacOS/FarnaControl``."""
    return launcher.parents[2]


def app_bundle_version(app_root: Path) -> str | None:
    """Return ``CFBundleShortVersionString`` from an app bundle, or ``None``.

    FAR-3037: used to tell a stale running service from the bundle just opened.
    An unreadable or malformed ``Info.plist`` returns ``None`` so the caller
    fails closed (reinstalls) instead of trusting an unknown version.
    """
    info_plist = app_root / "Contents" / "Info.plist"
    try:
        with info_plist.open("rb") as handle:
            payload = plistlib.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("CFBundleShortVersionString")
    if isinstance(version, str) and version:
        return version
    return None


def running_service_version(port: int, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> str | None:
    """Return the version the LIVE service reports on *port*, or ``None``.

    FAR-3037: the LaunchAgent plist alone cannot prove which build is running.
    An in-place same-path replacement rewrites the on-disk ``Info.plist`` while
    the old supervisor keeps serving, so the only trustworthy answer comes from
    the running process. Uses ``http.client`` for the same reason as
    :func:`probe_ready`: ``urllib`` honours proxy settings that can divert a
    loopback request. Any transport, status, JSON or shape failure returns
    ``None`` so the caller fails closed and reinstalls.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", DEPLOYMENT_PATH)
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            return None
        payload = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        connection.close()
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if isinstance(version, str) and version:
        return version
    return None


def ensure_application_location(bundle_root: Path) -> None:
    """Refuse to install the service from the DMG or an App Translocation path."""
    text = str(bundle_root)
    if text.startswith("/Volumes/") or "AppTranslocation" in text:
        raise LaunchError("Drag Farna Control to Applications before opening it")


def default_data_dir() -> Path:
    """The platform-native launcher data directory (imported lazily)."""
    from farna.launcher.entry import default_data_dir as resolve

    return resolve()


def default_launchd_plist_path() -> Path:
    """The per-user LaunchAgent location (imported lazily)."""
    from farna.launcher.service import default_launchd_plist_path as resolve

    return resolve()


def resolve_data_dir(data_dir: Path | None) -> tuple[Path, bool]:
    """Return ``(data_dir, explicit)``.

    An explicit value (the argument seam or ``FARNA_CONTROL_DATA_DIR``) means the
    pre-rebrand migration must not run: the operator named the location.
    """
    if data_dir is not None:
        return data_dir, True
    override = read_env(os.environ, DATA_DIR_ENV)
    if override:
        return Path(override).expanduser(), True
    return default_data_dir(), False


def legacy_plist_path() -> Path:
    """The pre-rebrand LaunchAgent plist path (imported lazily)."""
    from farna.launcher.service import LEGACY_LAUNCHD_PLIST_FILENAME

    return Path.home() / "Library" / "LaunchAgents" / LEGACY_LAUNCHD_PLIST_FILENAME


def legacy_data_root() -> Path:
    """The pre-rebrand macOS data root (the legacy data dir's parent)."""
    from farna.launcher.platform import legacy_data_dir

    return legacy_data_dir().parent


def _run_bounded(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a bounded system command, or return ``None`` when it cannot run."""
    try:
        return subprocess.run(argv, check=False, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)  # noqa: S603 - fixed argv, no shell
    except (OSError, subprocess.TimeoutExpired):
        return None


def _unload_legacy_agent(plist: Path) -> None:
    """Best-effort ``launchctl unload -w`` for the pre-rebrand agent."""
    _run_bounded([LAUNCHCTL, "unload", "-w", str(plist)])


def _default_move(src: Path, dst: Path) -> None:
    """Move a directory tree (``shutil.move`` with a narrow Path signature)."""
    shutil.move(str(src), str(dst))


def _legacy_agent_loaded() -> bool:
    """Return whether the pre-rebrand LaunchAgent still answers ``launchctl print``.

    A failed or timed-out probe is treated as loaded (fail closed): the launcher
    must not move a data dir underneath a service it cannot prove is stopped.
    """
    from farna.launcher.service import LEGACY_LAUNCHD_LABEL

    result = _run_bounded([LAUNCHCTL, "print", f"gui/{os.getuid()}/{LEGACY_LAUNCHD_LABEL}"])
    if result is None:
        return True
    return result.returncode == 0


def migrate_legacy_data_dir(
    default_dir: Path,
    *,
    legacy_root: Path | None = None,
    plist_path: Path | None = None,
    unload: UnloadAgent | None = None,
    is_loaded: IsLoaded | None = None,
    move: MovePath | None = None,
) -> None:
    """One-time migration from the pre-rebrand macOS install/data root.

    * Always unload and remove the legacy LaunchAgent if its plist exists.
    * Refuse (and move nothing) when the legacy label is still loaded.
    * Move the legacy root only when the new default root does not exist, so an
      existing new install is never overwritten.
    """
    plist = plist_path if plist_path is not None else legacy_plist_path()
    legacy = legacy_root if legacy_root is not None else legacy_data_root()
    unload = unload if unload is not None else _unload_legacy_agent
    is_loaded = is_loaded if is_loaded is not None else _legacy_agent_loaded
    move = move if move is not None else _default_move

    if plist.exists():
        unload(plist)
        if is_loaded():
            from farna.launcher.service import LEGACY_LAUNCHD_LABEL

            raise LaunchError(
                f"the pre-rebrand Farna Control service ({LEGACY_LAUNCHD_LABEL}) is still loaded; stop it before upgrading, then double-click the app again",
            )
        plist.unlink(missing_ok=True)

    new_root = default_dir.parent
    if legacy.exists() and not new_root.exists():
        move(legacy, new_root)


def install_launch_agent(*, executable: Path, unit_path: Path, data_dir: Path) -> None:
    """Install and load the LaunchAgent, surfacing a failed load as LaunchError."""
    from farna.launcher.service import install

    result = install(executable=executable, unit_path=unit_path, data_dir=data_dir)
    if not result.enabled or not result.started:
        detail = "; ".join(result.warnings) or "launchctl did not load the LaunchAgent"
        raise LaunchError(f"could not start the Farna Control service: {detail}")


def _applescript_string(value: str) -> str:
    """Quote *value* as an AppleScript string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def show_failure_dialog(message: str) -> None:
    """Show a native failure dialog (best effort; the caller still exits non-zero)."""
    script = f'display dialog {_applescript_string(message)} with title "Farna Control" buttons {{"OK"}} default button "OK"'
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script], check=False, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)  # noqa: S603 - fixed system tool
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"Farna Control launcher: could not show a dialog ({exc}): {message}\n")


def show_starting_notification() -> None:
    """Post a best-effort macOS notification while the service starts (FAR-3027).

    A first boot (initdb plus migrations) can take a while and the Dock icon is
    the only other progress signal, so tell the operator the wait is expected.
    The launch must never fail because the notification could not be shown: a
    missing ``osascript``, a refused automation permission or a timeout is
    swallowed silently.
    """
    script = f'display notification "{STARTING_NOTIFICATION_MESSAGE}" with title "Farna Control"'
    try:
        subprocess.run(  # noqa: S603 - fixed system tool
            ["/usr/bin/osascript", "-e", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        # subprocess.SubprocessError covers TimeoutExpired; the notification is
        # advisory, so a failure here must not abort the launch.
        return


def _wait_until_ready(
    data_dir: Path,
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
            port = read_api_port(data_dir)
        except LaunchError:
            port = None
        if port is not None and probe(port):
            return port
        if clock() >= deadline:
            return None
        sleep(interval)


def _abort(message: str, data_dir: Path | None, dialog: Callable[[str], None]) -> int:
    """Surface *message* (naming the launcher log when there is a data dir)."""
    if data_dir is not None:
        message = f"{message}. See {data_dir / 'launcher.log'} for details."
    sys.stderr.write(f"Farna Control launcher: {message}\n")
    dialog(message)
    return 1


def _resolve_data_dir(data_dir: Path | None) -> tuple[Path, bool]:
    """Resolve the data dir, mapping resolution failures to LaunchError."""
    try:
        return resolve_data_dir(data_dir)
    except (OSError, RuntimeError) as exc:
        raise LaunchError(str(exc)) from exc


def _prepare_data_dir(
    resolved_data_dir: Path,
    explicit_data_dir: bool,
    migrate: Callable[[Path], None] | None,
) -> Path:
    """Migrate the default root (never an explicit one) and create the data dir."""
    migrate = migrate if migrate is not None else migrate_legacy_data_dir
    if not explicit_data_dir:
        try:
            migrate(resolved_data_dir)
        except (LaunchError, OSError) as exc:
            raise LaunchError(str(exc)) from exc
    try:
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LaunchError(f"could not create {resolved_data_dir}: {exc}") from exc
    return resolved_data_dir


def _resolve_launcher() -> Path:
    """Resolve and validate the bundle launcher (never from a mounted DMG)."""
    bundle_root = bundle_root_from_env()
    ensure_application_location(bundle_root)
    return validate_bundle_launcher(bundle_root)


def _ensure_service(
    launcher: Path,
    data_dir: Path,
    probe: HealthProbe | None,
    installer: Callable[..., object] | None,
    notify: Notify | None,
    running_version: RunningVersionReader | None = None,
    current_version: VersionReader | None = None,
    *,
    initial_port: int | None = None,
    port_checked: bool = False,
) -> bool:
    """Start the LaunchAgent unless the CURRENT app version is already healthy.

    FAR-3037: a healthy service is not proof the app was upgraded. Dragging a
    newer bundle into place and opening it used to keep the OLD service, and an
    in-place same-path replacement rewrites the on-disk ``Info.plist`` so only
    the RUNNING process can report which build it serves. When the live version
    differs from this bundle's version — or either side cannot be read — post
    the starting notification and reinstall the LaunchAgent against the current
    launcher so the caller waits for the new service.

    Returns ``True`` when the service was (re)started and ``False`` when the
    running service was kept. ``port_checked`` tells the function that the
    caller already read ``state.json`` and probed readiness; in that case
    ``initial_port`` is the ready port (or ``None`` when it is not ready) and
    no second ``read_api_port``/probe pass is made.
    """
    probe = probe if probe is not None else probe_ready
    installer = installer if installer is not None else install_launch_agent
    notify = notify if notify is not None else show_starting_notification
    running_version = running_version if running_version is not None else running_service_version
    current_version = current_version if current_version is not None else app_bundle_version
    if port_checked:
        ready_port = initial_port
    else:
        candidate = read_api_port(data_dir)
        ready_port = candidate if candidate is not None and probe(candidate) else None
    if ready_port is not None:
        live_version = running_version(ready_port)
        on_disk_version = current_version(app_root_for_launcher(launcher))
        if live_version is not None and on_disk_version is not None and live_version == on_disk_version:
            return False
    notify()
    try:
        installer(
            executable=launcher,
            unit_path=default_launchd_plist_path(),
            data_dir=data_dir,
        )
    except (LaunchError, OSError, RuntimeError) as exc:
        raise LaunchError(f"could not start the Farna Control service: {exc}") from exc
    return True


def _no_open_requested() -> bool:
    """Return whether the browser launch is disabled by argument or environment."""
    if os.environ.get(NO_OPEN_ENV) == "1":
        return True
    return "--no-open" in sys.argv[1:]


def _ready_port(data_dir: Path, *, probe: HealthProbe) -> int | None:
    """Return the API port when the running service answers ready, else ``None``."""
    port = read_api_port(data_dir)
    if port is not None and probe(port):
        return port
    return None


def _open_port(port: int, opener: Callable[[int], None]) -> None:
    """Open the UI on *port*, surfacing an opener failure as LaunchError."""
    try:
        opener(port)
    except (LaunchError, OSError) as exc:
        raise LaunchError(str(exc)) from exc


def _start_splash(factory: SplashFactory) -> BootSplash | None:
    """Start the splash; a bind failure must not block starting the service."""
    try:
        splash = factory()
        splash.start()
    except OSError as exc:
        sys.stderr.write(f"Farna Control launcher: could not start the boot splash ({exc}); continuing without it\n")
        return None
    return splash


def _open_splash(splash: BootSplash, opener: Callable[[int], None]) -> None:
    """Best-effort: show the splash page in the browser before the long wait."""
    try:
        opener(splash.port)
    except (LaunchError, OSError) as exc:
        sys.stderr.write(f"Farna Control launcher: could not open the boot splash ({exc}); waiting anyway\n")


def _wait_and_open(
    data_dir: Path,
    *,
    probe: HealthProbe,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    timeout: float,
    interval: float,
    opener: Callable[[int], None],
    splash: BootSplash | None = None,
) -> None:
    """Wait for readiness, then redirect the splash or open the UI directly."""
    port = _wait_until_ready(
        data_dir,
        probe=probe,
        clock=clock,
        sleep=sleep,
        timeout=timeout,
        interval=interval,
    )
    if port is None:
        raise LaunchError("Farna Control did not become ready")
    if splash is None:
        _open_port(port, opener)
        return
    splash.set_ready(url_for_port(port))
    if not splash.wait_for_redirect(SPLASH_REDIRECT_TIMEOUT_SECONDS):
        # The browser did not poll the splash in time; open the UI ourselves.
        _open_port(port, opener)


@dataclass
class _InteractiveLaunch:
    """The interactive UI-launch branch: splash, install/restart, wait, open."""

    data_dir: Path
    launcher: Path
    probe: HealthProbe | None = None
    sleep: Callable[[float], None] | None = None
    clock: Callable[[], float] | None = None
    installer: Callable[..., object] | None = None
    notify: Notify | None = None
    opener: Callable[[int], None] | None = None
    running_version: RunningVersionReader | None = None
    current_version: VersionReader | None = None
    timeout: float = STARTUP_TIMEOUT_SECONDS
    interval: float = POLL_INTERVAL_SECONDS
    splash: BootSplash | None = field(default=None, init=False)

    def run(self) -> None:
        """Show the splash when needed, then open the UI once it is ready."""
        probe = self.probe if self.probe is not None else probe_ready
        sleep = self.sleep if self.sleep is not None else time.sleep
        clock = self.clock if self.clock is not None else time.monotonic
        opener = self.opener if self.opener is not None else open_url
        ready_port = _ready_port(self.data_dir, probe=probe)
        if ready_port is None:
            # Show the splash before the (possibly slow) install and readiness wait.
            self._start_splash_and_open(opener)
            self._ensure(probe, None)
        elif self._ensure(probe, ready_port):
            # The service was restarted for a version upgrade; give the wait a face.
            self._start_splash_and_open(opener)
        else:
            _open_port(ready_port, opener)
            return
        _wait_and_open(
            self.data_dir,
            probe=probe,
            sleep=sleep,
            clock=clock,
            timeout=self.timeout,
            interval=self.interval,
            opener=opener,
            splash=self.splash,
        )

    def set_error(self, message: str) -> None:
        """Show *message* on the splash error page while the dialog is visible."""
        if self.splash is not None:
            self.splash.set_error(message)

    def close(self) -> None:
        """Stop the splash server (idempotent)."""
        if self.splash is not None:
            self.splash.stop()

    def _start_splash_and_open(self, opener: Callable[[int], None]) -> None:
        """Start the splash and open it in the browser before the long wait."""
        self.splash = _start_splash(SPLASH_FACTORY)
        if self.splash is not None:
            _open_splash(self.splash, opener)

    def _ensure(self, probe: HealthProbe, initial_port: int | None) -> bool:
        """Install/restart the service, using the already-probed readiness state."""
        return _ensure_service(
            self.launcher,
            self.data_dir,
            probe,
            self.installer,
            self.notify,
            self.running_version,
            self.current_version,
            initial_port=initial_port,
            port_checked=True,
        )


def _run_interactive(
    launch: _InteractiveLaunch,
    *,
    dialog: Callable[[str], None] | None,
    abort_data_dir: Path | None,
) -> int:
    """Run an interactive launch, keeping the splash alive through a failure dialog."""
    try:
        launch.run()
    except LaunchError as exc:
        launch.set_error(str(exc))
        active_dialog = dialog if dialog is not None else show_failure_dialog
        return _abort(str(exc), abort_data_dir, active_dialog)
    finally:
        launch.close()
    return 0


def main(
    *,
    data_dir: Path | None = None,
    probe: HealthProbe | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    installer: Callable[..., object] | None = None,
    notify: Notify | None = None,
    opener: Callable[[int], None] | None = None,
    dialog: Callable[[str], None] | None = None,
    migrate: Callable[[Path], None] | None = None,
    running_version: RunningVersionReader | None = None,
    current_version: VersionReader | None = None,
    timeout: float = STARTUP_TIMEOUT_SECONDS,
    interval: float = POLL_INTERVAL_SECONDS,
) -> int:
    """Launch the app from a Finder double-click; return the process exit code."""
    resolved_data_dir: Path | None = None
    try:
        # Resolve the data dir first (read-only) so a failure there is reported
        # with the caller's path, then validate the bundle BEFORE the migration:
        # a double-click from the mounted DMG or a translocated copy must be
        # refused without touching the user's legacy data root or LaunchAgent.
        resolved_data_dir, explicit_data_dir = _resolve_data_dir(data_dir)
        launcher = _resolve_launcher()
        _prepare_data_dir(resolved_data_dir, explicit_data_dir, migrate)
        if _no_open_requested():
            # The service still starts, but a headless launch shows no browser UI.
            _ensure_service(launcher, resolved_data_dir, probe, installer, notify, running_version, current_version)
            return 0
        launch = _InteractiveLaunch(
            data_dir=resolved_data_dir,
            launcher=launcher,
            probe=probe,
            sleep=sleep,
            clock=clock,
            installer=installer,
            notify=notify,
            opener=opener,
            running_version=running_version,
            current_version=current_version,
            timeout=timeout,
            interval=interval,
        )
        return _run_interactive(launch, dialog=dialog, abort_data_dir=resolved_data_dir)
    except LaunchError as exc:
        active_dialog = dialog if dialog is not None else show_failure_dialog
        return _abort(str(exc), resolved_data_dir if resolved_data_dir is not None else data_dir, active_dialog)
