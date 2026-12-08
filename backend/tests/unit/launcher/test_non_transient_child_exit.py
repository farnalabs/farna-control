"""FAR-3069: a non-transient child fault is terminal for the child, not degrading.

The regression this pins: the SAQ system worker could not bind its health port
(127.0.0.1:8081) because the previous stop had left a listener behind. The bind
error was retried like any crash, so five attempts tripped the terminal degraded
state: ``status`` reported every component down, ``degraded.json`` was written,
and a plain restart refused until an operator ran ``start --clear-degraded``.

A bind collision is not transient, so the worker now exits with
``policy.NON_TRANSIENT_CHILD_EXIT_CODE`` and the supervisor must:

* never respawn that child for the launcher's lifetime,
* never feed it into the crash window (so the cap cannot trip),
* never persist ``degraded.json`` (the next start retries it),
* surface the cause in the runtime manifest / ``status``.

The degradation safety net itself is NOT removed: a genuinely transient crash
loop must still trip the cap, which the last test here pins.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

import pytest

from farna.launcher import policy
from farna.launcher.secrets_file import load_or_create
from farna.launcher.state import LauncherState, save_state
from farna.launcher.supervisor import (
    ChildSpec,
    Supervisor,
    SupervisorKnobs,
    collect_status,
    read_degraded_record,
    read_non_transient_child_failures,
    read_runtime_manifest,
    write_runtime_manifest,
)
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class ExitProc:
    """A child that exits immediately with a fixed code and stderr tail."""

    _next_pid = 700_000

    def __init__(self, exit_code: int, tail: str | None = None) -> None:
        ExitProc._next_pid += 1
        self.pid = ExitProc._next_pid
        self._exit_code = exit_code
        self._tail = tail

    def poll(self) -> int:
        return self._exit_code

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return self._exit_code

    def stderr_tail(self) -> str | None:
        return self._tail


class Harness:
    """Supervisor with a manual clock and an exit-code-controlled spawner."""

    def __init__(self, tmp_path: Path, exit_code: int, *, cap: int = 3, tail: str | None = None) -> None:
        self.clock = FakeClock()
        self.spawned: list[ExitProc] = []
        self.crashes: list[tuple[str, int]] = []
        self.degraded: list[str] = []
        self.exit_code = exit_code
        self.tail = tail
        self.degraded_path = tmp_path / "data" / "degraded.json"
        self.degraded_path.parent.mkdir(parents=True, exist_ok=True)
        self.supervisor = Supervisor(
            SupervisorKnobs(restart_backoff_initial=0.01, restart_backoff_max=0.02, crash_window_seconds=10.0, crash_cap=cap),
            spawner=self._spawn,
            clock=self.clock,
            sleep=lambda _seconds: None,
            crash_hook=self._crash,
            on_degraded=self._degraded,
            runtime_path=tmp_path / "data" / "runtime.json",
            degraded_path=self.degraded_path,
            wall_clock=lambda: 1_720_000_000.0,
        )
        self.supervisor.add(ChildSpec(name="saq-system", argv_builder=lambda: ["saq-system"]))

    def _spawn(self, argv: list[str], env: dict[str, str] | None) -> ExitProc:
        proc = ExitProc(self.exit_code, self.tail)
        self.spawned.append(proc)
        return proc

    def _crash(self, name: str, code: int) -> None:
        self.crashes.append((name, code))

    def _degraded(self, reason: str) -> None:
        self.degraded.append(reason)


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    bypass_platform_seams(monkeypatch, "farna.launcher.secrets_file")


def test_non_transient_exit_is_terminal_for_the_child_and_never_degrades(tmp_path: Path) -> None:
    """Exit 76: no respawn, no crash budget, no degraded.json — but recorded."""
    tail = "health port 127.0.0.1:8081 is held by PID 4242 (orphan-worker)\n"
    harness = Harness(tmp_path, policy.NON_TRANSIENT_CHILD_EXIT_CODE, tail=tail)

    harness.supervisor.tick()  # spawn #1
    harness.supervisor.tick()  # exits with the non-transient code
    for _ in range(5):
        harness.clock.advance(1.0)
        harness.supervisor.tick()

    assert len(harness.spawned) == 1
    assert not harness.crashes
    assert not harness.degraded
    assert harness.supervisor.degraded_reason is None
    assert read_degraded_record(harness.degraded_path) is None
    failures = read_non_transient_child_failures(tmp_path / "data" / "runtime.json")
    assert failures["saq-system"]["exit_code"] == policy.NON_TRANSIENT_CHILD_EXIT_CODE
    assert "PID 4242" in failures["saq-system"]["detail"]


def test_non_transient_manifest_excludes_the_child_pid(tmp_path: Path) -> None:
    """The stopped child is no longer reported as a supervised pid."""
    harness = Harness(tmp_path, policy.NON_TRANSIENT_CHILD_EXIT_CODE)
    harness.supervisor.tick()
    harness.supervisor.tick()

    assert not read_runtime_manifest(tmp_path / "data" / "runtime.json")


def test_transient_crashes_still_trip_the_crash_cap(tmp_path: Path) -> None:
    """The degradation safety net is untouched: a crash loop still degrades."""
    harness = Harness(tmp_path, 7, cap=3)

    for _ in range(3):
        harness.clock.advance(0.02)
        harness.supervisor.tick()  # spawn
        harness.supervisor.tick()  # crash

    assert harness.supervisor.degraded_reason is not None
    assert len(harness.degraded) == 1
    assert len(harness.crashes) == 3
    assert read_degraded_record(harness.degraded_path) is not None


def test_status_names_the_non_transient_failure_and_its_remediation(tmp_path: Path) -> None:
    """`farna-control status` carries the cause, not the generic restart hint."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = load_or_create(data_dir / "secrets.json")
    save_state(LauncherState(postgres_port=15432, redis_port=16379, api_port=18000), data_dir / "state.json", secrets.state_hmac_key)
    write_runtime_manifest(
        data_dir / "runtime.json",
        {"postgres": 424_242},
        extra={
            "non_transient_child_failures": {
                "saq-system": {"exit_code": policy.NON_TRANSIENT_CHILD_EXIT_CODE, "detail": "held by PID 4242"},
            }
        },
    )

    status = collect_status(data_dir)

    assert status["child_failures"]["saq-system"]["exit_code"] == policy.NON_TRANSIENT_CHILD_EXIT_CODE
    remediation = status["components"]["saq-system"]["remediation"]
    assert "retrying cannot clear" in remediation
    assert "held by PID 4242" in remediation
    assert status["components"]["saq-system"]["alive"] is False


def test_a_malformed_failure_record_is_ignored(tmp_path: Path) -> None:
    """A corrupt manifest entry never breaks `status` (read-only, tolerant)."""
    path = tmp_path / "runtime.json"
    path.write_text('{"children": {}, "extra": {"non_transient_child_failures": "nonsense"}}', encoding="utf-8")

    assert not read_non_transient_child_failures(path)


def test_child_queue_field_defaults_to_no_terminal_failure() -> None:
    """A freshly registered child has no recorded terminal failure."""
    supervisor = Supervisor(SupervisorKnobs(), spawner=lambda _argv, _env: ExitProc(7), clock=FakeClock(), sleep=lambda _s: None)
    supervisor.add(ChildSpec(name="saq-runs", argv_builder=lambda: ["saq-runs"]))

    child = supervisor._children["saq-runs"]
    assert child.terminal_failure is None
    assert isinstance(child.crash_times, deque)
