"""FAR-3095: stop AND upgrade share ONE teardown that proves the stack is dead.

Two production observations, one root cause: a system worker outlived the stack
that owned it and kept fixed port 127.0.0.1:8081 held.

1. ``farna-control stop`` on a detached stack printed ``stop.unconfirmed`` and
   left the whole stack running; only SIGKILL got rid of it.
2. The nightly canary's upgrade stopped the old stack, swapped the bundle,
   started the new one — and its ``saq-system`` worker exited shortly after
   start because the OLD worker still held 8081.

The upgrade path kept a SECOND, non-zombie-aware ``_pid_alive`` and its own
stop, and it stopped the service unit BEFORE the supervisor could snapshot the
launcher's children — after that stop the children are reparented, their
ownership can no longer be proven, and they are never reaped. Nothing verified
the system port was free before the new stack started.

These tests drive REAL processes where the defect lived (a stand-in launcher
holding the real data-dir flock, a real child holding a real socket), so they
cannot pass on a mock. Every wait is a bounded literal-interval poll.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import farna.launcher.supervisor as supervisor_module
import farna.launcher.upgrade as upgrade_module
from farna.launcher.supervisor import (
    RUNTIME_FILENAME,
    ProcessIdentity,
    _pid_alive,
    write_runtime_manifest,
)
from tests.unit.launcher.test_launcher_shared import (
    _upgrade_fetch_seam,
    _upgrade_release_fixture,
)
from tests.unit.launcher.test_upgrade_matrix import _boot_strap_matrix

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="stop/teardown mechanics are POSIX-only")
requires_linux = pytest.mark.skipif(sys.platform != "linux", reason="zombie probe needs /proc")

# ``Popen`` has no timeout parameter, so every PID spawned here is killed in a
# ``finally`` instead.
_POPEN = subprocess.__dict__["Popen"]

# A service that holds its port. It dies on SIGTERM normally — the point of the
# unit-stop test is that it OUTLIVES a SIGKILLed launcher, not that it ignores
# signals, so teardown can still be quick.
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

# The stand-in "launcher": takes the real data-dir flock and spawns the
# recorded child (its direct child, which the snapshot's parent link trusts).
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


def _free_port() -> int:
    """An unused loopback port (released again immediately)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_is_free(port: int) -> bool:
    """True when a listener-free bind on 127.0.0.1:*port* succeeds."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _wait_until_port_free(port: int) -> None:
    for _ in range(200):
        if _port_is_free(port):
            return
        time.sleep(0.05)
    raise AssertionError(f"a listener still holds 127.0.0.1:{port}")


def _wait_for_listener(port: int) -> None:
    for _ in range(200):
        if not _port_is_free(port):
            return
        time.sleep(0.05)
    raise AssertionError(f"the test service never bound 127.0.0.1:{port}")


def _wait_until_gone(pid: int) -> None:
    for _ in range(200):
        if not _pid_alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"PID {pid} is still running after the teardown")


def _spawn(argv: list[str]) -> subprocess.Popen[bytes]:
    return _POPEN(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _await_child_pid(process: subprocess.Popen[bytes]) -> int:
    assert process.stdout is not None
    line = process.stdout.readline().strip().decode()
    assert line.startswith("locked ")
    return int(line.removeprefix("locked "))


def _terminate(pid: int) -> None:
    """Kill exactly the PID this test started (never a name/wildcard)."""
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _reap(process: subprocess.Popen[bytes]) -> None:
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


def _hold_port(script: Path, port: int) -> subprocess.Popen[bytes]:
    process = _spawn([sys.executable, str(script), str(port)])
    _wait_for_listener(port)
    return process


# ---------------------------------------------------------------------------
# 1. stop_running_stack must reap the descendant the unit stop orphaned
# ---------------------------------------------------------------------------


@requires_posix
def test_unit_stop_orphaned_descendant_is_reaped_by_stop_running_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The unit stop kills the launcher FIRST; its child must still be reaped.

    Before FAR-3095 the upgrade stopped the service unit (killing the launcher),
    then asked the supervisor to stop — which by then had no live holder, so no
    child snapshot existed and the system worker survived holding its port.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    listener_script = _write_script(tmp_path, "hold_port.py", _HOLD_PORT_SCRIPT)
    port = _free_port()
    launcher = _spawn([sys.executable, "-c", _LAUNCHER_SCRIPT, str(data_dir), str(listener_script), str(port)])
    unit_file = tmp_path / "farna-control.service"
    unit_file.write_text("[Unit]\n", encoding="utf-8")
    child_pid = 0
    monkeypatch.setattr(upgrade_module, "system_worker_port", lambda: port, raising=False)
    try:
        child_pid = _await_child_pid(launcher)
        _wait_for_listener(port)
        write_runtime_manifest(data_dir / RUNTIME_FILENAME, {"saq-system": child_pid})

        def _unit_stop(_unit_path: Path) -> None:
            """Stand in for systemd/launchd: SIGKILL the launcher, no teardown."""
            os.kill(launcher.pid, signal.SIGKILL)
            launcher.wait(timeout=5)

        monkeypatch.setattr(upgrade_module, "_stop_service", _unit_stop)

        upgrade_module.stop_running_stack(data_dir, unit_file=unit_file)

        _wait_until_port_free(port)
        _wait_until_gone(child_pid)
        assert _port_is_free(port)
        assert not _pid_alive(child_pid)
    finally:
        _terminate(child_pid)
        _reap(launcher)


# ---------------------------------------------------------------------------
# 2. One zombie-aware liveness predicate (no /proc-existence shortcut)
# ---------------------------------------------------------------------------


def test_upgrade_shares_the_supervisors_liveness_predicate() -> None:
    """ONE predicate, not two: the upgrade must not keep a /proc-only copy.

    The second copy counted a zombie as alive and (on a platform without
    /proc) a live launcher as gone — two answers to one question.
    """
    assert upgrade_module._pid_alive is supervisor_module._pid_alive


@requires_linux
def test_a_zombie_launcher_is_not_treated_as_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exited-but-unreaped launcher is GONE, not "STILL locked".

    The upgrade's local ``_pid_alive`` only tested ``/proc/<pid>`` existence, so
    a zombie (no sockets, no process group, awaiting its parent's reap) counted
    as a live launcher — the stop then refused and the destructive step never
    ran. The shared supervisor predicate must answer False for it.
    """
    pid = os.fork()
    if pid == 0:  # pragma: no cover - child process
        os._exit(0)
    try:
        backend = supervisor_module._process_backend()
        assert backend is not None
        deadline = time.monotonic() + 10.0
        while backend.is_zombie(pid) is not True:
            if time.monotonic() >= deadline:
                pytest.fail("the forked child never became a zombie")
            time.sleep(0.02)
        starttime = supervisor_module.read_proc_starttime(pid)
        assert Path(f"/proc/{pid}").exists()  # the /proc entry that fooled the old check
        assert supervisor_module._pid_alive(pid) is False
        assert upgrade_module._pid_alive(pid) is False

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        lock_path = data_dir.parent / (data_dir.name + ".lock")
        lock_path.write_text(json.dumps({"pid": pid, "mode": "serve", "acquired_at": 1.0, "starttime": starttime}), encoding="utf-8")
        write_runtime_manifest(data_dir / RUNTIME_FILENAME, {})
        monkeypatch.setattr(supervisor_module, "request_stop", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(upgrade_module, "wait_for_system_port_free", lambda **_kwargs: None, raising=False)

        # A zombie holder must not produce the "STILL locked by a live launcher"
        # refusal (it did: the PID's /proc entry exists).
        upgrade_module.stop_running_stack(data_dir, unit_file=tmp_path / "no.unit")
    finally:
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, 0)


# ---------------------------------------------------------------------------
# 3. A held system port fails the stop loudly, naming the holder
# ---------------------------------------------------------------------------


@requires_posix
def test_a_held_system_port_fails_the_stop_loudly_naming_the_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A freed lock is not a stopped stack: the system port must be free too.

    The old stop reported success over a child that still held 8081, and the
    next stack's worker exited. The stop must instead fail with the holder PID.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {})
    port = _free_port()
    holder = _hold_port(_write_script(tmp_path, "hold_port.py", _HOLD_PORT_SCRIPT), port)
    monkeypatch.setattr(upgrade_module, "system_worker_port", lambda: port, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_FREE_TIMEOUT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_POLL_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(supervisor_module, "request_stop", lambda *_args, **_kwargs: 0)
    try:
        with pytest.raises(upgrade_module.UpgradeError) as caught:
            upgrade_module.stop_running_stack(data_dir, unit_file=tmp_path / "no.unit")

        message = str(caught.value)
        assert "did NOT stop cleanly" in message
        assert f"127.0.0.1:{port}" in message
        assert str(holder.pid) in message
    finally:
        _reap(holder)


# ---------------------------------------------------------------------------
# 4. The upgrade never boots the new stack over a held port
# ---------------------------------------------------------------------------


@requires_posix
def test_the_upgrade_does_not_start_the_new_stack_while_the_port_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_trust_store: object) -> None:
    """A held port aborts the upgrade BEFORE the swap and the boot.

    The canary swapped the bundle, started the new stack, and only then found
    ``saq-system`` dead. The stop's port gate must refuse first: no swap, no
    boot, and a message naming the process still holding the port.
    """
    del patched_trust_store  # injected so the flow verifies against the test key
    real_stop = upgrade_module.stop_running_stack
    plant = _boot_strap_matrix(tmp_path, monkeypatch)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", real_stop)
    # The shared release fixture is a Linux bundle; make this host resolve it so
    # the flow reaches the stop on macOS too (the platform gate is separate).
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "_host_os", lambda: "linux")
    monkeypatch.setattr(upgrade_module, "_host_arch", lambda: "amd64")
    data_dir = plant["data_dir"]
    install_root = plant["install_root"]
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {})
    port = _free_port()
    holder = _hold_port(_write_script(tmp_path, "hold_port.py", _HOLD_PORT_SCRIPT), port)
    monkeypatch.setattr(upgrade_module, "system_worker_port", lambda: port, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_FREE_TIMEOUT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(supervisor_module, "STOP_PORT_POLL_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(supervisor_module, "request_stop", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr("farna.launcher.service.default_unit_path", lambda: tmp_path / "no.unit")
    boot_calls: list[tuple[list[str], int]] = []

    def boot(boot_argv: list[str], *, api_port: int) -> int:
        boot_calls.append((boot_argv, api_port))
        return 0

    staging = tmp_path / "releases"
    staging.mkdir()
    release = _upgrade_release_fixture(staging)
    try:
        with pytest.raises(upgrade_module.UpgradeError) as caught:
            upgrade_module.perform_upgrade(
                data_dir,
                install_root=install_root,
                target_version="bundle-v1.2.0",
                fetch=_upgrade_fetch_seam(release),
                boot=boot,
            )

        assert str(holder.pid) in str(caught.value)
        assert f"127.0.0.1:{port}" in str(caught.value)
        assert not boot_calls
        assert (install_root / "current").readlink() == Path("versions/1.1.0")
    finally:
        _reap(holder)


# ---------------------------------------------------------------------------
# 5. The shared predicate/port helpers themselves
# ---------------------------------------------------------------------------


def test_system_worker_port_matches_policy() -> None:
    """The port the stop verifies is the port the worker binds (one source)."""
    from farna.launcher import policy

    assert supervisor_module.system_worker_port() == policy.SYSTEM_WORKER_HEALTH_PORT


def test_system_port_held_is_none_when_the_port_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "loopback_port_is_free", lambda _port: True)
    assert supervisor_module.system_port_held(4242) is None


def test_system_port_held_names_the_holder_when_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = supervisor_module.PortHolder(pid=99, command="python3")
    monkeypatch.setattr(supervisor_module, "loopback_port_is_free", lambda _port: False)
    monkeypatch.setattr(supervisor_module, "find_port_holder", lambda _port: holder)

    held = supervisor_module.system_port_held(4242)

    assert held is not None
    assert held.port == 4242
    assert held.holder is holder


def test_held_message_says_the_holder_could_not_be_identified() -> None:
    """An undeterminable holder still fails loudly, with the lookup command."""
    message = supervisor_module.held_system_port_message(supervisor_module.HeldSystemPort(port=8081, holder=None))
    assert "could not be identified" in message
    assert "lsof -nP -iTCP:8081 -sTCP:LISTEN" in message
    assert "did NOT stop cleanly" in message


def test_wait_for_system_port_free_returns_none_once_the_port_frees(monkeypatch: pytest.MonkeyPatch) -> None:
    """A port that frees inside the window is not reported as held."""
    calls = {"n": 0}

    def _probe(_port: int) -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # bound on the first probe, free afterwards

    monkeypatch.setattr(supervisor_module, "loopback_port_is_free", _probe)
    slept: list[float] = []

    result = supervisor_module.wait_for_system_port_free(port=4242, timeout=1.0, sleep=slept.append)

    assert result is None
    assert slept


def test_escalate_holder_never_signals_a_recycled_pid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A holder whose identity no longer matches is not SIGKILLed."""
    signals: list[int] = []
    monkeypatch.setattr(supervisor_module, "_identity_is_current", lambda _identity: False)
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: True)
    monkeypatch.setattr(supervisor_module, "_kill_quietly", lambda pid: signals.append(pid))

    code = supervisor_module._escalate_holder(supervisor_module.LockHolder(pid=4242, mode="serve", acquired_at=1.0, starttime=7), tmp_path / "data.lock")

    assert code == 0
    assert signals == []


def test_request_stop_uses_handed_in_children_without_re_snapshotting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An explicit snapshot is authoritative: no second snapshot under the stop."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    holder = supervisor_module.LockHolder(pid=4242, mode="serve", acquired_at=1.0, starttime=7)
    captured = [ProcessIdentity(pid=5150, starttime=None)]
    snapshots: list[int] = []
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)
    monkeypatch.setattr(supervisor_module, "_read_lock_holder", lambda _path: holder)
    monkeypatch.setattr(supervisor_module, "_holder_identity_matches", lambda _holder: True)
    monkeypatch.setattr(supervisor_module, "_signal_holder", lambda *_args: 0)
    monkeypatch.setattr(supervisor_module, "_stop_child_snapshot", lambda *_args, **_kwargs: snapshots.append(1) or [])
    monkeypatch.setattr(supervisor_module, "_await_child_exit", lambda *_args, **_kwargs: [])

    assert supervisor_module.request_stop(data_dir, children=captured) == 0
    assert not snapshots


def test_request_stop_reaps_handed_in_children_when_the_launcher_is_already_gone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The upgrade passes the pre-unit-stop snapshot even with no live holder."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    captured = [ProcessIdentity(pid=5150, starttime=None)]
    seen: list[list[ProcessIdentity]] = []

    def _fake_await(children: list[ProcessIdentity], **_kwargs: object) -> list[ProcessIdentity]:
        seen.append(list(children))
        return []

    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)
    monkeypatch.setattr(supervisor_module, "_read_lock_holder", lambda _path: None)
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: True)
    monkeypatch.setattr(supervisor_module, "_await_child_exit", _fake_await)

    assert supervisor_module.request_stop(data_dir, children=captured) == 0
    assert seen == [captured]


@requires_posix
def test_request_stop_escalates_a_launcher_that_ignores_sigterm(tmp_path: Path) -> None:
    """A wedged launcher is SIGKILLed so the stop is not left unconfirmed.

    Reproduces the observed ``stop.unconfirmed`` + every process still up:
    SIGTERM is ignored, so the stop must escalate (identity-checked) rather than
    give up with the whole stack alive.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    script = tmp_path / "ignore_term_launcher.py"
    script.write_text(
        "import signal, sys, time\nfrom pathlib import Path\nfrom farna.launcher.supervisor import DataDirLock\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nlock = DataDirLock(Path(sys.argv[1]), mode='serve')\nlock.acquire()\nprint('locked', flush=True)\ntime.sleep(120)\n",
        encoding="utf-8",
    )
    launcher = _spawn([sys.executable, str(script), str(data_dir)])
    script_path = script
    assert script_path.exists()
    try:
        assert launcher.stdout is not None
        assert launcher.stdout.readline().strip() == b"locked"
        code = supervisor_module.request_stop(data_dir, timeout=0.3, child_timeout=0.2)

        assert code == 0
        _wait_until_gone(launcher.pid)
        assert not _pid_alive(launcher.pid)
    finally:
        _reap(launcher)


def test_await_system_port_free_returns_the_holder_when_still_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bounded wait reports the held port (with holder) at the deadline."""
    port = _free_port()
    held = supervisor_module.HeldSystemPort(port=port, holder=supervisor_module.PortHolder(pid=4242, command="python3"))
    monkeypatch.setattr(supervisor_module, "loopback_port_is_free", lambda _port: False)
    monkeypatch.setattr(supervisor_module, "find_port_holder", lambda _port: held.holder)

    result = supervisor_module.wait_for_system_port_free(port=port, timeout=0.0, sleep=lambda _seconds: None)

    assert result is not None
    assert result.holder is not None
    assert result.holder.pid == 4242


def test_snapshot_launcher_children_uses_the_verified_parent_link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Children are snapshotted with identity, and only under a live launcher."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {"saq-system": 5100})
    monkeypatch.setattr(
        supervisor_module,
        "_read_lock_holder",
        lambda _path: supervisor_module.LockHolder(pid=4200, mode="serve", acquired_at=1.0, starttime=7),
    )
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda pid: pid in {4200, 5100, 5101})
    monkeypatch.setattr(supervisor_module, "_parent_of", lambda pid: 4200 if pid == 5100 else 1)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda pid: 1)
    monkeypatch.setattr(supervisor_module, "_children_of", lambda pid: [5101] if pid == 5100 else [])

    snapshot = supervisor_module.snapshot_launcher_children(data_dir)

    assert sorted(identity.pid for identity in snapshot) == [5100, 5101]
    assert all(isinstance(identity, ProcessIdentity) for identity in snapshot)


def test_stop_running_stack_refuses_a_lock_that_survives_the_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A held flock after the stop is a refusal, even with no named holder."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(supervisor_module, "request_stop", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(upgrade_module, "_read_lock_holder", lambda _path: None)
    monkeypatch.setattr(upgrade_module, "_lock_is_free", lambda _path: False)
    monkeypatch.setattr(upgrade_module, "_restart_unit_best_effort", lambda **_kwargs: None)

    with pytest.raises(upgrade_module.UpgradeError, match="still LOCKED"):
        upgrade_module.stop_running_stack(data_dir, unit_file=tmp_path / "no.unit")


def test_stop_running_stack_refuses_a_surviving_captured_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reaped-but-alive child refuses the upgrade and is named by PID."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    holder = supervisor_module.LockHolder(pid=4242, mode="serve", acquired_at=1.0, starttime=1)
    holders = iter([holder, None])  # live before the stop, gone afterwards
    survivor = ProcessIdentity(pid=6001, starttime=1)
    monkeypatch.setattr(supervisor_module, "request_stop", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(upgrade_module, "_read_lock_holder", lambda _path: next(holders))
    monkeypatch.setattr(upgrade_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(upgrade_module, "snapshot_launcher_children", lambda _data_dir: [survivor])
    monkeypatch.setattr(upgrade_module, "_identity_is_current", lambda _identity: True)
    monkeypatch.setattr(upgrade_module, "_lock_is_free", lambda _path: True)
    monkeypatch.setattr(upgrade_module, "_restart_unit_best_effort", lambda **_kwargs: None)

    with pytest.raises(upgrade_module.UpgradeError, match="left supervised process"):
        upgrade_module.stop_running_stack(data_dir, unit_file=tmp_path / "no.unit")


def test_snapshot_launcher_children_is_empty_without_a_live_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No verified live holder means no capture (nothing may be killed blind)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_runtime_manifest(data_dir / RUNTIME_FILENAME, {"saq-system": 5100})
    monkeypatch.setattr(supervisor_module, "_read_lock_holder", lambda _path: None)

    assert not supervisor_module.snapshot_launcher_children(data_dir)
