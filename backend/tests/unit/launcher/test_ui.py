"""Unit tests for the launcher UI helpers (FAR-3029, FAR-3042).

Locks the pieces extracted from ``app_launch`` so the macOS Finder launch and
``farna-control open`` share one implementation: the HMAC-verified API-port read,
the readiness probe, the polled UI-root probe, the URL shape, the platform opener
selection and the override-aware ``open_url``. No test opens a window or touches
the network for real (the probe tests use a loopback server bound to an ephemeral
port).
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Self

import pytest

import farna.launcher.ui as ui
from farna.launcher import secrets_file
from farna.launcher import state as state_module
from farna.launcher.ui import (
    DARWIN_OPEN_COMMAND,
    LaunchError,
    OpenCommandNotFoundError,
    default_open_command,
    open_url,
    port_open,
    probe_ready,
    probe_ui,
    read_api_port,
    url_for_port,
)

_LEGACY_KEYS = {"postgres_port": 15432, "redis_port": 16379}

# The real HMAC state.json needs the launcher secrets file, which refuses Windows
# (TODO(P3) ACL seam). These read tests therefore run on Linux CI, not Windows.
_requires_posix_secrets = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the launcher secrets file refuses Windows (TODO(P3) ACL seam)",
)


def _seed_launcher_state(data_dir: Path, port: object) -> Path:
    """Create the real secrets file and an HMAC-signed state.json."""
    data_dir.mkdir(parents=True, exist_ok=True)
    secrets = secrets_file.load_or_create(data_dir / secrets_file.SECRETS_FILENAME)
    state_path = data_dir / state_module.STATE_FILENAME
    state_module.save_state(
        state_module.LauncherState(postgres_port=_LEGACY_KEYS["postgres_port"], redis_port=_LEGACY_KEYS["redis_port"], api_port=port),  # type: ignore[arg-type]
        state_path,
        secrets.state_hmac_key,
    )
    return state_path


class _Server:
    """A real loopback HTTP server for the readiness probe tests."""

    def __init__(self, status: int) -> None:
        handler_status = status

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(handler_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        self.server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=10)
        self.server.server_close()


# ---------------------------------------------------------------------------
# Constants + URL shape
# ---------------------------------------------------------------------------


def test_health_path_is_the_readiness_endpoint() -> None:
    assert ui.HEALTH_PATH == "/healthz/ready"


def test_url_for_port_is_loopback_with_a_trailing_slash() -> None:
    assert url_for_port(18000) == "http://127.0.0.1:18000/"


# ---------------------------------------------------------------------------
# state.json read
# ---------------------------------------------------------------------------


@_requires_posix_secrets
def test_read_api_port_returns_the_payload_port(tmp_path: Path) -> None:
    _seed_launcher_state(tmp_path, 18000)
    assert read_api_port(tmp_path) == 18000


def test_read_api_port_missing_state_is_not_an_error(tmp_path: Path) -> None:
    assert read_api_port(tmp_path) is None


@_requires_posix_secrets
@pytest.mark.parametrize("port", ["not-a-port", True, 0, 70000, None])
def test_read_api_port_rejects_an_invalid_port(tmp_path: Path, port: object) -> None:
    _seed_launcher_state(tmp_path, port)
    with pytest.raises(LaunchError, match="could not read"):
        read_api_port(tmp_path)


@_requires_posix_secrets
def test_read_api_port_rejects_a_tampered_mac(tmp_path: Path) -> None:
    state_path = _seed_launcher_state(tmp_path, 18000)
    envelope = json.loads(state_path.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    state_path.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(LaunchError, match="HMAC"):
        read_api_port(tmp_path)


def test_read_api_port_rejects_a_missing_secrets_file(tmp_path: Path) -> None:
    (tmp_path / state_module.STATE_FILENAME).write_text("{}", encoding="utf-8")
    with pytest.raises(LaunchError, match="could not read"):
        read_api_port(tmp_path)


# ---------------------------------------------------------------------------
# TCP liveness check (FAR-3042)
# ---------------------------------------------------------------------------


def test_port_open_true_for_a_listening_socket() -> None:
    server = _Server(204)
    try:
        assert port_open(server.port, timeout=2.0) is True
    finally:
        server.stop()


def test_port_open_false_when_the_connection_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(ui.socket, "create_connection", refuse)
    assert port_open(18000) is False


# ---------------------------------------------------------------------------
# launcher liveness (FAR-3046)
# ---------------------------------------------------------------------------


def _seed_lock(data_dir: Path, pid: int) -> Path:
    """Write the launcher lock sibling named for *data_dir* with a holder PID."""
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps({"pid": pid, "mode": "serve", "acquired_at": 1.0}), encoding="utf-8")
    return lock_path


def test_launcher_running_true_for_a_live_lock_holder(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed_lock(data_dir, os.getpid())

    assert ui.launcher_running(data_dir) is True


def test_launcher_running_false_when_the_holder_pid_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed_lock(data_dir, os.getpid())
    monkeypatch.setattr("farna.launcher.supervisor._pid_alive", lambda _pid: False)

    assert ui.launcher_running(data_dir) is False


def test_launcher_running_false_without_a_lock_file(tmp_path: Path) -> None:
    assert ui.launcher_running(tmp_path / "data") is False


# ---------------------------------------------------------------------------
# readiness probe
# ---------------------------------------------------------------------------


def test_probe_ready_accepts_a_success_status() -> None:
    server = _Server(204)
    try:
        assert probe_ready(server.port) is True
    finally:
        server.stop()


def test_probe_ready_rejects_an_error_status() -> None:
    server = _Server(500)
    try:
        assert probe_ready(server.port) is False
    finally:
        server.stop()


def test_probe_ready_treats_a_connection_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RefusingConnection:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def request(self, *args: object, **kwargs: object) -> None:
            raise OSError("connection refused")

        def close(self) -> None:
            return None

    monkeypatch.setattr(http.client, "HTTPConnection", _RefusingConnection)
    assert probe_ready(18000) is False


def test_probe_ready_treats_a_protocol_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BadProtocol:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def request(self, *args: object, **kwargs: object) -> None:
            raise http.client.HTTPException("bad status line")

        def close(self) -> None:
            return None

    monkeypatch.setattr(http.client, "HTTPConnection", _BadProtocol)
    assert probe_ready(18000) is False


# ---------------------------------------------------------------------------
# UI-root probe (FAR-3042)
# ---------------------------------------------------------------------------


class _FakeResponse:
    """A minimal stand-in for an ``http.client.HTTPResponse``."""

    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def test_probe_ui_accepts_a_serving_ui_root() -> None:
    server = _Server(200)
    try:
        assert probe_ui(server.port, timeout=2.0) is True
    finally:
        server.stop()


def test_probe_ui_asks_the_ui_root_not_the_readiness_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_open(url: str, *, timeout: float) -> object:
        seen.append(url)
        return _FakeResponse(200)

    monkeypatch.setattr(ui, "_open_loopback", fake_open)
    assert probe_ui(18000, timeout=1.0) is True
    assert seen == ["http://127.0.0.1:18000/"]


def test_probe_ui_keeps_polling_while_the_port_is_not_listening(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    outcomes: list[object] = [OSError("connection refused"), _FakeResponse(200)]

    def fake_open(url: str, *, timeout: float) -> object:
        calls.append(url)
        outcome = outcomes.pop(0)
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    monkeypatch.setattr(ui, "_open_loopback", fake_open)
    assert probe_ui(18000, timeout=5.0, interval=0.0) is True
    assert len(calls) == 2


def test_probe_ui_rejects_a_non_success_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui, "_open_loopback", lambda url, *, timeout: _FakeResponse(503))
    assert probe_ui(18000, timeout=0.05, interval=0.01) is False


def test_probe_ui_treats_a_protocol_error_as_not_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad(url: str, *, timeout: float) -> object:
        raise http.client.BadStatusLine("nonsense")

    monkeypatch.setattr(ui, "_open_loopback", bad)
    assert probe_ui(18000, timeout=0.05, interval=0.01) is False


def test_probe_ui_gives_up_after_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    per_request_timeouts: list[float] = []

    def always_refuse(url: str, *, timeout: float) -> object:
        per_request_timeouts.append(timeout)
        raise OSError("connection refused")

    monkeypatch.setattr(ui, "_open_loopback", always_refuse)
    assert probe_ui(18000, timeout=0.05, interval=0.01) is False
    assert len(per_request_timeouts) > 1
    assert per_request_timeouts[0] == ui.PROBE_UI_REQUEST_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# default opener selection
# ---------------------------------------------------------------------------


def test_default_open_command_on_macos_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert default_open_command() == DARWIN_OPEN_COMMAND


def test_default_open_command_on_linux_prefers_xdg_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert default_open_command() == "xdg-open"


def test_default_open_command_on_linux_falls_back_to_sensible_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui.shutil, "which", lambda name: "/usr/bin/sensible-browser" if name == "sensible-browser" else None)
    assert default_open_command() == "sensible-browser"


def test_default_open_command_on_linux_without_an_opener_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    assert default_open_command() is None


def test_default_open_command_on_another_platform_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert default_open_command() is None


# ---------------------------------------------------------------------------
# open_url
# ---------------------------------------------------------------------------


def test_open_url_honours_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", "xdg-open --new-window")
    monkeypatch.setattr(ui.subprocess, "run", lambda argv, **kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))

    open_url(19000)

    assert calls == [["xdg-open", "--new-window", "http://127.0.0.1:19000/"]]


def test_open_url_captures_the_openers_own_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """A helper like sensible-browser must not write into the operator's terminal."""
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "sensible-browser: browser not found\n", "")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(ui.subprocess, "run", fake_run)

    open_url(18000)

    assert seen["capture_output"] is True
    assert seen["text"] is True


def test_open_url_uses_the_default_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(ui.subprocess, "run", lambda argv, **kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))

    open_url(18000)

    assert calls == [[DARWIN_OPEN_COMMAND, "http://127.0.0.1:18000/"]]


def test_open_url_without_any_opener_raises_the_not_found_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing opener is its own type: only that case reads 'no browser found'."""
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", "")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui.shutil, "which", lambda name: None)
    with pytest.raises(OpenCommandNotFoundError, match="no URL opener"):
        open_url(18000)


def test_open_url_rejects_a_malformed_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", '"unbalanced')
    with pytest.raises(LaunchError, match="invalid FARNA_CONTROL_OPEN_COMMAND"):
        open_url(18000)


def test_open_url_reports_a_missing_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("no opener")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(ui.subprocess, "run", refuse)
    with pytest.raises(LaunchError, match="could not open"):
        open_url(18000)


def test_open_url_rejects_a_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(ui.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 2, "", "no browser"))
    with pytest.raises(LaunchError, match="opener exited 2"):
        open_url(18000)


def test_open_url_reports_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=30)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(ui.subprocess, "run", slow)
    with pytest.raises(LaunchError, match="did not finish"):
        open_url(18000)
