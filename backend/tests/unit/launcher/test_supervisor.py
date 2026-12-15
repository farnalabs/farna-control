"""Unit tests for the in-app supervisor + data-dir lock (FAR-671 slice 2).

Locks: exclusive-lock refusal naming the holder, kernel-released locks,
crash-cap → degraded → teardown ordering, exponential backoff with sliding
window eviction, deferred (migration-head-gated) SAQ spawns, probe-failure
restarts, real-process orphan-free teardown, orphan reconciliation, the
runtime manifest, and the collect_status payload.

Timing tests use manual ``tick()`` driving with a fake clock — no
wall-clock sleeps; real-process tests use handshakes and bounded constant
polls, never computed sleeps (repo timing lesson).
"""

import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from subprocess import Popen

import pytest

import farna.launcher.secrets_file as secrets_file_module
import farna.launcher.supervisor as supervisor_module
from farna.launcher import policy as policy_module
from farna.launcher.secrets_file import load_or_create
from farna.launcher.state import LauncherState, save_state
from farna.launcher.supervisor import (
    ChildSpec,
    DataDirLock,
    DataDirLockError,
    LauncherError,
    LockHolder,
    ProbeOutcome,
    Supervisor,
    SupervisorKnobs,
    _children_of,
    _coexisting_lock_is_safe,
    _is_postgres_process,
    _live_readers,
    _read_lock_holder,
    _reader_is_live,
    _readers_dir,
    _shim_should_abandon,
    child_shim_argv,
    collect_status,
    knobs_from_env,
    read_proc_starttime,
    reconcile_orphans,
    request_stop,
    write_runtime_manifest,
)
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams, install_fake_win_kernel32

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="POSIX-only supervision mechanics")


@pytest.fixture
def deterministic_signal_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop fake-PID teardown tests from depending on the host PID table.

    ``_signal_group`` resolves a child's process group with ``os.getpgid(pid)``
    and then either ``os.killpg`` or ``os.kill``. These tests use fixed fake
    PIDs, so on a busy runner a colliding PID that leads its own group routes
    the signal to a real, unrelated process group - making the test flaky and,
    when the colliding PID is the xdist worker itself, crashing the worker.
    Force the documented non-group fallback and make the direct-PID signal
    inert. Mirrors the fixture of the same name in
    ``test_supervisor_coverage_extra.py``.
    """
    monkeypatch.setattr(
        supervisor_module.os,
        "getpgid",
        lambda _pid: (_ for _ in ()).throw(OSError("no such process")),
        raising=False,
    )
    monkeypatch.setattr(supervisor_module.os, "kill", lambda _pid, _signum: None)
    monkeypatch.setattr(supervisor_module.os, "killpg", lambda _pgid, _signum: None, raising=False)
    # Teardown also reaps the child's process DESCENDANTS (FAR-3069). With a
    # fake PID that could resolve to a live process on a busy runner, so the
    # process table is neutered for these fake-PID tests too.
    monkeypatch.setattr(supervisor_module, "_children_of", lambda _pid: [])
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: None)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class FakeProc:
    """Duck-typed process that has already exited (or stays alive on demand)."""

    _next_pid = 424242

    def __init__(self, *, exit_code: int = 7, alive: bool = False) -> None:
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.exit_code = exit_code
        self.alive = alive
        self.polls = 0
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        self.polls += 1
        if self.alive:
            return None
        return self.exit_code

    def terminate(self) -> None:
        self.terminated = True
        self.alive = False

    def kill(self) -> None:
        self.killed = True
        self.alive = False

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.alive else self.exit_code


class RecordingProc:
    """Duck-typed process recording teardown interactions in order."""

    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events
        self.pid = 5000 + len(events)

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.events.append(f"term:{self.name}")

    def kill(self) -> None:
        self.events.append(f"kill:{self.name}")

    def wait(self, timeout: float | None = None) -> int:
        self.events.append(f"wait:{self.name}")
        return 0


class AliveProc:
    """Always-alive duck-typed process recording terminate/kill (deadline paths)."""

    _next_pid = 61000

    def __init__(self) -> None:
        AliveProc._next_pid += 1
        self.pid = AliveProc._next_pid
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


class Harness:
    """Manual-clock supervisor with recorded spawns/hooks (no threads)."""

    def __init__(
        self,
        knobs: SupervisorKnobs | None = None,
        spec: ChildSpec | None = None,
        *,
        degraded_path: Path | None = None,
        degraded_context: Callable[[], dict[str, object]] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.spawned_argv: list[list[str]] = []
        self.processes: list[FakeProc] = []
        self.crashes: list[tuple[str, int]] = []
        self.degraded: list[str] = []
        if knobs is None:
            knobs = SupervisorKnobs(tick_seconds=0.01, restart_backoff_initial=0.01, restart_backoff_max=0.05)
        self.supervisor = Supervisor(
            knobs,
            spawner=self._spawn,
            clock=self.clock,
            sleep=lambda _seconds: None,
            crash_hook=self._crash,
            on_degraded=self._degraded,
            degraded_path=degraded_path,
            degraded_context=degraded_context,
            wall_clock=wall_clock if wall_clock is not None else (lambda: 1720000000.0),
        )
        self.supervisor.add(spec if spec is not None else ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"]))

    def _spawn(self, argv: list[str], env: dict[str, str] | None) -> FakeProc:
        self.spawned_argv.append(argv)
        proc = FakeProc()
        self.processes.append(proc)
        return proc

    def _crash(self, name: str, code: int) -> None:
        self.crashes.append((name, code))

    def _degraded(self, reason: str) -> None:
        self.degraded.append(reason)


def test_crash_cap_trips_degraded_stops_spawning_and_records_reason() -> None:
    harness = Harness(
        knobs=SupervisorKnobs(
            restart_backoff_initial=0.01,
            restart_backoff_max=0.02,
            crash_window_seconds=2.0,
            crash_cap=3,
        )
    )
    # Spawn, then three crash cycles — the cap trips ON the Nth crash (>=).
    harness.supervisor.tick()  # spawn #1
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # crash 1 → respawn scheduled at +0.01
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # spawn #2
    harness.supervisor.tick()  # crash 2
    harness.clock.advance(0.03)
    harness.supervisor.tick()  # spawn #3
    harness.supervisor.tick()  # crash 3 (== cap → trips NOW)
    assert harness.supervisor.degraded_reason is not None
    assert "postgres" in harness.supervisor.degraded_reason
    assert len(harness.degraded) == 1
    assert len(harness.crashes) == 3
    spawns_after_degrade = len(harness.spawned_argv)
    harness.clock.advance(1.0)
    harness.supervisor.tick()
    assert len(harness.spawned_argv) == spawns_after_degrade


def test_clean_exit_is_not_a_crash_and_clears_the_window() -> None:
    """Exit code 0 never feeds the cap or the crash hook, and resets the window."""
    harness = Harness(
        knobs=SupervisorKnobs(
            restart_backoff_initial=0.01,
            restart_backoff_max=0.02,
            crash_window_seconds=10.0,
            crash_cap=2,
        )
    )

    class ExitCodeProc(FakeProc):
        def __init__(self, code: int) -> None:
            super().__init__(exit_code=code)

    codes: list[int] = [7, 0, 7]
    harness.supervisor._spawner = lambda argv, env: ExitCodeProc(codes.pop(0) if codes else 7)  # type: ignore[method-assign]
    harness.supervisor.tick()  # spawn #1 (will exit 7)
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # crash 1 recorded → respawn at +0.01, backoff 0.02
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # spawn #2 (will exit 0)
    harness.supervisor.tick()  # clean exit: window cleared, NOT a crash
    assert harness.crashes == [("postgres", 7)]
    child = harness.supervisor._children["postgres"]
    assert not child.crash_times
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # spawn #3 (exits 7 — the clean exit reset the window)
    harness.supervisor.tick()  # crash with 7 — only ONE crash in the window now
    assert harness.supervisor.degraded_reason is None


def test_backoff_resets_to_initial_after_a_clean_exit() -> None:
    harness = Harness(
        knobs=SupervisorKnobs(
            restart_backoff_initial=0.01,
            restart_backoff_max=0.02,
            crash_window_seconds=1000.0,
            crash_cap=100,
        )
    )

    class ToggleProc(FakeProc):
        def __init__(self, code: int) -> None:
            super().__init__(exit_code=code)

    codes: list[int] = [7, 0]
    harness.supervisor._spawner = lambda argv, env: ToggleProc(codes.pop(0) if codes else 7)  # type: ignore[method-assign]
    harness.supervisor.tick()  # spawn #1 → crash 7
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # crash 1 → backoff doubled to 0.02
    child = harness.supervisor._children["postgres"]
    assert child.backoff == pytest.approx(0.02)
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # spawn #2 → exits 0
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # clean exit → backoff reset
    assert child.backoff == pytest.approx(0.01)


def test_deferred_child_spawns_only_after_start_condition() -> None:
    ready = {"value": False}

    def condition() -> bool:
        return ready["value"]

    spec = ChildSpec(name="saq-runs", argv_builder=lambda: ["saq-worker"], start_condition=condition)
    harness = Harness(spec=spec)
    harness.supervisor.tick()
    assert not harness.spawned_argv
    ready["value"] = True
    harness.supervisor.tick()
    assert len(harness.spawned_argv) == 1


def test_child_spec_cwd_reaches_the_spawner(tmp_path: Path) -> None:
    """FAR-2323: a spec's cwd_builder sets the spawned child's working directory."""
    spawned: list[tuple[list[str], Path]] = []

    def spawn(argv: list[str], env: dict[str, str] | None, cwd: str | Path) -> FakeProc:
        spawned.append((argv, Path(cwd)))
        return FakeProc(alive=True)

    supervisor = Supervisor(SupervisorKnobs(), spawner=spawn, clock=FakeClock(), sleep=lambda _seconds: None)
    supervisor.add(
        ChildSpec(
            name="redis",
            argv_builder=lambda: ["redis-server", ".redis-conf-x"],
            cwd_builder=lambda: tmp_path,
        )
    )
    supervisor.tick()

    assert spawned == [(["redis-server", ".redis-conf-x"], tmp_path)]


def test_spec_without_a_cwd_keeps_the_two_argument_spawner() -> None:
    """A cwd-less spec never calls the spawner with a third argument."""
    spawned: list[list[str]] = []

    def spawn(argv: list[str], env: dict[str, str] | None) -> FakeProc:
        spawned.append(argv)
        return FakeProc(alive=True)

    supervisor = Supervisor(SupervisorKnobs(), spawner=spawn, clock=FakeClock(), sleep=lambda _seconds: None)
    supervisor.add(ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"]))
    supervisor.tick()

    assert spawned == [["postgres-child"]]


def test_default_spawner_passes_the_cwd_to_popen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2323: the default spawner forwards the cwd to Popen (and omits it when unset)."""
    captured: list[dict[str, object]] = []

    class CapturingPopen:
        def __init__(self, argv: list[str], **kwargs: object) -> None:
            captured.append(dict(kwargs))
            self.pid = 4321
            self.stderr = None

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", CapturingPopen)
    monkeypatch.setattr(supervisor_module, "_process_backend", lambda: None)

    supervisor_module._default_spawner(["redis-server", ".redis-conf-x"], None, tmp_path)
    supervisor_module._default_spawner(["postgres", "--version"], None)

    assert captured[0]["cwd"] == str(tmp_path)
    assert "cwd" not in captured[1]


def test_probe_failure_after_health_restarts_through_crash_path() -> None:
    probe_results = [True, False]

    def probe() -> bool:
        if probe_results:
            return probe_results.pop(0)
        return False

    proc = FakeProc(alive=True)
    spec = ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"], probe=probe)
    harness = Harness(spec=spec)
    harness.supervisor._children["postgres"].process = proc
    harness.supervisor.tick()  # probe True → healthy
    child = harness.supervisor._children["postgres"]
    assert child.healthy
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # probe False → terminated, awaiting the exit
    assert proc.terminated
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # the terminated process is polled → real crash
    assert harness.crashes == [("postgres", 7)]
    assert child.process is None


def test_probe_unavailable_never_terminates_a_healthy_child() -> None:
    """A broken probe TOOL (UNAVAILABLE) must be distinguished from child-down."""
    outcomes: list[bool | ProbeOutcome] = [True, ProbeOutcome.UNAVAILABLE, False, ProbeOutcome.UNAVAILABLE]

    def probe() -> bool | ProbeOutcome:
        return outcomes.pop(0)

    proc = AliveProc()
    spec = ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"], probe=probe)
    harness = Harness(spec=spec)
    harness.supervisor._children["postgres"].process = proc
    harness.supervisor.tick()  # healthy
    child = harness.supervisor._children["postgres"]
    assert child.healthy
    harness.supervisor.tick()  # probe tool broken → child untouched
    assert child.healthy
    assert not proc.terminated
    harness.supervisor.tick()  # real probe failure → normal restart path
    assert proc.terminated
    harness.supervisor.tick()  # probe broken again while terminating — child untouched
    assert child.healthy  # the UNAVAILABLE outcome never mutates the healthy flag
    assert not proc.killed


def test_probe_exception_maps_to_unavailable() -> None:
    def broken() -> bool | ProbeOutcome:
        raise RuntimeError("probe tool exploded")

    proc = AliveProc()
    spec = ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"], probe=broken)
    harness = Harness(spec=spec)
    harness.supervisor._children["postgres"].process = proc
    harness.supervisor.tick()
    assert not proc.terminated
    assert not harness.crashes


def test_never_healthy_child_is_terminated_at_the_startup_deadline() -> None:
    """A child that never passes its probe must not wedge the supervisor."""
    spec = ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"], probe=lambda: False)
    harness = Harness(
        knobs=SupervisorKnobs(
            restart_backoff_initial=0.01,
            restart_backoff_max=0.02,
            health_check_timeout=1.0,
            shutdown_grace_seconds=0.01,
        ),
        spec=spec,
    )
    harness.supervisor._spawner = lambda argv, env: AliveProc()  # type: ignore[method-assign]
    harness.supervisor.tick()  # spawn
    child = harness.supervisor._children["postgres"]
    assert child.process is not None
    harness.clock.advance(0.5)
    harness.supervisor.tick()  # within the startup deadline — still probed
    assert not child.terminating_since
    harness.clock.advance(0.6)  # past spawn_time + health_check_timeout
    harness.supervisor.tick()  # deadline missed → terminate
    assert child.terminating_since is not None
    proc = child.process
    assert proc is not None
    assert proc.terminated
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # grace elapsed → kill escalation
    assert proc is not None
    assert proc.killed


def test_probe_less_child_is_presumed_live_after_the_liveness_deadline() -> None:
    """SAQ children (probe=None) turn healthy by surviving the startup window."""
    spec = ChildSpec(name="saq-runs", argv_builder=lambda: ["saq-worker"])
    harness = Harness(
        knobs=SupervisorKnobs(health_check_timeout=1.0),
        spec=spec,
    )
    proc = AliveProc()
    harness.supervisor._spawner = lambda argv, env: proc  # type: ignore[method-assign]
    harness.supervisor.tick()  # alive but within the deadline → not yet presumed live
    child = harness.supervisor._children["saq-runs"]
    assert child.spawned_at is not None
    assert not child.healthy
    harness.clock.advance(1.1)
    harness.supervisor.tick()  # liveness deadline passed → presumed live
    assert child.healthy
    harness.clock.advance(5.0)
    harness.supervisor.tick()  # stays live; never terminated by the supervisor
    assert not proc.terminated
    assert child.process is proc


def test_tick_survives_an_unexpected_child_exception() -> None:
    """A raise inside the per-child tick body is logged, not fatal."""

    class ExplodingProc:
        pid = 7000

        def poll(self) -> int | None:
            raise RuntimeError("os race")

        def terminate(self) -> None:
            raise AssertionError("never reached")

        def kill(self) -> None:
            raise AssertionError("never reached")

        def wait(self, timeout: float | None = None) -> int:
            return 1

    spec = ChildSpec(name="postgres", argv_builder=lambda: ["postgres-child"])
    harness = Harness(spec=spec)
    harness.supervisor.tick()  # spawn
    child = harness.supervisor._children["postgres"]
    child.process = ExplodingProc()  # type: ignore[assignment]
    harness.supervisor.tick()  # must not raise
    # The OTHER child still gets supervised after the explosion.
    harness.supervisor.add(ChildSpec(name="redis", argv_builder=lambda: ["redis-child"]))
    harness.supervisor.tick()
    assert harness.supervisor._children["redis"].process is not None
    assert harness.supervisor.degraded_reason is None


def test_teardown_order_and_escalation_follows_priority(deterministic_signal_group: None) -> None:
    events: list[str] = []

    def spawn(argv: list[str], env: dict[str, str] | None) -> RecordingProc:
        return RecordingProc(argv[0], events)

    supervisor = Supervisor(
        SupervisorKnobs(shutdown_grace_seconds=0.01, pg_fast_shutdown_timeout=0.02),
        spawner=spawn,
        clock=FakeClock(),
        sleep=lambda _seconds: None,
    )
    supervisor.add(
        ChildSpec(
            name="postgres",
            argv_builder=lambda: ["postgres"],
            shutdown_priority=1,
            teardown_signal=int(signal.SIGINT),
            shutdown_escalation_timeout=0.02,
        )
    )
    supervisor.add(ChildSpec(name="redis", argv_builder=lambda: ["redis"], shutdown_priority=2))
    supervisor.add(ChildSpec(name="saq", argv_builder=lambda: ["saq"], shutdown_priority=0))
    for child in supervisor._children.values():
        child.process = spawn(child.spec.argv_builder(), None)
    supervisor.shutdown()
    assert events == ["term:saq", "wait:saq", "term:postgres", "wait:postgres", "term:redis", "wait:redis"]
    for child in supervisor._children.values():
        assert child.process is None


def test_teardown_escapes_to_kill_when_child_ignores_grace(deterministic_signal_group: None) -> None:
    events: list[str] = []

    class StubbornProc:
        def __init__(self) -> None:
            self.pid = 6000

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            events.append("term")

        def kill(self) -> None:
            events.append("kill")

        def wait(self, timeout: float | None = None) -> int:
            if not self.killed_flag():
                raise RuntimeError("child ignores the signal")
            events.append("reaped")
            return 0

        def killed_flag(self) -> bool:
            return "kill" in events

    supervisor = Supervisor(
        SupervisorKnobs(shutdown_grace_seconds=0.01, pg_fast_shutdown_timeout=0.01),
        spawner=lambda argv, env: StubbornProc(),
        clock=FakeClock(),
        sleep=lambda _seconds: None,
    )
    supervisor.add(ChildSpec(name="sleeper", argv_builder=lambda: ["sleeper"]))
    supervisor._children["sleeper"].process = StubbornProc()
    supervisor.shutdown()
    assert events == ["term", "term", "kill", "reaped"]
    assert supervisor._children["sleeper"].process is None


# ---------------------------------------------------------------------------
# Data-dir lock
# ---------------------------------------------------------------------------


@requires_posix
def test_lock_refuses_second_holder_naming_pid_and_mode(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    first = DataDirLock(data_dir, mode="serve")
    first.acquire()
    second = DataDirLock(data_dir, mode="doctor")
    with pytest.raises(DataDirLockError) as excinfo:
        second.acquire()
    message = str(excinfo.value)
    assert f"holder PID {os.getpid()}" in message
    assert "mode 'doctor'" in message
    first.release()


@requires_posix
def test_lock_lets_a_backup_acquire_accompany_a_serve_holder(tmp_path: Path) -> None:
    """FAR-2942: a logical backup runs alongside a SERVING launcher.

    The data-dir lock is the LAUNCHER single-instance guard (ADR 031 Decision
    5), not a mutex on every operation that names the dir. ``backup`` is a
    reader — a logical pg_dump plus atomically-written config copies — and on a
    native install the bundled PostgreSQL only runs while the launcher does, so
    a backup that required the launcher to be stopped could never dump.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    serve = DataDirLock(data_dir, mode="serve")
    serve.acquire()
    try:
        reader = DataDirLock(data_dir, mode="backup")
        reader.acquire()
        shared = reader.shared_with
        assert shared is not None
        assert shared.pid == os.getpid()
        assert shared.mode == "serve"
        # The reader holds no flock: releasing it must leave the serving
        # launcher's holder record in place.
        reader.release()
        assert reader.shared_with is None
        holder = serve.holder
        assert holder is not None
        assert holder.mode == "serve"
        assert holder.pid == os.getpid()
    finally:
        serve.release()


@requires_posix
def test_lock_still_refuses_a_mutating_acquire_beside_a_serve_holder(tmp_path: Path) -> None:
    """Only the reader mode coexists: every mutator stays mutually exclusive."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    serve = DataDirLock(data_dir, mode="serve")
    serve.acquire()
    try:
        for mode in ("restore", "start", "doctor"):
            with pytest.raises(DataDirLockError) as excinfo:
                DataDirLock(data_dir, mode=mode).acquire()
            message = str(excinfo.value)
            assert "mode 'serve'" in message
            assert f"mode '{mode}'" in message
    finally:
        serve.release()


@requires_posix
def test_lock_refuses_a_backup_acquire_when_the_serve_record_is_not_live(tmp_path: Path) -> None:
    """Coexistence needs a PROVEN-LIVE serve holder, never the mode alone.

    The flock is held here (by this process), but the record is rewritten to
    name a ``serve`` pid that cannot exist. A record that only looks like a
    serving launcher must not license a lock-free reader.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    serve = DataDirLock(data_dir, mode="serve")
    serve.acquire()
    try:
        # Above Linux's pid_max (2**22), so no process can ever own it.
        lock_path.write_text(json.dumps({"pid": 4_194_305, "mode": "serve", "acquired_at": 1.0}), encoding="utf-8")
        with pytest.raises(DataDirLockError) as excinfo:
            DataDirLock(data_dir, mode="backup").acquire()
        assert "mode 'serve'" in str(excinfo.value)
    finally:
        serve.release()


def test_only_a_live_serve_holder_licenses_a_coexisting_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The coexistence rule itself, on every platform (no flock needed).

    Required for the pair AND for a proven-live holder: a ``serve`` record
    whose process is gone, a non-reader requester, or a non-serving holder all
    refuse, so the matrix can only ever widen the reader's case.
    """
    # A verifiable start-time identity is now required for coexistence; stub the
    # platform seam so this test means the same thing on every OS.
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda pid: 4242 if pid == os.getpid() else None)
    live = LockHolder(pid=os.getpid(), mode="serve", acquired_at=1.0, starttime=4242)
    assert _coexisting_lock_is_safe("backup", live) is True
    # A legacy record without an identity token cannot license a lock-free
    # reader: PID liveness alone cannot rule out PID reuse.
    assert _coexisting_lock_is_safe("backup", LockHolder(pid=os.getpid(), mode="serve", acquired_at=1.0)) is False
    # Every mutating/other requester still collides with the serving launcher.
    assert _coexisting_lock_is_safe("restore", live) is False
    assert _coexisting_lock_is_safe("start", live) is False
    assert _coexisting_lock_is_safe("doctor", live) is False
    # A backup coexists only with a SERVING launcher.
    assert _coexisting_lock_is_safe("backup", LockHolder(pid=os.getpid(), mode="restore", acquired_at=1.0)) is False
    # Above Linux's pid_max (2**22): the recorded process cannot exist.
    dead = LockHolder(pid=4_194_305, mode="serve", acquired_at=1.0)
    assert _coexisting_lock_is_safe("backup", dead) is False


def test_lock_shares_the_held_flock_only_for_an_allowed_pair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The acquire/release branch itself, exercised with a stubbed kernel primitive.

    The real flock path is POSIX-only (covered by the ``requires_posix`` tests
    above on CI); this drives the SAME branch everywhere by making every flock
    attempt look held while a live ``serve`` record is on disk.
    """
    import types

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps({"pid": os.getpid(), "mode": "serve", "acquired_at": 1.0, "starttime": 4242}), encoding="utf-8")
    # A verifiable identity is required for coexistence; stub the seam so the
    # held record reads as a live launcher on every platform.
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda pid: 4242 if pid == os.getpid() else None)

    def _flock_always_held(_fd: int, _op: int) -> None:
        raise OSError("held by the stubbed kernel")

    fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_flock_always_held)
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)

    reader = DataDirLock(data_dir, mode="backup")
    reader.acquire()
    shared = reader.shared_with
    assert shared is not None
    assert shared.mode == "serve"
    reader.release()
    # Releasing the reader drops its shared-with reference (it no longer shares
    # the dir) while the serving launcher's record survives.
    assert reader.shared_with is None
    assert _read_lock_holder(lock_path) is not None

    with pytest.raises(DataDirLockError):
        DataDirLock(data_dir, mode="restore").acquire()


@requires_posix
def test_lock_refuses_a_restore_while_a_coexisting_backup_is_reading(tmp_path: Path) -> None:
    """FAR-2942: a shared reader's presence blocks a mutating acquire.

    A lock-free backup takes no flock, so a restore used to stop the launcher,
    take the flock and rewrite the database mid-dump. The reader-presence
    registry closes that: restore refuses while the backup is still reading, and
    succeeds once it has released.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    serve = DataDirLock(data_dir, mode="serve")
    serve.acquire()
    backup = DataDirLock(data_dir, mode="backup")
    try:
        backup.acquire()
        # Mimic `restore`: the launcher is stopped (flock released) while the
        # backup keeps reading with no flock.
        serve.release()
        with pytest.raises(DataDirLockError) as excinfo:
            DataDirLock(data_dir, mode="restore").acquire()
        assert "coexisting backup" in str(excinfo.value)
        assert f"PID {os.getpid()}" in str(excinfo.value)
    finally:
        backup.release()
        serve.release()
    # Once the backup is gone the restore can take the data dir.
    restore = DataDirLock(data_dir, mode="restore")
    restore.acquire()
    restore.release()


@requires_posix
def test_stale_reader_presence_is_pruned_so_restore_is_not_blocked(tmp_path: Path) -> None:
    """A crashed reader's leftover record must not wedge every future restore."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    readers = _readers_dir(lock_path)
    readers.mkdir(parents=True)
    # A dead PID (above Linux's pid_max) and a partial temp file are ignored.
    (readers / "dead.json").write_text(json.dumps({"pid": 4_194_305, "mode": "backup", "acquired_at": 1.0, "starttime": 1}), encoding="utf-8")
    (readers / "corrupt.json").write_text("not json", encoding="utf-8")
    (readers / "partial.tmp").write_text("{", encoding="utf-8")

    assert _reader_is_live(LockHolder(pid=os.getpid(), mode="backup", acquired_at=1.0)) is True
    assert _reader_is_live(LockHolder(pid=4_194_305, mode="backup", acquired_at=1.0)) is False
    assert not _live_readers(lock_path)
    assert not (readers / "dead.json").exists()
    assert not (readers / "corrupt.json").exists()
    assert (readers / "partial.tmp").exists()
    # The stale reader no longer blocks a mutating acquire.
    restore = DataDirLock(data_dir, mode="restore")
    restore.acquire()
    restore.release()


def test_lock_refuses_when_the_serve_holder_vanishes_before_the_reader_records(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2942: record presence, then re-confirm the serve holder.

    If the launcher stops between the safety check and the presence record, a
    restore may be taking over; the reader must refuse rather than proceed
    lock-free, and its presence record must not survive the refusal.
    """
    import types

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps({"pid": os.getpid(), "mode": "serve", "acquired_at": 1.0, "starttime": 4242}), encoding="utf-8")
    serve_holder = LockHolder(pid=os.getpid(), mode="serve", acquired_at=1.0, starttime=4242)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda pid: 4242 if pid == os.getpid() else None)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)

    def _flock_always_held(_fd: int, _op: int) -> None:
        raise OSError("held by the stubbed kernel")

    monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_flock_always_held))
    # First read (safety check) = the live serve holder; second read (after the
    # presence record is written) = gone, so a restore is taking over.
    reads = iter([serve_holder, None])
    monkeypatch.setattr(supervisor_module, "_read_lock_holder", lambda _path: next(reads))

    reader = DataDirLock(data_dir, mode="backup")
    with pytest.raises(DataDirLockError, match="stopped"):
        reader.acquire()
    assert reader.shared_with is None
    assert not _live_readers(lock_path)


@requires_posix
def test_lock_release_allows_reacquire(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    lock.release()
    again = DataDirLock(data_dir, mode="serve")
    again.acquire()
    holder = again.holder
    assert holder is not None
    assert holder.pid == os.getpid()
    again.release()


@requires_posix
def test_lock_records_holder_metadata(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    holder = lock.holder
    assert holder is not None
    assert holder.pid == os.getpid()
    assert holder.mode == "serve"
    lock.release()


@requires_posix
def test_lock_records_holder_starttime_for_identity(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    holder = lock.holder
    assert holder is not None
    expected = read_proc_starttime(os.getpid())
    # Both supported platforms record the identity token (Linux /proc STARTTIME,
    # macOS libproc start time). The macOS branch used to assert None — written
    # before the darwin backend existed, and stale ever since.
    assert expected is not None
    assert holder.starttime == expected
    lock.release()


@requires_posix
def test_lock_release_clears_the_holder_record(tmp_path: Path) -> None:
    """A clean release truncates the holder JSON — no stale identity survives."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    lock.release()
    assert lock.holder is None
    assert not (data_dir.parent / (data_dir.name + ".lock")).read_text(encoding="utf-8")


_LOCK_CHILD_SCRIPT = """
import sys
from pathlib import Path
from farna.launcher.supervisor import DataDirLock

lock = DataDirLock(Path(sys.argv[1]), mode='serve')
lock.acquire()
Path(sys.argv[2]).write_text('locked')
import time
time.sleep(8)
"""


_LOCK_FLOCK_SCRIPT = """
import fcntl
import os
import sys
import time
from pathlib import Path

# Anonymous flock holder: locks the file fd WITHOUT writing the holder
# record, exercising the refusal branch that cannot name a culprit.
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
Path(sys.argv[2]).write_text("locked")
time.sleep(8)
"""


@requires_posix
def test_lock_refuses_anonymous_flock_without_holder_record(tmp_path: Path) -> None:
    """A foreign flock (no holder JSON) is refused as *another process*.

    The holder-record path (PID + mode + requested mode) is covered by
    test_lock_refuses_second_holder_naming_pid_and_mode; this one asserts the
    no-record branch stays distinct — it may NOT name a holder it cannot see.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    marker = tmp_path / "locked.marker"
    # Popen (not run+timeout): the holder must STILL hold the flock during the
    # in-process acquire — subprocess.run's timeout kills the child first.
    # Imported as a bare name because subprocess.Popen does not accept a
    # construction-time timeout keyword; the finally below bounds the child
    # with terminate + wait(timeout=10).
    proc = Popen(  # noqa: S603 — test driver, fixed argv below
        [sys.executable, "-c", _LOCK_FLOCK_SCRIPT, str(data_dir) + ".lock", str(marker)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(40):
            if marker.exists():
                break
            if proc.poll() is not None:
                pytest.fail(f"anonymous holder child exited early — stderr: {proc.stderr.read().decode()!r}")  # pyright: ignore[reportArgumentType]
            time.sleep(0.05)
        assert marker.exists(), "anonymous holder child never acquired the lock"
        second = DataDirLock(data_dir, mode="serve")
        with pytest.raises(DataDirLockError) as excinfo:
            second.acquire()
        message = str(excinfo.value)
        assert "locked by another process" in message
        assert "holder PID" not in message
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        # An unclosed stderr pipe is an unraisable ResourceWarning at GC, which
        # the unit suite escalates (and attributes to the NEXT test).
        if proc.stderr:
            proc.stderr.close()


@requires_posix
def test_lock_is_kernel_released_when_holder_dies(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    marker = tmp_path / "locked.marker"
    # The child holds the lock until the run timeout SIGKILLs it mid-hold;
    # the marker proves it had acquired before it died (no stdout handshake).
    # If it dies early (e.g. a broken child script) the captured stderr is
    # surfaced instead of silently passing a no-timeout run.
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        subprocess.run(  # noqa: S603 — test driver
            [sys.executable, "-c", _LOCK_CHILD_SCRIPT, str(data_dir), str(marker)],
            timeout=2.0,
            capture_output=True,
            check=False,
        )
    assert marker.exists(), f"lock-holder child exited before the timeout — its stderr: {excinfo.value.stderr!r}"
    second = DataDirLock(data_dir, mode="serve")
    second.acquire()
    holder = second.holder
    assert holder is not None
    assert holder.pid == os.getpid()
    second.release()


def test_lock_acquires_on_windows_through_the_named_mutex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2346: the Windows arm takes the named mutex instead of refusing."""
    install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    try:
        holder = lock.holder
        assert holder is not None
        assert holder.pid == os.getpid()
    finally:
        lock.release()


@requires_posix
def test_request_stop_signals_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    sent: list[int] = []

    def fake_kill(pid: int, signum: int) -> None:
        sent.append(signum)
        lock.release()  # the launcher releases the lock on SIGTERM

    monkeypatch.setattr(os, "kill", fake_kill)
    assert request_stop(data_dir, timeout=1.0) == 0
    assert sent == [signal.SIGTERM]


@requires_posix
def test_request_stop_without_holder_is_noop(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    assert request_stop(data_dir, timeout=0.5) == 0


@requires_posix
def test_request_stop_refuses_recycled_holder_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recycled PID is never SIGTERMed — the STARTTIME must match."""
    from farna.launcher import supervisor as supervisor_module

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    holder = lock.holder
    assert holder is not None
    # Rewrite the recorded starttime so the LIVE process no longer matches
    # (the PID was "reused" by another process since acquire).
    payload = {
        "pid": holder.pid,
        "mode": holder.mode,
        "acquired_at": holder.acquired_at,
        "starttime": (holder.starttime or 0) + 10_000,
    }
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps(payload), encoding="utf-8")
    sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        sent.append((pid, signum))

    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: False)
    with pytest.raises(LauncherError, match="was reused"):
        request_stop(data_dir, timeout=0.5)
    assert sent == []
    lock.release()


@requires_posix
def test_request_stop_treats_dead_recorded_holder_as_stopped(tmp_path: Path) -> None:
    """A recorded holder whose STARTTIME is gone (process dead) is not signalled."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    dead = _dead_pid()
    payload = {"pid": dead, "mode": "serve", "acquired_at": 1.0, "starttime": 42}
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps(payload), encoding="utf-8")
    assert request_stop(data_dir, timeout=0.5) == 0


@requires_posix
def test_request_stop_reports_unverifiable_holder_still_locking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy lock file (no starttime) + held lock → still verified via flock."""
    from farna.launcher import supervisor as supervisor_module

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    payload = {"pid": os.getpid(), "mode": "serve", "acquired_at": 1.0}
    lock_path = data_dir.parent / (data_dir.name + ".lock")
    lock_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: False)

    def fake_kill(pid: int, signum: int) -> None:
        pass

    monkeypatch.setattr(os, "kill", fake_kill)
    assert request_stop(data_dir, timeout=0.3) == 1


# ---------------------------------------------------------------------------
# Orphan reconciliation
# ---------------------------------------------------------------------------


def _dead_pid() -> int:
    output = subprocess.check_output(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        timeout=15,
        text=True,
    )
    return int(output.strip())


def test_reconcile_removes_dead_postmaster_pidfile(tmp_path: Path) -> None:
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{_dead_pid()}\n/pgdata\n1000.0\n5432\n")
    action = reconcile_orphans(pgdata)
    assert action == "removed_stale_postmaster_pid"
    assert not (pgdata / "postmaster.pid").exists()


def test_reconcile_refuses_live_postgres_pidfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n/pgdata\n12345.0\n5432\n")
    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: 12345.0)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)
    with pytest.raises(LauncherError, match="live postgres"):
        reconcile_orphans(pgdata)
    assert (pgdata / "postmaster.pid").exists()


def test_reconcile_treats_pid_reuse_as_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n/pgdata\n100000000.0\n5432\n")
    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: 12345.0)
    action = reconcile_orphans(pgdata)
    assert action == "removed_stale_postmaster_pid"
    assert not (pgdata / "postmaster.pid").exists()


def test_reconcile_names_a_live_restore_window_postmaster_by_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A SIGKILLed restore leaves an unsupervised postmaster: name it by pid."""
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n/pgdata\n12345.0\n5432\n")
    _write_window_record(tmp_path, monkeypatch, pid=os.getpid(), start_epoch=12345.0)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    with pytest.raises(LauncherError) as caught:
        reconcile_orphans(pgdata)

    message = str(caught.value)
    # The operator gets a pid and a command, not a cryptic live-postgres refusal.
    assert str(os.getpid()) in message
    assert str(tmp_path / "restore-window-postmaster.pid") in message
    assert f"kill -INT {os.getpid()}" in message
    assert "farna-control restore" in message
    assert (pgdata / "postmaster.pid").exists()


def test_reconcile_clears_a_dead_restore_window_pidfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A record naming a process that is gone is debris, not a refusal."""
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    _write_window_record(tmp_path, monkeypatch, pid=_dead_pid())
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: False)

    assert reconcile_orphans(pgdata) is not None
    assert not (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).exists()


def test_a_reused_pid_is_not_the_window_postmaster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a stale record name — or kill — an innocent process.

    FAR-2753: the record is an IDENTITY (pid + start time + data dir), so a pid
    that is alive and postgres-looking is still NOT the window's postmaster when
    its start time says the number was reused.
    """
    from farna.launcher import supervisor as supervisor_module

    _write_window_record(tmp_path, monkeypatch)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    # Same recorded start time: this really is the postmaster the window started.
    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.IDENTIFIED
    assert status.identified_pid == 4242

    # The pid was reused by a DIFFERENT postgres (started much later): alive and
    # postgres are not identity, and the record must not be acted on.
    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: 9_000.0)
    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.STALE
    assert status.identified_pid is None
    assert "start time" in (status.detail or "")


def _write_window_record(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pid: int = 4242,
    start_epoch: float = 1_000.0,
) -> Path:
    """Write the window record through the REAL writer, pinning the child's start time."""
    from farna.launcher import supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: start_epoch)
    return supervisor_module.write_restore_window_pidfile(data_dir, pid)


def test_a_genuine_window_record_matches_on_all_three_identity_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import supervisor as supervisor_module

    _write_window_record(tmp_path, monkeypatch)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.IDENTIFIED
    assert status.pid == 4242
    assert status.path == tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE


def test_a_legacy_bare_pid_record_is_unverifiable_and_names_its_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare pid cannot be an identity: report it, never act on it."""
    from farna.launcher import supervisor as supervisor_module

    record = tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE
    record.write_text("4242\n", encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid == 4242, "the operator still gets the pid the file names"
    assert status.path == record
    assert status.identified_pid is None
    assert "legacy bare pid" in (status.detail or "")


def test_a_truncated_record_is_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text('{"version": 1, "pid": 4242, "start_ep', encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.identified_pid is None
    assert "not a valid record" in (status.detail or "")


def test_a_record_without_a_data_dir_is_unverifiable_but_names_its_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A half-written record still gets a usable pid in the operator message."""
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text('{"version": 1, "pid": 4242, "start_epoch": 1000.0}', encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid == 4242
    assert "no data dir" in (status.detail or "")


def test_a_record_written_for_another_data_dir_is_not_acted_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A data dir copied to another machine keeps the ORIGINAL install's record."""
    from farna.launcher import supervisor as supervisor_module

    other = tmp_path / "another-install"
    other.mkdir()
    copied = _write_window_record(other, monkeypatch).read_text(encoding="ascii")
    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text(copied, encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.identified_pid is None
    assert "another-install" in (status.detail or "")


def test_an_empty_record_is_unverifiable(tmp_path: Path) -> None:
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text("", encoding="ascii")

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid is None


def test_a_non_object_record_is_unverifiable(tmp_path: Path) -> None:
    """Valid JSON that is not a record object cannot identify anything."""
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text("[1, 2, 3]\n", encoding="ascii")

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid is None
    assert "no record object" in (status.detail or "")


def test_a_record_from_an_unknown_format_version_is_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A newer/older on-disk format must be reported, never acted on."""
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text('{"version": 99, "pid": 4242}\n', encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert "format version" in (status.detail or "")


def test_a_record_without_a_usable_pid_is_unverifiable(tmp_path: Path) -> None:
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text('{"version": 1, "pid": 0, "start_epoch": 1000.0, "data_dir": "/x"}\n', encoding="ascii")

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid is None
    assert "no usable pid" in (status.detail or "")


def test_a_record_without_a_start_time_is_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pid without a start time is an identity with a hole in it."""
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text('{"version": 1, "pid": 4242, "data_dir": "/x"}\n', encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid == 4242
    assert "no process start time" in (status.detail or "")


def test_an_unreadable_record_is_unverifiable(tmp_path: Path) -> None:
    """A path that cannot be read (e.g. a directory) is reported, never acted on."""
    from farna.launcher import supervisor as supervisor_module

    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).mkdir()

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert "cannot be read" in (status.detail or "")


def test_an_unreadable_process_start_time_is_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that cannot read start times cannot prove the pid is the postmaster."""
    from farna.launcher import supervisor as supervisor_module

    _write_window_record(tmp_path, monkeypatch)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: None)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid == 4242
    assert "cannot read a process start time" in (status.detail or "")


def test_an_unreadable_executable_identity_is_unverifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that cannot read the executable cannot prove the process is postgres."""
    from farna.launcher import supervisor as supervisor_module

    _write_window_record(tmp_path, monkeypatch)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: None)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid == 4242
    assert "cannot read that process's executable" in (status.detail or "")


def test_a_pid_now_owned_by_a_non_postgres_is_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reused pid running a different program is debris, not this window's postmaster."""
    from farna.launcher import supervisor as supervisor_module

    _write_window_record(tmp_path, monkeypatch)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: False)

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.STALE
    assert status.identified_pid is None
    assert "different program" in (status.detail or "")


def test_reconcile_does_not_blame_an_unverifiable_record_on_a_live_postmaster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect's consequence: a bare pid that now belongs to an innocent
    postgres must NOT be reported as the restore window's leftover."""
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n/pgdata\n12345.0\n5432\n")
    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text("4242\n", encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_starttime_epoch", lambda _pid: 12345.0)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)

    with pytest.raises(LauncherError) as caught:
        reconcile_orphans(pgdata)

    message = str(caught.value)
    # The live postmaster.pid is refused either way, but the record is REPORTED
    # as unverifiable rather than presented as that cluster's postmaster.
    assert "live postgres" in message
    assert "cannot be verified" in message
    assert str(tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE) in message
    assert "4242" in message
    assert (pgdata / "postmaster.pid").exists()
    assert (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).exists(), "an unverifiable record is kept, not destroyed"


def test_reconcile_reports_an_unverifiable_record_and_keeps_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from farna.launcher import supervisor as supervisor_module

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    record = tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE
    record.write_text("4242\n", encoding="ascii")
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)

    with caplog.at_level(logging.WARNING, logger="farna.launcher.supervisor"):
        assert reconcile_orphans(pgdata) is not None

    assert "restore_window_record_unidentifiable" in caplog.text
    assert record.exists()


def test_reconcile_sweeps_sigkill_debris(tmp_path: Path) -> None:
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    debris = tmp_path / ".initdb-tmp-stale"
    debris.mkdir()
    pwfile = tmp_path / ".initdb-pwfile-stale"
    pwfile.write_text("leaked-password")
    action = reconcile_orphans(pgdata)
    assert action == "swept_debris"
    assert not debris.exists()
    assert not pwfile.exists()


def test_reconcile_missing_pgdata_is_noop(tmp_path: Path) -> None:
    assert reconcile_orphans(tmp_path / "missing") == "swept_debris"


def test_reconcile_sweeps_stale_redis_conf_files(tmp_path: Path) -> None:
    from farna.launcher.supervisor import REDIS_CONF_PREFIX

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    stale = tmp_path / f"{REDIS_CONF_PREFIX}abc123"
    stale.write_text("requirepass leaked", encoding="utf-8")
    assert reconcile_orphans(pgdata) == "swept_debris"
    assert not stale.exists()


def test_is_postgres_process_refuses_without_a_platform_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no identity backend the answer is UNKNOWABLE (None), never
    'not postgres' (that would let reconciliation delete a live pidfile)."""
    monkeypatch.setattr(sys, "platform", "win32")
    assert _is_postgres_process(os.getpid()) is None


# ---------------------------------------------------------------------------
# Runtime manifest + status + knobs
# ---------------------------------------------------------------------------


def test_record_runtime_persists_installed_bundle_pg_version(tmp_path: Path) -> None:
    """`_record_runtime_locked` must persist `installed_bundle_pg_version` into the
    runtime manifest's extra so doctor's downgrade/upgrade axis can fire (FAR-676
    review finding — the axis was never written in production)."""
    path = tmp_path / "runtime.json"
    supervisor = Supervisor(SupervisorKnobs(), runtime_path=path)
    supervisor._installed_bundle_pg_version = "16.4"
    supervisor._record_runtime_locked()
    written = path.read_text(encoding="utf-8")
    assert "installed_bundle_pg_version" in written
    assert "16.4" in written
    import json

    manifest = json.loads(written)
    assert not manifest["children"]
    assert manifest["extra"]["installed_bundle_pg_version"] == "16.4"


def test_record_runtime_degraded_preserves_extra(tmp_path: Path) -> None:
    """A later degraded write must not wipe the previously-persisted bundle version."""
    path = tmp_path / "runtime.json"
    supervisor = Supervisor(SupervisorKnobs(), runtime_path=path)
    supervisor._installed_bundle_pg_version = "16.4"
    supervisor._record_runtime_locked()
    supervisor._degrade_locked("boom")
    written = path.read_text(encoding="utf-8")
    manifest = json.loads(written)
    assert manifest["extra"]["degraded_reason"] == "boom"
    assert manifest["extra"]["installed_bundle_pg_version"] == "16.4"


def test_knobs_from_env_overrides_and_ignores_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_TICK_SECONDS", "0.5")
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_CRASH_CAP", "9")
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_CRASH_WINDOW_SECONDS", "not-a-number")
    knobs = knobs_from_env()
    assert knobs.tick_seconds == 0.5
    assert knobs.crash_cap == 9
    assert knobs.crash_window_seconds == 600.0


def test_knobs_from_env_rejects_nonfinite_and_out_of_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_TICK_SECONDS", "nan")
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_SHUTDOWN_GRACE_SECONDS", "1e999")
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_CRASH_CAP", "100000")
    monkeypatch.setenv("FARNA_CONTROL_LAUNCHER_RESTART_BACKOFF_INITIAL", "-3")
    knobs = knobs_from_env()
    assert knobs.tick_seconds == 1.0
    assert knobs.shutdown_grace_seconds == 10.0
    assert knobs.crash_cap == 5
    assert knobs.restart_backoff_initial == 1.0


def _write_bootstrapped_data_dir(tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = load_or_create(data_dir / "secrets.json")
    state = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)
    save_state(state, data_dir / "state.json", secrets.state_hmac_key)
    return data_dir


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass the Windows-refusal seams this module's tests exercise."""
    bypass_platform_seams(monkeypatch, "farna.launcher.secrets_file")


def test_collect_status_uninitialized_dir(tmp_path: Path) -> None:
    status = collect_status(tmp_path / "data")
    assert status["initialized"] is False
    assert not status["components"]


def test_collect_status_never_creates_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A status query is strictly read-only: no secrets file, no state file."""
    if sys.platform == "win32":
        monkeypatch.setattr(secrets_file_module, "assert_supported_platform", lambda: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    status = collect_status(data_dir)
    assert status["initialized"] is False
    assert not (data_dir / "secrets.json").exists()
    assert not (data_dir / "state.json").exists()


def test_collect_status_reports_unreadable_secrets(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "secrets.json").write_text("corrupt{", encoding="utf-8")
    status = collect_status(data_dir)
    assert status["initialized"] is False
    assert "secrets unavailable" in status["error"]


def test_collect_status_full_payload(tmp_path: Path) -> None:
    data_dir = _write_bootstrapped_data_dir(tmp_path)
    write_runtime_manifest(data_dir / "runtime.json", {"postgres": _dead_pid()})
    status = collect_status(data_dir)
    assert status["initialized"] is True
    assert status["postgres_port"] == 15432
    components = status["components"]
    assert components["postgres"]["alive"] is False
    assert components["redis"]["alive"] is False
    assert components["api"]["port"] == 18000
    assert components["api"]["alive"] is False


def test_shim_should_abandon_matrix() -> None:
    assert _shim_should_abandon(recorded_starttime=5, current_starttime=None)
    assert not _shim_should_abandon(recorded_starttime=5, current_starttime=5)
    assert _shim_should_abandon(recorded_starttime=5, current_starttime=6)


@requires_posix
def test_read_proc_starttime_for_self_is_positive() -> None:
    starttime = read_proc_starttime(os.getpid())
    assert starttime is not None
    assert isinstance(starttime, int)
    assert starttime > 0


def test_child_shim_argv_falls_back_without_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    argv = child_shim_argv(["redis-server", "--port", "1"])
    assert argv == ["redis-server", "--port", "1"]


def test_child_shim_argv_wraps_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """darwin carries a start-time identity (libproc), so the shim wraps.

    The real libproc calls are macOS-only; the seam is driven here with an
    injected backend so the dispatch is covered on every platform.
    """

    class _DarwinStub:
        def shim_starttime(self, _pid: int) -> int | None:
            return 987654

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(supervisor_module._PROCESS_BACKENDS, "darwin", _DarwinStub())
    argv = child_shim_argv(["redis-server", "--port", "1"], parent_pid=4242)
    assert argv[:4] == [sys.executable, "-B", "-m", "farna.launcher.supervisor"]
    assert argv[argv.index("--parent-pid") + 1] == "4242"
    assert argv[argv.index("--parent-starttime") + 1] == "987654"


@requires_posix
def test_child_shim_argv_wraps_on_linux() -> None:
    if sys.platform != "linux":
        pytest.skip("Linux-only shim mechanics")
    argv = child_shim_argv(["redis-server", "--port", "1"], parent_pid=os.getpid())
    assert argv[:4] == [sys.executable, "-B", "-m", "farna.launcher.supervisor"]


def _child_argv_pair(recorded: object = ...) -> list[str]:
    """Build a direct-call argv for child_shim_main pointing at this pytest."""
    if recorded is ...:
        from farna.launcher.supervisor import read_proc_starttime as _reader

        recorded = _reader(os.getpid())
    return [
        "modulo-child-shim",
        "--parent-pid",
        str(os.getpid()),
        "--parent-starttime",
        str(recorded),
        "--",
        sys.executable,
        "-c",
    ]


@pytest.fixture(autouse=True)
def _restore_shim_signal_handlers() -> Iterator[None]:
    """child_shim_main installs SIGTERM/SIGINT handlers in-process; undo them."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def test_child_shim_main_rejects_empty_child_argv(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A shim invocation with no child after -- logs and exits 2."""
    from farna.launcher.supervisor import child_shim_main

    with caplog.at_level(logging.ERROR, logger="farna.launcher.supervisor"):
        result = child_shim_main(["modulo-child-shim", "--parent-pid", "1", "--parent-starttime", "1", "--"])
    assert result == 2
    assert "shim.no_child_argv" in caplog.text


@requires_posix
def test_child_shim_main_propagates_child_exit_code() -> None:
    """A child's exit code is what the shim returns (crash bookkeeping truth)."""
    from farna.launcher.supervisor import child_shim_main

    argv = [*_child_argv_pair(), "raise SystemExit(3)"]
    assert child_shim_main(argv) == 3


@requires_posix
def test_child_shim_main_abandons_on_recorded_starttime_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed/missing STARTTIME kills the child and exits 2."""
    from farna.launcher.supervisor import child_shim_main

    argv = [*_child_argv_pair(100500), "import time; time.sleep(60)"]
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 200000)
    assert child_shim_main(argv) == 2


def test_child_shim_env_sets_pythonhome_from_interpreter_base_prefix() -> None:
    """FAR-2346: the bundled shim interpreter needs its stdlib root declared."""
    from farna.launcher.supervisor import _child_shim_env

    env = _child_shim_env({})

    assert env["PYTHONHOME"] == sys.base_prefix


def test_child_shim_env_overrides_a_foreign_pythonhome() -> None:
    """A caller-supplied PYTHONHOME is never forwarded to the shim."""
    from farna.launcher.supervisor import _child_shim_env

    env = _child_shim_env({"PYTHONHOME": "/foreign/python"})

    assert env["PYTHONHOME"] == sys.base_prefix
    assert env["PYTHONHOME"] != "/foreign/python"


def test_child_shim_env_keeps_the_relocated_bundle_pythonpath() -> None:
    from farna.launcher.supervisor import _child_shim_env, _child_shim_pythonpath

    env = _child_shim_env({"PATH": "/usr/bin", "PYTHONPATH": "/untrusted"})

    assert env["PYTHONPATH"] == _child_shim_pythonpath()
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(Path(supervisor_module.__file__).resolve().parents[2])
    assert "/untrusted" not in env["PYTHONPATH"]
    assert env["PATH"] == "/usr/bin"


def test_scrub_environment_still_strips_caller_pythonhome() -> None:
    """The startup scrub is unchanged: the caller's PYTHONHOME is removed."""
    from farna.launcher.env_safety import scrub_environment

    scrubbed = scrub_environment({"PYTHONHOME": "/foreign/python", "PATH": "/usr/bin"})

    assert "PYTHONHOME" not in scrubbed
    assert scrubbed["PATH"] == "/usr/bin"


def test_child_shim_main_passes_pythonhome_to_the_service_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SAQ/service child spawned by the shim inherits the computed PYTHONHOME."""
    captured: dict[str, object] = {}

    class _CompletedChild:
        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: list[str], **kwargs: object) -> _CompletedChild:
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return _CompletedChild()

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 1)
    shim_env = supervisor_module._child_shim_env({"PATH": os.environ.get("PATH", ""), "PYTHONHOME": "/foreign/python"})
    monkeypatch.setattr(supervisor_module.os, "environ", shim_env)

    result = supervisor_module.child_shim_main(
        [
            "farna-child-shim",
            "--parent-pid",
            str(os.getpid()),
            "--parent-starttime",
            "1",
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )

    assert result == 0
    child_env = captured["env"]
    assert isinstance(child_env, dict)
    assert child_env["PYTHONHOME"] == sys.base_prefix


# ---------------------------------------------------------------------------
# Real-process supervisor tests (Linux CI; skipped elsewhere)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="shim mechanics need /proc (Linux)")
def test_real_teardown_leaves_no_orphans() -> None:
    supervisor = Supervisor(SupervisorKnobs(shutdown_grace_seconds=2.0, pg_fast_shutdown_timeout=2.0))
    sleep_argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    supervisor.add(ChildSpec(name="sleeper", argv_builder=lambda: sleep_argv))
    supervisor.start(start_monitor=False)
    child = supervisor._children["sleeper"]
    shim = child.process
    assert shim is not None
    service_pids: list[int] = []
    for _ in range(100):
        service_pids = _children_of(shim.pid)
        if service_pids:
            break
        time.sleep(0.05)
    assert service_pids
    supervisor.shutdown()
    assert shim.poll() is not None
    for pid in service_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="shim mechanics need /proc (Linux)")
def test_shim_kills_service_when_parent_starttime_missing() -> None:
    shim_argv = child_shim_argv([sys.executable, "-c", "import time; time.sleep(60)"], parent_pid=os.getpid())
    index = shim_argv.index("--parent-starttime")
    shim_argv[index + 1] = "-1"  # never matches the live parent = PID-reuse signal
    # The shim's first watchdog tick fires immediately (next_watchdog=0), so
    # it must exit(2) long before the run timeout — a TimeoutExpired here IS
    # the failure signal for a broken watchdog.
    result = subprocess.run(shim_argv, timeout=30, capture_output=True, check=False)  # noqa: S603 — test driver
    assert result.returncode == 2


# ---------------------------------------------------------------------------
# Terminal degraded persistence (FAR-674)
# ---------------------------------------------------------------------------


class TailedProc(FakeProc):
    """FakeProc exposing a captured stderr tail (like _TailProcess)."""

    def __init__(self, *, exit_code: int = 7, tail: str | None = None) -> None:
        super().__init__(exit_code=exit_code)
        self._tail = tail

    def stderr_tail(self) -> str | None:
        return self._tail


def _trip_the_cap(harness: Harness, *, cap: int = 3) -> None:
    """Drive spawn/crash cycles until the crash cap trips."""
    for _ in range(cap):
        harness.clock.advance(0.02)
        harness.supervisor.tick()  # spawn
        harness.supervisor.tick()  # crash


def test_crash_cap_degrade_persists_a_record(tmp_path: Path) -> None:
    """Teardown still runs AND the degrade (reason + crash ring) is persisted."""
    degraded_path = tmp_path / "data" / "degraded.json"
    degraded_path.parent.mkdir(parents=True)
    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.003,
            crash_window_seconds=100.0,
            crash_cap=3,
        ),
        degraded_path=degraded_path,
        degraded_context=lambda: {"post_upgrade": True},
    )
    _trip_the_cap(harness)
    assert harness.supervisor.degraded_reason is not None
    assert len(harness.degraded) == 1
    persisted = json.loads(degraded_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 1
    assert "postgres" in persisted["reason"]
    assert persisted["post_upgrade"] is True
    crashes = persisted["crashes"]
    assert len(crashes) == 3
    assert all(crash["child"] == "postgres" and crash["exit_code"] == 7 for crash in crashes)


def test_crash_cap_degrade_without_a_path_skips_persistence(tmp_path: Path) -> None:
    """degraded_path=None (the pre-FAR-674 contract) writes nothing."""
    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.003,
            crash_window_seconds=100.0,
            crash_cap=2,
        )
    )
    _trip_the_cap(harness, cap=2)
    assert harness.supervisor.degraded_reason is not None
    assert not (tmp_path / "degraded.json").exists()


def test_stderr_tail_is_captured_in_the_crash_record(tmp_path: Path) -> None:
    """A crash record carries the child's captured stderr (the traceback)."""
    degraded_path = tmp_path / "data" / "degraded.json"
    degraded_path.parent.mkdir(parents=True)
    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.003,
            crash_window_seconds=100.0,
            crash_cap=2,
        ),
        degraded_path=degraded_path,
    )

    class TraceProc(TailedProc):
        def __init__(self) -> None:
            super().__init__(exit_code=7, tail="Traceback (most recent call last): boom")

    harness.supervisor._spawner = lambda argv, env: TraceProc()  # type: ignore[method-assign]
    _trip_the_cap(harness, cap=2)
    persisted = json.loads(degraded_path.read_text(encoding="utf-8"))
    assert all("Traceback" in crash["backtrace"] for crash in persisted["crashes"])


def test_crash_ring_is_bounded_to_the_policy_size(tmp_path: Path) -> None:
    """Only the last DEGRADED_BACKTRACE_RING records land in the record."""
    degraded_path = tmp_path / "data" / "degraded.json"
    degraded_path.parent.mkdir(parents=True)
    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.002,
            crash_window_seconds=10_000.0,
            crash_cap=1_000,
        ),
        degraded_path=degraded_path,
    )
    harness.supervisor.tick()  # spawn #1
    for _ in range(20):
        harness.clock.advance(0.02)
        harness.supervisor.tick()  # record crash
        harness.supervisor.tick()  # respawn (cap 1000 far away)
    assert len(harness.supervisor._crash_records) == policy_module.DEGRADED_BACKTRACE_RING
    harness.supervisor._degrade_locked("forced")
    persisted = json.loads(degraded_path.read_text(encoding="utf-8"))
    assert len(persisted["crashes"]) == policy_module.DEGRADED_BACKTRACE_RING


def test_supervisor_internal_exception_lands_in_the_ring(tmp_path: Path) -> None:
    """An argv-builder failure is a recorded supervisor-side crash (traceback)."""
    degraded_path = tmp_path / "data" / "degraded.json"
    degraded_path.parent.mkdir(parents=True)

    def exploding_argv() -> list[str]:
        raise RuntimeError("spawn mechanism broken")

    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.01,
            restart_backoff_max=0.02,
            crash_window_seconds=100.0,
            crash_cap=2,
        ),
        spec=ChildSpec(name="postgres", argv_builder=exploding_argv),
        degraded_path=degraded_path,
    )
    harness.supervisor.tick()  # argv_builder raised → ring record, no spawn
    assert not harness.spawned_argv
    harness.supervisor._degrade_locked("forced")
    persisted = json.loads(degraded_path.read_text(encoding="utf-8"))
    assert any(crash["backtrace"] and "spawn mechanism broken" in crash["backtrace"] for crash in persisted["crashes"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_degraded_record_is_written_0600(tmp_path: Path) -> None:
    degraded_path = tmp_path / "data" / "degraded.json"
    degraded_path.parent.mkdir(parents=True)
    harness = Harness(
        knobs=SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.003,
            crash_window_seconds=100.0,
            crash_cap=1,
        ),
        degraded_path=degraded_path,
    )
    harness.supervisor.tick()
    harness.clock.advance(0.02)
    harness.supervisor.tick()  # crash 1 == cap → degrade + persist
    mode = degraded_path.stat().st_mode & 0o777
    assert mode == 0o600


def test_degraded_record_readers_are_tolerant(tmp_path: Path) -> None:
    from farna.launcher.supervisor import (
        clear_degraded_record,
        read_degraded_record,
        write_degraded_record,
    )

    path = tmp_path / "degraded.json"
    assert read_degraded_record(path) is None  # missing = not degraded
    assert clear_degraded_record(path) is False  # nothing to clear
    write_degraded_record(path, {"schema_version": 1, "degraded_at": 1.0, "reason": "cap"})
    assert read_degraded_record(path) == {"schema_version": 1, "degraded_at": 1.0, "reason": "cap"}
    path.write_text("{corrupt", encoding="utf-8")
    assert read_degraded_record(path) is None  # torn file must never wedge boot
    path.write_text('{"schema_version": 1, "future_field": [1]}', encoding="utf-8")
    assert read_degraded_record(path) is None  # no reason -> not a degrade record
    assert clear_degraded_record(path) is True


def test_collect_status_surfaces_the_degraded_record(tmp_path: Path) -> None:
    from farna.launcher.supervisor import DEGRADED_FILENAME, write_degraded_record

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_degraded_record(
        data_dir / DEGRADED_FILENAME,
        {"schema_version": 1, "degraded_at": 5.0, "reason": "cap", "crashes": [{"child": "redis"}]},
    )
    status = collect_status(data_dir)
    assert status["degraded"]["reason"] == "cap"
    assert status["degraded"]["crashes"] == [{"child": "redis"}]


# ---------------------------------------------------------------------------
# Policy single-sourcing (FAR-674)
# ---------------------------------------------------------------------------


def test_supervisor_knob_defaults_are_the_policy_constants() -> None:
    """SupervisorKnobs must bind the policy constants, not restate copies."""
    defaults = SupervisorKnobs()
    assert defaults.tick_seconds == policy_module.TICK_SECONDS
    assert defaults.restart_backoff_initial == policy_module.RESTART_BACKOFF_INITIAL
    assert defaults.restart_backoff_max == policy_module.RESTART_BACKOFF_MAX
    assert defaults.crash_window_seconds == policy_module.CRASH_WINDOW_SECONDS
    assert defaults.crash_cap == policy_module.CRASH_CAP
    assert defaults.pg_fast_shutdown_timeout == policy_module.PG_FAST_SHUTDOWN_TIMEOUT
    assert defaults.shutdown_grace_seconds == policy_module.SHUTDOWN_GRACE_SECONDS
    assert defaults.health_check_timeout == policy_module.HEALTH_CHECK_TIMEOUT
    assert defaults.health_check_interval == policy_module.HEALTH_CHECK_INTERVAL


def test_policy_shell_constants_generation() -> None:
    generated = policy_module.format_shell_constants()
    assert f"SLIDING_WINDOW_S={int(policy_module.SLIDING_WINDOW_SECONDS)}" in generated
    assert f"SLIDING_CRASH_LIMIT={policy_module.SLIDING_CRASH_LIMIT}" in generated
    assert f"SLIDING_RESTART_SLEEP_S={int(policy_module.SLIDING_RESTART_SLEEP_SECONDS)}" in generated
    assert f"SUPERVISOR_CRASH_CAP={policy_module.CRASH_CAP}" in generated
    for line in generated.splitlines():
        stripped = line.strip()
        assert not stripped or stripped.startswith("#") or "=" in stripped


def test_entrypoint_sources_the_policy_constants() -> None:
    """The entrypoint consumes the generated constants (no inline magic left).

    Verifies the sourced values equal the Python constants by running the
    generator exactly as the entrypoint does, and greps the script for the
    wiring.
    """
    repo_root = Path(__file__).resolve().parents[4]
    entrypoint = repo_root / "deploy" / "fly" / "entrypoint.sh"
    assert entrypoint.exists(), f"entrypoint missing at {entrypoint}"
    text = entrypoint.read_text(encoding="utf-8")
    assert "SLIDING_WINDOW_S=300" not in text  # inline magic numbers removed
    assert "SLIDING_CRASH_LIMIT=5" not in text
    assert "farna.launcher.policy" in text
    assert "SLIDING_RESTART_SLEEP_S" in text

    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "farna.launcher.policy"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, "PYTHONPATH": str(repo_root / "backend" / "src")},
    )
    assert result.returncode == 0, result.stderr
    sourced: dict[str, str] = {}
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        sourced[key] = value
    assert int(sourced["SLIDING_WINDOW_S"]) == int(policy_module.SLIDING_WINDOW_SECONDS)
    assert int(sourced["SLIDING_CRASH_LIMIT"]) == policy_module.SLIDING_CRASH_LIMIT
    assert int(sourced["SLIDING_RESTART_SLEEP_S"]) == int(policy_module.SLIDING_RESTART_SLEEP_SECONDS)
    assert str(policy_module.CRASH_CAP) == sourced["SUPERVISOR_CRASH_CAP"]


def test_stop_waits_long_enough_for_a_slow_teardown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2581: a teardown slower than 10s is confirmed, not reported `stop.unconfirmed`."""
    import farna.launcher.supervisor as supervisor_module

    clock = {"now": 0.0}
    monkeypatch.setattr(supervisor_module.time, "monotonic", lambda: clock["now"])

    def advance(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr(supervisor_module.time, "sleep", advance)
    # The lock frees 45s after the signal; the holder process stays alive until then.
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: clock["now"] >= 45.0)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda _pid, _sig: None)

    assert supervisor_module.STOP_CONFIRM_TIMEOUT_SECONDS >= 60
    result = supervisor_module._await_lock_release(tmp_path / "lock", 4242, supervisor_module.STOP_CONFIRM_TIMEOUT_SECONDS)

    assert result == 0
    assert 45.0 <= clock["now"] < 46.0  # returned promptly once the lock freed


def test_request_stop_defaults_to_the_realistic_wait() -> None:
    import inspect

    import farna.launcher.supervisor as supervisor_module

    default = inspect.signature(supervisor_module.request_stop).parameters["timeout"].default
    assert default == supervisor_module.STOP_CONFIRM_TIMEOUT_SECONDS


def test_reconcile_keeps_a_live_restore_window_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A LIVE restore-window record is a handle on a process, not debris."""
    _write_window_record(tmp_path, monkeypatch)
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "_is_postgres_process", lambda _pid: True)
    cleared: list[Path] = []
    monkeypatch.setattr(supervisor_module, "clear_restore_window_pidfile", lambda data_dir: cleared.append(data_dir))

    assert supervisor_module.reconcile_orphans(pgdata) == "swept_debris"
    assert cleared == [], "a live window record must never be cleared as debris"
    assert (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).exists()


def test_a_blank_record_is_unverifiable_and_reads_no_pid(tmp_path: Path) -> None:
    (tmp_path / supervisor_module.RESTORE_WINDOW_PIDFILE).write_text("\n \n", encoding="ascii")

    status = supervisor_module.inspect_restore_window_postmaster(tmp_path)
    assert status.state is supervisor_module.RestoreWindowState.UNVERIFIABLE
    assert status.pid is None


def test_a_record_is_written_as_json_identity_not_a_bare_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The record carries the pid, its start time and the data dir it belongs to."""
    from farna.launcher import supervisor as supervisor_module

    path = _write_window_record(tmp_path, monkeypatch, pid=4242, start_epoch=1_234.5)

    payload = json.loads(path.read_text(encoding="ascii"))
    assert payload["version"] == supervisor_module.RESTORE_WINDOW_RECORD_VERSION
    assert payload["pid"] == 4242
    assert payload["start_epoch"] == 1_234.5
    assert payload["data_dir"] == os.path.normcase(str(tmp_path.resolve()))
