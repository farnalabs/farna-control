"""FAR-3095: the CLI refuses to report stopped/started over a held system port.

The SAQ system worker binds a FIXED port (127.0.0.1:8081). A worker left behind
by a partial stop keeps it, and the next ``start`` then spawns a worker that
exits immediately — the stack looks up while ``saq-system`` is dead. These
tests pin both user-facing refusals at the CLI boundary, with a REAL listener
so the holder detection (lsof on macOS, /proc on Linux) is exercised.
"""

from __future__ import annotations

import contextlib
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

import farna.cli.main as cli_main
import farna.launcher.supervisor as supervisor_module
from farna.launcher.supervisor import RUNTIME_FILENAME, write_runtime_manifest

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="port-holder detection is POSIX-only")

_POPEN = subprocess.__dict__["Popen"]

_HOLD_PORT_SCRIPT = """
import socket, sys, time
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", int(sys.argv[1])))
sock.listen(1)
print("listening", flush=True)
while True:
    time.sleep(1)
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _hold_port(tmp_path: Path, port: int) -> subprocess.Popen[bytes]:
    script = tmp_path / "hold_port.py"
    script.write_text(_HOLD_PORT_SCRIPT, encoding="utf-8")
    process = _POPEN([sys.executable, str(script), str(port)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for _ in range(200):
        if not _port_is_free(port):
            return process
        time.sleep(0.05)
    process.kill()
    process.wait(timeout=5)
    raise AssertionError(f"the test service never bound 127.0.0.1:{port}")


def _reap(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=5)
    with contextlib.suppress(OSError):
        if process.stdout is not None:
            process.stdout.close()


@requires_posix
def test_stop_fails_loudly_when_the_system_port_is_still_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A confirmed lock release is not a stopped stack if 8081 is still bound.

    The CLI must exit non-zero, name the holder PID, and never print
    "Farna Control stopped." over the partial stop (FAR-3095).
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # Evidence that a stack ran here, so this stop owns the port question.
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {})
    port = _free_port()
    holder = _hold_port(tmp_path, port)
    monkeypatch.setattr(supervisor_module, "system_worker_port", lambda: port, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_FREE_TIMEOUT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_POLL_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(supervisor_module, "request_stop", lambda _data_dir, **_kwargs: 0)
    monkeypatch.setattr(supervisor_module, "launcher_is_running", lambda _data_dir: True)
    try:
        result = CliRunner().invoke(cli_main.cli, ["stop", "--data-dir", str(data_dir)])

        assert result.exit_code == 1
        assert "did NOT stop cleanly" in result.stderr
        assert f"127.0.0.1:{port}" in result.stderr
        assert str(holder.pid) in result.stderr
        assert "Farna Control stopped." not in result.output
    finally:
        _reap(holder)


@requires_posix
def test_start_refuses_when_a_foreign_process_holds_the_system_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Start names the holder instead of spawning a worker that would exit.

    ``run_start`` must never be reached: the pre-start guard fails the command
    with the holder PID (FAR-3095).
    """
    import farna.launcher.entry as entry_module

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "state.json").write_text("{}", encoding="utf-8")
    port = _free_port()
    holder = _hold_port(tmp_path, port)
    started: list[Path] = []
    monkeypatch.setattr(supervisor_module, "system_worker_port", lambda: port, raising=False)
    monkeypatch.setattr(supervisor_module, "launcher_is_running", lambda _data_dir: False)
    monkeypatch.setattr(entry_module, "run_start", lambda data_dir, **_kwargs: started.append(data_dir) or 0)
    try:
        result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(data_dir)])

        assert result.exit_code == 1
        assert "cannot start" in result.stderr
        assert f"127.0.0.1:{port}" in result.stderr
        assert str(holder.pid) in result.stderr
        assert not started
    finally:
        _reap(holder)


def test_start_does_not_probe_the_port_for_an_uninitialised_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely fresh data dir is left to its first boot (no false refusal).

    The guard only applies once the dir has been bootstrapped, so an empty
    ``--data-dir`` does not fail because some unrelated process owns the port.
    """
    import farna.launcher.entry as entry_module

    started: list[Path] = []
    monkeypatch.setattr(entry_module, "run_start", lambda data_dir, **_kwargs: started.append(data_dir) or 0)
    monkeypatch.setattr(
        supervisor_module,
        "system_port_held",
        lambda *_args, **_kwargs: pytest.fail("a fresh data dir must not probe the system port"),
    )

    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(tmp_path / "fresh")])

    assert result.exit_code == 0
    assert started


def test_start_proceeds_when_an_initialised_dir_has_a_free_system_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard runs on an initialised dir and lets a free port boot normally."""
    import farna.launcher.entry as entry_module

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "state.json").write_text("{}", encoding="utf-8")
    started: list[Path] = []
    monkeypatch.setattr(supervisor_module, "launcher_is_running", lambda _data_dir: False)
    monkeypatch.setattr(supervisor_module, "system_port_held", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(entry_module, "run_start", lambda data_dir, **_kwargs: started.append(data_dir) or 0)

    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(data_dir)])

    assert result.exit_code == 0
    assert started == [data_dir]
    assert "cannot start" not in result.stderr


def test_stop_succeeds_when_a_left_child_manifest_exists_but_the_port_is_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recorded stack whose port is free is a clean stop (the bound wait runs)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {})
    free_port = _free_port()
    monkeypatch.setattr(supervisor_module, "system_worker_port", lambda: free_port)
    monkeypatch.setattr(supervisor_module, "request_stop", lambda _data_dir, **_kwargs: 0)
    monkeypatch.setattr(supervisor_module, "launcher_is_running", lambda _data_dir: False)

    result = CliRunner().invoke(cli_main.cli, ["stop", "--data-dir", str(data_dir)])

    assert result.exit_code == 0
    assert "Farna Control stopped." in result.output


def test_stop_of_an_uninvolved_data_dir_does_not_probe_the_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing ran here → nothing to prove: stop stays a quiet success."""
    monkeypatch.setattr(supervisor_module, "request_stop", lambda _data_dir, **_kwargs: 0)
    monkeypatch.setattr(supervisor_module, "launcher_is_running", lambda _data_dir: False)
    monkeypatch.setattr(
        supervisor_module,
        "wait_for_system_port_free",
        lambda **_kwargs: pytest.fail("an empty data dir must not probe the system port"),
    )

    result = CliRunner().invoke(cli_main.cli, ["stop", "--data-dir", str(tmp_path)])

    assert result.exit_code == 0
    assert "Farna Control stopped." in result.output
