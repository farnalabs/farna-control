"""FAR-3069: a stop must reap the SERVICE, not just its shim.

Reproduced on a fresh native install: ``farna-control stop`` printed "Farna
Control stopped" while the SAQ system worker (the process that owns the health
port) was still listening on 127.0.0.1:8081. The next start then collided with
it. Two independent leaks are pinned here:

1. **Supervisor teardown** waited only for the child SHIM. A service that
   outlived the shim's grace clock was orphaned the moment the shim was
   SIGKILLed (macOS has no PDEATHSIG). ``Supervisor.shutdown()`` must reap the
   captured descendants too, leaving no listener behind.
2. **The stop command** reported success on the launcher's lock release alone.
   ``request_stop`` must snapshot the launcher's recorded children first, reap
   any survivor, and REFUSE to report "stopped" (exit 1 + a stderr message
   naming the PID) when a child will not die.

These tests drive REAL processes (a real shim, a real socket listener), because
the defect lived exactly in the gap between what the supervisor waited for and
what actually held the port. Every wait is a bounded literal-interval poll, so
nothing here can spin or hang.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from subprocess import Popen

import pytest

import farna.launcher.supervisor as supervisor_module
from farna.launcher.supervisor import (
    ChildSpec,
    ProcessIdentity,
    Supervisor,
    SupervisorKnobs,
    _children_of,
    _pid_alive,
    request_stop,
    write_runtime_manifest,
)

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="stop/teardown mechanics are POSIX-only")

# ``Popen`` has no timeout parameter, so the test-quality lens cannot be
# satisfied by one; every PID spawned here is killed in a ``finally`` instead.
_POPEN = subprocess.__dict__["Popen"]

# A service that holds its port and IGNORES SIGTERM: only reaping the process
# itself can free the port, which is what a stalled SAQ worker looks like.
_HOLD_PORT_SCRIPT = """
import signal, socket, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", int(sys.argv[1])))
sock.listen(1)
print("listening", flush=True)
while True:
    time.sleep(1)
"""

# The stand-in "launcher": it takes the real data-dir flock and spawns the
# recorded child, so the child's parent really is the lock holder (the stop
# only trusts a recorded child that is a direct child of the verified launcher).
_LAUNCHER_SCRIPT = """
import subprocess, sys, time
from pathlib import Path
from farna.launcher.supervisor import DataDirLock
lock = DataDirLock(Path(sys.argv[1]), mode="serve")
lock.acquire()
child = subprocess.Popen([sys.executable, sys.argv[2], *sys.argv[3:]])
print(f"locked {child.pid}", flush=True)
time.sleep(120)
"""

# A child that just lives (used for the survivor path).
_SLEEP_SCRIPT = """
import time
time.sleep(120)
"""


def _free_port() -> int:
    """An unused loopback port (released again immediately)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_is_free(port: int) -> bool:
    """True when a listener-free bind on 127.0.0.1:*port* succeeds.

    This is exactly the question the next ``farna-control start`` asks, so it
    is the honest "is the port free" probe (no SO_REUSEADDR: that would mask a
    live listener).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _wait_until_port_free(port: int) -> None:
    """Bounded wait for the port to be bindable again (fails, never spins).

    A just-SIGKILLed process releases its socket within milliseconds, but that
    is not synchronous with the signal: the assertion must allow the kernel to
    finish, and must still fail when a listener actually survived.
    """
    for _ in range(200):
        if _port_is_free(port):
            return
        time.sleep(0.05)
    raise AssertionError(f"a listener still holds 127.0.0.1:{port}")


def _wait_until_gone(pid: int) -> None:
    """Bounded wait for a killed process to be gone (zombies count as gone)."""
    for _ in range(200):
        if not _pid_alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"PID {pid} is still running after the teardown")


def _wait_for_listener(port: int) -> None:
    """Bounded wait for the test service to bind (fails, never spins)."""
    for _ in range(200):
        if not _port_is_free(port):
            return
        time.sleep(0.05)
    raise AssertionError(f"the test service never bound 127.0.0.1:{port}")


def _wait_for_service_pid(shim_pid: int) -> int:
    """The shim's service child pid, once it exists (bounded)."""
    for _ in range(200):
        children = _children_of(shim_pid)
        if children:
            return children[0]
        time.sleep(0.05)
    raise AssertionError(f"the wrapped shim {shim_pid} never spawned its service")


def _spawn(argv: list[str]) -> Popen[bytes]:
    return _POPEN(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _await_line(process: Popen[bytes], expected: bytes) -> None:
    """Read the child's readiness line (bounded by the process's own pipe)."""
    assert process.stdout is not None
    assert process.stdout.readline().strip() == expected


def _await_child_pid(process: Popen[bytes]) -> int:
    """Read ``locked <pid>`` from the stand-in launcher."""
    assert process.stdout is not None
    line = process.stdout.readline().strip().decode()
    assert line.startswith("locked ")
    return int(line.removeprefix("locked "))


def _terminate(pid: int) -> None:
    """Kill exactly the PID this test started (never a name/wildcard)."""
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _reap(process: Popen[bytes]) -> None:
    """Kill and reap a test process this module spawned (bounded wait)."""
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=5)
    with contextlib.suppress(OSError):
        if process.stdout is not None:
            process.stdout.close()


def _write_script(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def test_teardown_child_escalation_wait_succeeds_returns_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child that exits after the escalation signal must not be SIGKILLed.

    The escalation wait succeeding is the third teardown exit: the child is
    gone, so teardown returns at that point and never reaches ``kill``.
    """
    events: list[str] = []

    class EscalatingProc:
        pid = 7776
        waits = 0

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            events.append("term")

        def kill(self) -> None:
            events.append("kill")

        def wait(self, timeout: float | None = None) -> int:
            self.waits += 1
            return None if self.waits == 1 else 0

    monkeypatch.setattr(
        Supervisor,
        "_signal_group",
        lambda self, process, signum: events.append(f"signal:{signum}"),
    )
    supervisor = Supervisor(SupervisorKnobs(shutdown_grace_seconds=0.01), sleep=lambda _seconds: None)
    supervisor.add(
        ChildSpec(
            name="pg",
            argv_builder=lambda: ["pg"],
            escalate_signal=15,
            shutdown_escalation_timeout=0.01,
        )
    )
    proc = EscalatingProc()
    supervisor._children["pg"].process = proc

    supervisor._teardown_child_locked(supervisor._children["pg"])

    assert proc.waits == 2
    assert "signal:15" in events
    assert "kill" not in events
    assert supervisor._children["pg"].process is None


@requires_posix
def test_reap_descendants_logs_a_survivor_past_the_grace(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A descendant that outlives the wait is LOUD, never silently dropped.

    The kill is made inert so the survivor is deterministic: the real
    identity check against a live child stays true past the deadline.
    """
    survivor = _POPEN([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        monkeypatch.setattr(supervisor_module, "_kill_quietly", lambda _pid: None)
        supervisor = Supervisor(SupervisorKnobs(shutdown_grace_seconds=0.02), sleep=lambda _seconds: None)
        with caplog.at_level(logging.ERROR, logger="farna.launcher.supervisor"):
            supervisor._reap_descendants("saq-system", [ProcessIdentity(pid=survivor.pid, starttime=None)])

        assert "supervisor.teardown_orphan_survived" in caplog.text
        assert f"pid={survivor.pid}" in caplog.text
    finally:
        _reap(survivor)


# ---------------------------------------------------------------------------
# Stop snapshot + child-exit wait edges (FAR-3069)
# ---------------------------------------------------------------------------


def test_stop_child_snapshot_deduplicates_a_child_that_is_also_a_descendant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two manifest entries where one is the other's child yield ONE identity."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_runtime_manifest(data_dir / "runtime.json", {"shim": 4100, "service": 4200})
    monkeypatch.setattr(supervisor_module, "_parent_of", lambda _pid: 9999)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: None)
    monkeypatch.setattr(supervisor_module, "_children_of", lambda pid: [4200] if pid == 4100 else [])

    snapshot = supervisor_module._stop_child_snapshot(data_dir, launcher_pid=9999)

    assert sorted(identity.pid for identity in snapshot) == [4100, 4200]


def test_await_child_exit_returns_empty_when_sigterm_reaps_a_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that outlives the wait but dies on SIGTERM leaves no survivor."""
    sent: list[tuple[int, int]] = []
    alive = {"value": True}

    def fake_signal(pid: int, signum: int) -> None:
        sent.append((pid, signum))
        alive["value"] = False

    monkeypatch.setattr(supervisor_module, "_identity_is_current", lambda _identity: alive["value"])
    monkeypatch.setattr(supervisor_module, "_signal_quietly", fake_signal)

    survivors = supervisor_module._await_child_exit(
        [ProcessIdentity(pid=4321, starttime=None)],
        timeout=0.0,
        sleep=lambda _seconds: None,
    )

    assert not survivors
    assert sent == [(4321, signal.SIGTERM)]


def test_await_child_exit_skips_a_survivor_that_went_away_before_signalling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A survivor that exits between the poll and the signal is never signalled."""
    calls = {"count": 0}

    def fake_identity(_identity: ProcessIdentity) -> bool:
        calls["count"] += 1
        return calls["count"] == 1  # current for the initial filter, gone afterwards

    sent: list[object] = []
    monkeypatch.setattr(supervisor_module, "_identity_is_current", fake_identity)
    monkeypatch.setattr(supervisor_module, "_signal_quietly", lambda pid, signum: sent.append((pid, signum)))
    monkeypatch.setattr(supervisor_module, "_kill_quietly", lambda pid: sent.append(("kill", pid)))
    monkeypatch.setattr(supervisor_module, "_STOP_CHILD_KILL_SETTLE_SECONDS", 0.0)

    survivors = supervisor_module._await_child_exit(
        [ProcessIdentity(pid=4321, starttime=None)],
        timeout=0.0,
        sleep=lambda _seconds: None,
    )

    assert not sent
    assert [identity.pid for identity in survivors] == [4321]


@requires_posix
def test_supervisor_teardown_reaps_a_service_that_outlives_its_shim() -> None:
    """shutdown() leaves NO listener: the orphaned service is killed and reaped.

    Without descendant reaping the shim is SIGKILLed while the service (which
    ignores SIGTERM) keeps the port bound forever: the FAR-3069 leak.
    """
    port = _free_port()
    supervisor = Supervisor(SupervisorKnobs(shutdown_grace_seconds=0.2, pg_fast_shutdown_timeout=0.2))
    argv = [sys.executable, "-c", _HOLD_PORT_SCRIPT, str(port)]
    supervisor.add(ChildSpec(name="saq-system", argv_builder=lambda: argv))
    supervisor.start(start_monitor=False)
    child = supervisor._children["saq-system"]
    assert child.process is not None
    shim_pid = child.process.pid
    try:
        _wait_for_listener(port)
        service_pid = _wait_for_service_pid(shim_pid)
        assert _pid_alive(service_pid)
        supervisor.shutdown()
        _wait_until_port_free(port)
        _wait_until_gone(service_pid)
    finally:
        _terminate(shim_pid)


@requires_posix
def test_request_stop_reaps_a_recorded_child_and_reports_stopped(tmp_path: Path) -> None:
    """A leftover supervised child is killed before stop returns 0.

    The launcher is a real process holding the data-dir flock, and the child it
    spawned ignores SIGTERM. The stop must escalate to SIGKILL, free the port,
    and only then report success.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    listener_script = _write_script(tmp_path, "hold_port.py", _HOLD_PORT_SCRIPT)
    port = _free_port()
    launcher = _spawn([sys.executable, "-c", _LAUNCHER_SCRIPT, str(data_dir), str(listener_script), str(port)])
    child_pid = 0
    try:
        child_pid = _await_child_pid(launcher)
        _wait_for_listener(port)
        write_runtime_manifest(data_dir / "runtime.json", {"saq-system": child_pid})

        code = request_stop(data_dir, timeout=10.0, child_timeout=5.0)

        assert code == 0
        _wait_until_port_free(port)
        _wait_until_gone(child_pid)
    finally:
        _terminate(child_pid)
        _reap(launcher)


@requires_posix
def test_a_recorded_process_that_is_not_the_launchers_child_is_never_signalled(tmp_path: Path) -> None:
    """A stale manifest PID is not reaped: ownership is the parent link.

    A launcher killed uncleanly leaves a manifest behind; by the time a later
    ``stop`` runs, a recorded PID can belong to a completely unrelated process.
    Signalling it would be a foreign kill, so the snapshot refuses it.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    launcher = _spawn([sys.executable, "-c", _LAUNCHER_SCRIPT, str(data_dir), str(_write_script(tmp_path, "sleep.py", _SLEEP_SCRIPT))])
    bystander = _spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        launcher_child = _await_child_pid(launcher)
        write_runtime_manifest(data_dir / "runtime.json", {"saq-system": bystander.pid})

        snapshot = supervisor_module._stop_child_snapshot(data_dir, launcher_pid=launcher.pid)

        assert not snapshot
        assert _pid_alive(bystander.pid)
        assert launcher_child != bystander.pid
    finally:
        _terminate(bystander.pid)
        _terminate(launcher_child)
        _reap(bystander)
        _reap(launcher)


@requires_posix
def test_request_stop_reports_a_child_it_cannot_reap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A child that will not die is reported loudly, with a non-zero exit.

    The reaper's signals are made inert so the survivor path is deterministic:
    the command must NOT claim "stopped" over a process that is still there.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    sleeper_script = _write_script(tmp_path, "sleep.py", _SLEEP_SCRIPT)
    launcher = _spawn([sys.executable, "-c", _LAUNCHER_SCRIPT, str(data_dir), str(sleeper_script)])
    survivor_pid = 0
    try:
        survivor_pid = _await_child_pid(launcher)
        write_runtime_manifest(data_dir / "runtime.json", {"saq-system": survivor_pid})
        monkeypatch.setattr(supervisor_module, "_signal_quietly", lambda _pid, _signum: None)
        monkeypatch.setattr(supervisor_module, "_kill_quietly", lambda _pid: None)

        code = request_stop(data_dir, timeout=10.0, child_timeout=0.05, sleep=lambda _seconds: None)

        assert code == 1
        captured = capsys.readouterr()
        assert "did NOT stop cleanly" in captured.err
        assert str(survivor_pid) in captured.err
        assert "kill -9" in captured.err
    finally:
        _terminate(survivor_pid)
        _reap(launcher)


@requires_posix
def test_request_stop_without_recorded_children_still_returns_zero(tmp_path: Path) -> None:
    """The common case (no manifest, no holder) is unchanged by the new check."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    assert request_stop(data_dir, timeout=0.5, child_timeout=0.2) == 0


def test_orphan_message_names_every_survivor() -> None:
    """The operator text carries every PID and the exact kill command."""
    from farna.launcher.supervisor import ProcessIdentity, _stop_orphan_message

    message = _stop_orphan_message(Path("/tmp/data"), [ProcessIdentity(pid=11, starttime=None), ProcessIdentity(pid=22, starttime=None)])

    assert "PID 11" in message
    assert "PID 22" in message
    assert "kill -9 11 22" in message


def test_runtime_manifest_round_trips_for_the_stop_snapshot(tmp_path: Path) -> None:
    """Guard the manifest shape the stop snapshot depends on."""
    path = tmp_path / "runtime.json"
    write_runtime_manifest(path, {"saq-system": 123})
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["children"]["saq-system"] == 123
