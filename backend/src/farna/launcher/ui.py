"""Launcher UI helpers shared by the Finder launch path and ``farna-control open``.

This module owns the small, side-effecting pieces that were previously inside
:mod:`farna.launcher.app_launch`: reading the HMAC-verified API port from
``state.json``, probing ``/healthz/ready``, and opening the UI in a browser.
``app_launch`` and the CLI both import these so the macOS Finder launch and the
Linux ``farna-control open`` command cannot drift apart (FAR-3029).

Every side-effecting seam (the HTTP connection and the subprocess) is a plain
module-level call so the unit tests can patch it without opening a window or
touching the network.
"""

from __future__ import annotations

import http.client
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from farna.launcher.state import STATE_FILENAME

#: The readiness path served by the bundled API (never the bare ``/healthz``).
HEALTH_PATH = "/healthz/ready"
#: Per-request timeout for one readiness probe.
PROBE_TIMEOUT_SECONDS = 2.0
#: Bound for the URL opener (and the other launcher UI system commands).
COMMAND_TIMEOUT_SECONDS = 30.0
#: Operator/test override for the URL opener command.
OPEN_COMMAND_ENV = "FARNA_CONTROL_OPEN_COMMAND"
#: The macOS URL opener.
DARWIN_OPEN_COMMAND = "/usr/bin/open"
#: Linux URL openers, tried in order when no override is set.
LINUX_OPEN_COMMANDS: tuple[str, ...] = ("xdg-open", "sensible-browser")

__all__ = [
    "COMMAND_TIMEOUT_SECONDS",
    "DARWIN_OPEN_COMMAND",
    "HEALTH_PATH",
    "LINUX_OPEN_COMMANDS",
    "OPEN_COMMAND_ENV",
    "PROBE_TIMEOUT_SECONDS",
    "LaunchError",
    "default_open_command",
    "open_url",
    "probe_ready",
    "read_api_port",
    "url_for_port",
]


class LaunchError(RuntimeError):
    """Raised when a launcher UI step cannot proceed (surfaced to the caller)."""


def read_api_port(data_dir: Path) -> int | None:
    """Return the HMAC-verified API port from ``state.json``, or ``None`` if absent."""
    state_path = data_dir / STATE_FILENAME
    if not state_path.exists():
        return None
    from farna.launcher import secrets_file, state

    try:
        secrets = secrets_file._load_existing(data_dir / secrets_file.SECRETS_FILENAME)
        owned_state = state.load_state(state_path, secrets.state_hmac_key)
    except (OSError, RuntimeError) as exc:
        raise LaunchError(f"could not read {state_path}: {exc}") from exc
    return int(owned_state.api_port)


def probe_ready(port: int, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """Return whether the loopback API reports ready on *port*.

    Uses ``http.client`` deliberately: ``urllib`` honours system/environment
    proxy settings, which can route a loopback request through a proxy and never
    reach the local service.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", HEALTH_PATH)
        response = connection.getresponse()
        return 200 <= response.status < 300
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def url_for_port(port: int) -> str:
    """The loopback UI URL for *port*."""
    return f"http://127.0.0.1:{port}/"


def default_open_command() -> str | None:
    """The platform's URL opener, or ``None`` when none is known/available.

    macOS uses ``open``; Linux prefers ``xdg-open`` then ``sensible-browser``.
    Other platforms have no native opener here and return ``None`` (the caller
    prints the URL and warns).
    """
    if sys.platform == "darwin":
        return DARWIN_OPEN_COMMAND
    if sys.platform.startswith("linux"):
        for name in LINUX_OPEN_COMMANDS:
            if shutil.which(name) is not None:
                return name
    return None


def open_url(port: int) -> None:
    """Open the UI at *port* with the platform opener (override for tests)."""
    url = url_for_port(port)
    override = os.environ.get(OPEN_COMMAND_ENV)
    command = override or default_open_command()
    if not command:
        raise LaunchError(f"no URL opener found; open {url} manually or set {OPEN_COMMAND_ENV}")
    try:
        argv = [*shlex.split(command), url]
    except ValueError as exc:
        raise LaunchError(f"invalid {OPEN_COMMAND_ENV}: {exc}") from exc
    try:
        result = subprocess.run(argv, check=False, timeout=COMMAND_TIMEOUT_SECONDS)  # noqa: S603 - operator-controlled opener
    except subprocess.TimeoutExpired as exc:
        raise LaunchError(f"the opener did not finish within {int(COMMAND_TIMEOUT_SECONDS)}s: {exc}") from exc
    except OSError as exc:
        raise LaunchError(f"could not open {url}: {exc}") from exc
    if result.returncode != 0:
        raise LaunchError(f"the opener exited {result.returncode} for {url}")
