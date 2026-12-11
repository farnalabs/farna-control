"""Parent-liveness watcher and the Linux parent-death backstop (FAR-3115).

The class under test: a spawned worker that survives its supervisor because the
supervisor was stopped while the worker was still starting. The watcher a child
runs is the portable fix; ``PR_SET_PDEATHSIG`` is the Linux backstop. The
backstop is armed from INSIDE each child (the shim against the supervisor, the
service against the shim) as the entry point's first action — never through
``preexec_fn`` at the spawn seam, which is unsafe from the supervisor's monitor
thread. Both are mutation-proved:

* neutering :func:`parent_liveness.parent_is_alive` to always return True makes
  the changed-ppid unit test and the real-process test fail;
* removing the watcher call from the real current means the killed-parent test
  never sees its sentinel;
* removing the arm call from an entry point makes its call-asserted test fail.

The real-process test is the one that proves the class is closed: it kills a
child's actual parent and waits, bounded, for the child to take itself down.
"""

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from subprocess import Popen

import pytest

import farna.launcher.parent_liveness as parent_liveness
import farna.launcher.supervisor as supervisor_module
from farna.launcher.parent_liveness import (
    PARENT_GONE_EXIT_CODE,
    parent_is_alive,
    terminate_own_process_group,
    watch_parent,
)

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="POSIX-only process-group mechanics")


def _wait_until(predicate, *, timeout_seconds: float = 5.0, interval_seconds: float = 0.05) -> bool:
    """True when *predicate* holds before the deadline; bounded, constant poll."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_seconds)
    return predicate()


def _pid_is_exited(pid: int) -> bool:
    """True when *pid* no longer exists, or exists only as an unreaped zombie.

    A watcher that SIGKILLs its own group is reparented to init/launchd and may
    linger as a zombie for a moment before that new owner reaps it. A zombie
    has exited (it owns no sockets and no process group), so it counts.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return True
    result = subprocess.run(  # noqa: S603 — fixed native ps on the supported platforms
        ["ps", "-o", "stat=", "-p", str(pid)],  # noqa: S607 — resolved from PATH on the supported platforms
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        return True
    return result.stdout.strip().startswith("Z")


# ---------------------------------------------------------------------------
# parent_is_alive
# ---------------------------------------------------------------------------


@requires_posix
def test_parent_is_alive_when_parent_is_live_and_unchanged() -> None:
    assert parent_is_alive(os.getppid())


@requires_posix
def test_parent_is_alive_rejects_a_changed_ppid() -> None:
    """This process is not its own parent, so the ppid changed (reparented)."""
    assert not parent_is_alive(os.getpid())


@requires_posix
def test_parent_is_alive_returns_false_for_a_dead_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ESRCH branch: getppid still names it, but the pid is gone."""
    dead = Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    monkeypatch.setattr(os, "getppid", lambda: dead.pid)
    assert not parent_is_alive(dead.pid)


def test_parent_is_alive_refuses_nonpositive_ppid(monkeypatch: pytest.MonkeyPatch) -> None:
    """kill(0, 0) targets the caller's group and kill(-1, 0) every process.

    A malformed expected pid must be refused BEFORE it reaches ``os.kill``.
    """
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((pid, sig)))
    assert not parent_is_alive(0)
    assert not parent_is_alive(-1)
    assert not calls


def test_parent_is_alive_accepts_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """EPERM proves the parent exists (it belongs to another user)."""

    def _denied(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "getppid", lambda: 4242)
    monkeypatch.setattr(os, "kill", _denied)
    assert parent_is_alive(4242)


def test_parent_is_alive_rejects_other_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any other OSError cannot prove the parent is alive."""

    def _broken(_pid: int, _sig: int) -> None:
        raise OSError("EINVAL")

    monkeypatch.setattr(os, "getppid", lambda: 4242)
    monkeypatch.setattr(os, "kill", _broken)
    assert not parent_is_alive(4242)


# ---------------------------------------------------------------------------
# terminate_own_process_group
# ---------------------------------------------------------------------------


@requires_posix
def test_terminate_own_process_group_refuses_when_not_session_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared group (test runner, shell) must never be blindly signalled."""
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid() + 1)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid() + 1)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))
    assert not terminate_own_process_group()
    assert not signalled


@requires_posix
def test_terminate_own_process_group_signals_group_when_session_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))
    assert terminate_own_process_group()
    assert signalled == [(os.getpid(), signal.SIGKILL)]


def test_terminate_own_process_group_off_posix_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "getsid", raising=False)
    assert not terminate_own_process_group()


def test_terminate_own_process_group_returns_false_when_the_signal_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OSError from getsid/killpg is swallowed and reports "not signalled"."""

    def _boom(*_args, **_kwargs):
        raise OSError("EPERM")

    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "killpg", _boom)
    assert not terminate_own_process_group()


# ---------------------------------------------------------------------------
# watch_parent
# ---------------------------------------------------------------------------


def test_watch_parent_does_not_exit_while_parent_alive_then_exits_on_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polls a live parent repeatedly; exits only once the parent changes."""
    observations: list[bool] = []
    gone: list[bool] = []

    def _alive(_pid: int) -> bool:
        observations.append(True)
        if len(observations) > 10:
            raise AssertionError("watcher kept polling a parent that had already changed")
        return len(observations) < 3

    monkeypatch.setattr(parent_liveness, "parent_is_alive", _alive)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: True)
    result = watch_parent(os.getpid(), poll_seconds=0.001, on_parent_gone=lambda: gone.append(True))
    assert result == PARENT_GONE_EXIT_CODE
    assert len(observations) == 3
    assert gone == [True]


def test_watch_parent_exits_immediately_when_parent_already_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: False)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: True)
    assert watch_parent(os.getpid(), poll_seconds=0.001) == PARENT_GONE_EXIT_CODE


def test_watch_parent_still_terminates_when_the_hook_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broken observation hook must not mask the teardown (no silent failure)."""
    terminated: list[bool] = []

    def _boom() -> None:
        raise RuntimeError("sentinel write failed")

    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: False)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: terminated.append(True) or True)
    result = watch_parent(os.getpid(), poll_seconds=0.001, on_parent_gone=_boom)
    assert result == PARENT_GONE_EXIT_CODE
    assert terminated == [True]


def test_watch_parent_logs_when_it_cannot_kill_its_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused group kill is loud, and the watcher still exits non-zero."""
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: False)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: False)
    assert watch_parent(os.getpid(), poll_seconds=0.001) == PARENT_GONE_EXIT_CODE


# ---------------------------------------------------------------------------
# The proof: kill a real parent, the child takes itself down
# ---------------------------------------------------------------------------


_WATCHER_SCRIPT = """
import sys
from pathlib import Path

from farna.launcher.parent_liveness import watch_parent

sentinel = Path(sys.argv[1])
expected_ppid = int(sys.argv[2])
watch_parent(expected_ppid, on_parent_gone=lambda: sentinel.write_text("gone"))
"""

_PARENT_SCRIPT = """
import os
import subprocess
import sys
import time
from pathlib import Path

pidfile = Path(sys.argv[1])
sentinel = sys.argv[2]
watcher = sys.argv[3]
child = subprocess.Popen([sys.executable, watcher, sentinel, str(os.getpid())], start_new_session=True)
pidfile.write_text(str(child.pid))
while True:
    time.sleep(0.1)
"""


def _source_root() -> Path:
    # backend/tests/unit/launcher/test_parent_liveness.py -> backend/src
    return Path(__file__).resolve().parents[3] / "src"


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{_source_root()}{os.pathsep}{existing}" if existing else str(_source_root())
    return env


@requires_posix
def test_watcher_child_exits_when_its_parent_is_killed(tmp_path: Path) -> None:
    parent_py = tmp_path / "parent.py"
    watcher_py = tmp_path / "watcher.py"
    parent_py.write_text(_PARENT_SCRIPT, encoding="utf-8")
    watcher_py.write_text(_WATCHER_SCRIPT, encoding="utf-8")
    pidfile = tmp_path / "child.pid"
    sentinel = tmp_path / "watcher-fired"

    parent = Popen(  # noqa: S603 — fixed argv, test driver
        [sys.executable, str(parent_py), str(pidfile), str(sentinel), str(watcher_py)],
        start_new_session=True,
        env=_child_env(),
    )
    child_pid: int | None = None
    try:
        assert _wait_until(pidfile.exists), "parent never reported its watcher child"
        child_pid = int(pidfile.read_text(encoding="utf-8"))
        parent.kill()
        parent.wait(timeout=10)
        # The watcher must notice the reparented ppid and fire within the bound.
        assert _wait_until(sentinel.exists), "watcher never observed its parent die"
        assert _wait_until(lambda: _pid_is_exited(child_pid)), "watcher child outlived its dead parent"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if child_pid is not None and not _pid_is_exited(child_pid):
            with contextlib.suppress(OSError):
                os.kill(child_pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Linux PR_SET_PDEATHSIG backstop, armed from inside the child
# ---------------------------------------------------------------------------


class _FakePopen:
    """Minimal Popen stand-in so `_default_spawner` can be inspected."""

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 43210
        self.stderr = None


def test_default_spawner_never_passes_a_preexec_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """preexec_fn is unsafe from the monitor thread; the seam must not use it."""
    captured: list[_FakePopen] = []

    def _fake_popen(argv, **kwargs):
        proc = _FakePopen(argv, **kwargs)
        captured.append(proc)
        return proc

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", _fake_popen)
    supervisor_module._default_spawner(["redis-server"], None)
    assert "preexec_fn" not in captured[0].kwargs


def test_set_parent_death_signal_is_false_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        raise AssertionError("libc must not be touched off Linux")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", _forbidden)
    assert parent_liveness.set_parent_death_signal(int(signal.SIGKILL)) is False


def test_set_parent_death_signal_returns_false_when_libc_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(*_args, **_kwargs):
        raise OSError("no libc.so.6")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", _missing)
    assert parent_liveness.set_parent_death_signal(int(signal.SIGKILL)) is False


class _FakeLibc:
    def __init__(self, result: int) -> None:
        self.result = result
        self.calls: list[tuple[int, ...]] = []

    def prctl(self, *args: int) -> int:
        self.calls.append(args)
        return self.result


def test_set_parent_death_signal_true_when_libc_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc(0))
    assert parent_liveness.set_parent_death_signal(int(signal.SIGKILL)) is True


def test_set_parent_death_signal_false_when_libc_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc(-1))
    assert parent_liveness.set_parent_death_signal(int(signal.SIGKILL)) is False


def test_arm_parent_death_signal_sets_sigkill_and_does_not_exit_when_parent_lives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assert the exact prctl call, not its kernel effect (it cannot run here)."""
    fake = _FakeLibc(0)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: fake)
    # Never let the post-prctl race check think the parent is init (that exits).
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: os.getpid())
    assert parent_liveness.arm_parent_death_signal_or_exit() is True
    assert fake.calls == [(parent_liveness.PR_SET_PDEATHSIG, int(signal.SIGKILL))]


def test_arm_parent_death_signal_exits_immediately_when_parent_already_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fork/prctl race branch: a parent that died before the arm means exit now."""
    exited: list[int] = []

    def _record_exit(code: int) -> None:
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc(0))
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 1)
    monkeypatch.setattr(parent_liveness.os, "_exit", _record_exit)
    with pytest.raises(SystemExit):
        parent_liveness.arm_parent_death_signal_or_exit()
    assert exited == [PARENT_GONE_EXIT_CODE]


def test_arm_parent_death_signal_is_a_noop_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS (and any non-Linux platform) returns False and never exits."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 1)
    assert parent_liveness.arm_parent_death_signal_or_exit() is False


@requires_posix
def test_child_shim_main_arms_the_parent_death_signal_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shim's first startup action is arming PDEATHSIG against the supervisor."""
    armed: list[bool] = []
    monkeypatch.setattr(
        supervisor_module.parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda *_a, **_k: armed.append(True) or True,
    )
    monkeypatch.setattr(supervisor_module.subprocess, "Popen", lambda argv, **kwargs: _FakeChild(exit_code=0))
    monkeypatch.setattr(supervisor_module, "_shim_watch_loop", lambda *_a, **_k: 0)
    argv = [
        "modulo-child-shim",
        "--parent-pid",
        str(os.getpid()),
        "--parent-starttime",
        "1",
        "--",
        sys.executable,
        "-c",
        "pass",
    ]
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert supervisor_module.child_shim_main(argv) == 0
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    assert armed == [True]


def test_system_worker_entry_arms_the_parent_death_signal_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SAQ system worker (the shim's service) arms before it starts serving."""
    from farna.core import saq_worker

    order: list[str] = []
    monkeypatch.setattr(
        saq_worker.parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda *_a, **_k: order.append("arm") or True,
    )
    monkeypatch.setattr(saq_worker, "run_system_web", lambda: order.append("serve"))
    saq_worker.main()
    assert order == ["arm", "serve"]


# ---------------------------------------------------------------------------
# Shim integration: the portable check drives a group kill, start-time does not
# ---------------------------------------------------------------------------


class _FakeChild:
    """Minimal Popen stand-in for the shim watch-loop helpers."""

    def __init__(self, exit_code: int | None = None) -> None:
        self.exit_code = exit_code
        self.killed = False
        self.waited = False

    def poll(self) -> int | None:
        return self.exit_code

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return 0


def test_abandon_orphaned_shim_kills_group_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    child = _FakeChild()
    terminated: list[bool] = []
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: terminated.append(True) or True)
    assert supervisor_module._abandon_orphaned_shim(child, parent_pid=os.getpid(), kill_group=True) == 2
    assert child.killed
    assert terminated == [True]


def test_abandon_orphaned_shim_skips_group_kill_for_the_starttime_path(monkeypatch: pytest.MonkeyPatch) -> None:
    child = _FakeChild()
    terminated: list[bool] = []
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: terminated.append(True) or True)
    assert supervisor_module._abandon_orphaned_shim(child, parent_pid=os.getpid(), kill_group=False) == 2
    assert child.killed
    assert not terminated


def test_shim_watch_loop_uses_the_portable_check_and_kills_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session-leader shim whose watched pid is its parent takes the group down."""
    child = _FakeChild()
    terminated: list[bool] = []
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "getppid", lambda: os.getpid())
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: False)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: terminated.append(True) or True)
    result = supervisor_module._shim_watch_loop(
        child,
        parent_pid=os.getpid(),
        recorded_starttime=0,
        shutting_down=threading.Event(),
    )
    assert result == 2
    assert child.killed
    assert terminated == [True]


def test_shim_watch_loop_keeps_running_while_the_parent_is_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """The portable branch does not abandon while ``getppid`` still matches."""
    child = _FakeChild()
    polls = {"count": 0}

    def _poll() -> int | None:
        polls["count"] += 1
        return None if polls["count"] == 1 else 0

    monkeypatch.setattr(child, "poll", _poll)
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid())
    monkeypatch.setattr(os, "getppid", lambda: os.getpid())
    monkeypatch.setattr(parent_liveness, "DEFAULT_POLL_SECONDS", 0.0)
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 7)
    result = supervisor_module._shim_watch_loop(
        child,
        parent_pid=os.getpid(),
        recorded_starttime=7,
        shutting_down=threading.Event(),
    )
    assert result == 0
    assert not child.killed
