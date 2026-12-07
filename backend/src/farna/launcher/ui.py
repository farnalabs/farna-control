"""Launcher UI helpers shared by the Finder launch path and ``farna-control open``.

This module owns the small, side-effecting pieces that were previously inside
:mod:`farna.launcher.app_launch`: reading the HMAC-verified API port from
``state.json``, probing ``/healthz/ready``, polling the UI root while the app
boots, and opening the UI in a browser. ``app_launch`` and the CLI both import
these so the macOS Finder launch and the Linux ``farna-control open`` command
cannot drift apart (FAR-3029).

Every side-effecting seam (the HTTP connection, the polled opener and the
subprocess) is a plain module-level call so the unit tests can patch it without
opening a window or touching the network.
"""

from __future__ import annotations

import http.client
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from farna.launcher.state import STATE_FILENAME

#: The readiness path served by the bundled API (never the bare ``/healthz``).
HEALTH_PATH = "/healthz/ready"
#: Per-request timeout for one readiness probe.
PROBE_TIMEOUT_SECONDS = 2.0
#: How long ``farna-control open`` waits for the UI root to answer (FAR-3042).
PROBE_UI_TIMEOUT_SECONDS = 15.0
#: Poll interval while waiting for the UI root.
PROBE_UI_INTERVAL_SECONDS = 0.5
#: Per-request timeout for one UI-root probe attempt.
PROBE_UI_REQUEST_TIMEOUT_SECONDS = 2.0
#: Short TCP-connect liveness check before the long UI-root poll (FAR-3042).
PORT_OPEN_TIMEOUT_SECONDS = 0.3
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
    "PORT_OPEN_TIMEOUT_SECONDS",
    "PROBE_TIMEOUT_SECONDS",
    "PROBE_UI_INTERVAL_SECONDS",
    "PROBE_UI_REQUEST_TIMEOUT_SECONDS",
    "PROBE_UI_TIMEOUT_SECONDS",
    "LaunchError",
    "OpenCommandNotFoundError",
    "default_open_command",
    "launcher_running",
    "open_url",
    "port_open",
    "probe_ready",
    "probe_ui",
    "read_api_port",
    "url_for_port",
]


class LaunchError(RuntimeError):
    """Raised when a launcher UI step cannot proceed (surfaced to the caller)."""


class OpenCommandNotFoundError(LaunchError):
    """No desktop URL opener is available (the only "no browser" case).

    ``farna-control open`` prints "no desktop browser was found" for this case
    alone; every other opener failure (a non-zero exit, a timeout, a malformed
    override) is reported with its own specific cause (FAR-3042).
    """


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


def port_open(port: int, *, timeout: float = PORT_OPEN_TIMEOUT_SECONDS) -> bool:
    """Return whether something is accepting TCP connections on loopback *port*.

    A short connect before the long UI-root poll distinguishes a STOPPED app (a
    port left in ``state.json`` after ``stop``) from a BOOTING one: the former is
    reported "not running" immediately, the latter keeps polling for the SPA
    (FAR-3042). Uses a raw TCP connect, so it never sends an HTTP request.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def launcher_running(data_dir: Path) -> bool:
    """Return whether a live launcher currently holds *data_dir*'s lock.

    ``port_open`` answers only "is something listening yet". The launcher writes
    ``api_port`` to ``state.json`` and takes the data-dir lock long before
    uvicorn binds the socket (lifespan startup runs before ``create_server``), so
    a booting stack has no listening port but a LIVE lock holder. A port absent
    *now* is therefore only "not running" when no live launcher holds the lock
    (FAR-3046). Mirrors ``doctor._probe_launcher_running``: the lock sibling of
    the data dir names the holder.
    """
    from farna.launcher.supervisor import LOCK_SUFFIX, _pid_alive, _read_lock_holder

    lock_path = data_dir.parent / (data_dir.name + LOCK_SUFFIX)
    holder = _read_lock_holder(lock_path)
    return holder is not None and _pid_alive(holder.pid)


def _open_loopback(url: str, *, timeout: float) -> Any:
    """GET *url* with proxies disabled (one bounded attempt).

    ``urllib`` honours system/environment proxy settings, which must never route
    a loopback readiness check off the machine, so the opener is built with an
    empty proxy map.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=timeout)


def probe_ui(port: int, *, timeout: float = PROBE_UI_TIMEOUT_SECONDS, interval: float = PROBE_UI_INTERVAL_SECONDS) -> bool:
    """Return whether the UI at *port* is serving, polling until *timeout* expires.

    ``/healthz/ready`` answers 503 for several seconds after boot while the API
    is already serving the SPA, so ``farna-control open`` asks the UI root
    instead (FAR-3042). A port that is not listening YET is not evidence the app
    is absent: every connection error is swallowed and the probe retries every
    *interval* until *timeout*.
    """
    url = url_for_port(port)
    deadline = time.monotonic() + timeout
    while True:
        try:
            with _open_loopback(url, timeout=PROBE_UI_REQUEST_TIMEOUT_SECONDS) as response:
                if 200 <= response.status < 300:
                    return True
        except (OSError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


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
        raise OpenCommandNotFoundError(f"no URL opener found; open {url} manually or set {OPEN_COMMAND_ENV}")
    try:
        argv = [*shlex.split(command), url]
    except ValueError as exc:
        raise LaunchError(f"invalid {OPEN_COMMAND_ENV}: {exc}") from exc
    try:
        result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)  # noqa: S603 - operator-controlled opener
    except subprocess.TimeoutExpired as exc:
        raise LaunchError(f"the opener did not finish within {int(COMMAND_TIMEOUT_SECONDS)}s: {exc}") from exc
    except OSError as exc:
        raise LaunchError(f"could not open {url}: {exc}") from exc
    if result.returncode != 0:
        raise LaunchError(f"the opener exited {result.returncode} for {url}")
