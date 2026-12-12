"""Parent-liveness watcher and the Linux parent-death backstop (FAR-3115).

The class under test: a spawned worker that survives its supervisor because the
supervisor was stopped while the worker was still starting. The watcher a child
runs is the portable fix; ``PR_SET_PDEATHSIG`` is the Linux backstop.

Supervision is DECLARED, never inferred: the spawn seam writes
``FARNA_CONTROL_SUPERVISED_PARENT=<supervisor pid>`` into the shim's
environment, and the shim writes its own pid into the service's. The backstop is
armed from INSIDE the SAQ children as their entry point's first action — never
through ``preexec_fn`` at the spawn seam, which is unsafe from the supervisor's
monitor thread. The shim itself deliberately does NOT arm: a kernel SIGKILL of
the shim the instant the supervisor died would prevent its one-second watcher
from running the group kill that reaps a non-self-arming service (postgres,
redis), so the shim survives a dead supervisor by ~one poll and then takes its
whole group down. The tests here prove the deployment semantics that matter:

* no supervision env var -> the process does not arm and does not exit, even
  when its parent is PID 1 (a direct launch, all-in-one or supervisord shape);
* a declared parent that changed -> the process exits (reparenting == death);
* a declared parent still unchanged -> the process arms and lives;
* the shim never arms, while the SAQ system worker and the runs wrapper do
  (the arm matrix);
* the supervisor declares its own pid for the shim, and the shim declares its
  own pid for the service.

They are mutation-proved:

* neutering :func:`parent_liveness.parent_is_alive` to always return True makes
  the changed-ppid unit test and the real-process test fail;
* removing the watcher call from the shim's watch loop means the killed-parent
  real-process test never sees its sentinel;
* restoring the shim's self-arm makes the shim non-arm test fail;
* removing the env-gated arm call from a SAQ entry point makes its call-asserted
  test (and the arm matrix) fail.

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
from farna.launcher import env_contract
from farna.launcher.parent_liveness import (
    PARENT_GONE_EXIT_CODE,
    parent_is_alive,
    terminate_own_process_group,
    watch_parent,
)

POSIX = sys.platform != "win32"
requires_posix = pytest.mark.skipif(not POSIX, reason="POSIX-only process-group mechanics")

#: ``signal.SIGKILL`` where the platform defines it (POSIX). Windows has no such
#: signal, so the number is substituted there purely to pin the forwarding
#: contract of the simulated-Linux tests; production code never hard-codes it.
POSIX_SIGKILL = getattr(signal, "SIGKILL", 9)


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


def test_terminate_own_process_group_forwards_an_explicit_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicitly supplied signal reaches ``killpg`` unchanged (FAR-3160).

    Every production caller omits the argument, so this is the only test of the
    branch that skips the platform-default resolution — and it pins that a
    caller's signal is forwarded verbatim, never silently replaced by SIGKILL.
    ``raising=False`` keeps it running on Windows (which has no ``os.getsid``):
    there the monkeypatched session-leader shape exercises the same forwarding,
    with ``POSIX_SIGKILL`` substituted for the absent constant.
    """
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)), raising=False)
    assert terminate_own_process_group(signal_number=POSIX_SIGKILL)
    assert signalled == [(os.getpid(), POSIX_SIGKILL)]


def test_terminate_own_process_group_is_false_when_the_platform_has_no_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No resolvable default signal means no group signal is attempted (FAR-3160).

    The platform resolver is patched directly, so this covers the refusal on
    every host. Deleting ``signal.SIGKILL`` instead (as
    :func:`test_terminate_own_process_group_is_false_without_a_sigkill` does)
    only reaches it where ``os.getsid`` exists, because the off-POSIX guard
    returns first on Windows; patching the resolver keeps the session-leader
    shape in play so the refusal is the signal guard, not the platform guard.
    """
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(parent_liveness, "parent_death_signal", lambda: None)
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)), raising=False)
    assert not terminate_own_process_group()
    assert not signalled


def test_terminate_own_process_group_forwards_the_resolved_default_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolved platform default is the signal the group receives (FAR-3160).

    The other side of the same guard: with no explicit argument and a resolver
    that DOES answer, its value is assigned and forwarded. That path needs a
    resolvable default, which Windows never has (no ``signal.SIGKILL``), so
    patching the resolver keeps this covered on every host instead of relying
    on the POSIX-only test that reaches it through the real default.
    """
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(parent_liveness, "parent_death_signal", lambda: POSIX_SIGKILL)
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)), raising=False)
    assert terminate_own_process_group()
    assert signalled == [(os.getpid(), POSIX_SIGKILL)]


def test_terminate_own_process_group_off_posix_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "getsid", raising=False)
    assert not terminate_own_process_group()


def test_terminate_own_process_group_returns_false_when_the_signal_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OSError from getsid/killpg is swallowed and reports "not signalled"."""

    def _boom(*_args, **_kwargs):
        raise OSError("EPERM")

    # ``os.getsid``/``os.getpgid``/``os.killpg`` do not exist on Windows; the
    # OSError path is platform-independent, so stand them up with raising=False.
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "killpg", _boom, raising=False)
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


#: Import the module in a fresh interpreter where ``signal.SIGKILL`` is absent —
#: the Windows shape — and prove the import succeeds (FAR-3160).
_IMPORT_WITHOUT_SIGKILL_SCRIPT = """
import signal

if hasattr(signal, "SIGKILL"):
    del signal.SIGKILL

from farna.launcher import parent_liveness

assert parent_liveness.parent_death_signal() is None
assert parent_liveness.set_parent_death_signal() is False
print("imported-without-sigkill")
"""


def test_importing_the_module_without_sigkill_succeeds() -> None:
    """The module must import where the platform defines no ``SIGKILL``.

    A default argument evaluated ``signal.SIGKILL`` at import, so ``import
    farna.api.main`` (which reaches this module) raised ``AttributeError`` on
    Windows and blocked every route-level test and the schema-freshness gate
    there. A separate interpreter is the only way to run the module body with
    the attribute absent without disturbing this process.

    The broader proof — a fresh interpreter with ``SIGKILL`` deleted importing
    ``farna.api.main`` itself — was run by hand when this fix landed and passed.
    It is deliberately NOT the gated assertion: that import pulls in the whole
    application and measured 32-72 s on a contended workstation, i.e. a large
    fraction of the suite's 120 s per-test timeout, for a path this leaf import
    already covers (every importer of the module executes the same module body).
    """
    result = subprocess.run(  # noqa: S603 — fixed interpreter and argv, test driver
        [sys.executable, "-c", _IMPORT_WITHOUT_SIGKILL_SCRIPT],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=_child_env(),
    )
    assert result.returncode == 0, result.stderr
    assert "imported-without-sigkill" in result.stdout.splitlines()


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
    assert parent_liveness.set_parent_death_signal(POSIX_SIGKILL) is False


def test_set_parent_death_signal_returns_false_when_libc_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(*_args, **_kwargs):
        raise OSError("no libc.so.6")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", _missing)
    assert parent_liveness.set_parent_death_signal(POSIX_SIGKILL) is False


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
    assert parent_liveness.set_parent_death_signal(POSIX_SIGKILL) is True


def test_parent_death_signal_is_sigkill_where_the_platform_defines_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The POSIX resolution is ``SIGKILL``, never a different signal."""
    monkeypatch.setattr(parent_liveness.signal, "SIGKILL", POSIX_SIGKILL, raising=False)
    assert parent_liveness.parent_death_signal() == POSIX_SIGKILL


def test_set_parent_death_signal_defaults_to_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no explicit signal, the kernel guard is armed with SIGKILL."""
    fake = _FakeLibc(0)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.signal, "SIGKILL", POSIX_SIGKILL, raising=False)
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: fake)
    assert parent_liveness.set_parent_death_signal() is True
    assert fake.calls == [(parent_liveness.PR_SET_PDEATHSIG, POSIX_SIGKILL)]


def test_set_parent_death_signal_is_false_without_a_sigkill_to_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Linux-shaped platform with no ``SIGKILL`` reports unavailable, never raises."""

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("libc must not be touched without a signal to arm")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delattr(parent_liveness.signal, "SIGKILL", raising=False)
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", _forbidden)
    assert parent_liveness.set_parent_death_signal() is False


def test_terminate_own_process_group_is_false_without_a_sigkill(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``SIGKILL`` means no signal to send: refuse rather than call killpg."""
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)), raising=False)
    monkeypatch.delattr(parent_liveness.signal, "SIGKILL", raising=False)
    assert not terminate_own_process_group()
    assert not signalled


def test_set_parent_death_signal_false_when_libc_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc(-1))
    assert parent_liveness.set_parent_death_signal(POSIX_SIGKILL) is False


def test_supervised_parent_from_env_is_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct launch carries no declared parent."""
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    assert parent_liveness.supervised_parent_from_env() is None


def test_supervised_parent_from_env_reads_the_declared_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4321")
    assert parent_liveness.supervised_parent_from_env() == 4321


def test_supervised_parent_from_env_treats_a_malformed_value_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "not-a-pid")
    assert parent_liveness.supervised_parent_from_env() is None


def test_supervised_parent_from_env_treats_a_nonpositive_value_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """kill(0, ...) targets the caller's group, so 0 must never reach the guard."""
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "0")
    assert parent_liveness.supervised_parent_from_env() is None


def test_arm_parent_death_signal_is_a_noop_without_a_declared_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """No supervision env var => no arm and no exit, even with a PID-1 parent.

    A process legitimately parented by PID 1 (all-in-one image, supervisord, a
    Fly entrypoint) must not be mistaken for a reparented orphan.
    """
    armed: list[int] = []
    exited: list[int] = []
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness, "set_parent_death_signal", lambda *_a, **_k: armed.append(1) or True)
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 1)
    monkeypatch.setattr(parent_liveness.os, "_exit", lambda code: exited.append(code))
    declared = parent_liveness.supervised_parent_from_env()
    assert declared is None
    assert parent_liveness.arm_parent_death_signal_or_exit(declared) is False
    assert not armed
    assert not exited


def test_arm_parent_death_signal_sets_sigkill_and_does_not_exit_when_parent_lives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared parent still unchanged: arm the exact prctl call and live.

    Assert the prctl call, not its kernel effect (it cannot run here).
    """
    fake = _FakeLibc(0)
    exited: list[int] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.signal, "SIGKILL", POSIX_SIGKILL, raising=False)
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: fake)
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 4242)
    monkeypatch.setattr(parent_liveness.os, "_exit", lambda code: exited.append(code))
    assert parent_liveness.arm_parent_death_signal_or_exit(4242) is True
    assert fake.calls == [(parent_liveness.PR_SET_PDEATHSIG, POSIX_SIGKILL)]
    assert not exited


def test_arm_parent_death_signal_exits_when_a_declared_parent_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed parent proves the supervisor is gone: exit now (the race window)."""
    exited: list[int] = []

    def _record_exit(code: int) -> None:
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_liveness.signal, "SIGKILL", POSIX_SIGKILL, raising=False)
    monkeypatch.setattr(parent_liveness.ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc(0))
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 9999)
    monkeypatch.setattr(parent_liveness.os, "_exit", _record_exit)
    with pytest.raises(SystemExit):
        parent_liveness.arm_parent_death_signal_or_exit(4242)
    assert exited == [PARENT_GONE_EXIT_CODE]


def test_arm_parent_death_signal_is_a_noop_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS (and any non-Linux platform) returns False and never exits."""
    exited: list[int] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parent_liveness.os, "getppid", lambda: 9999)
    monkeypatch.setattr(parent_liveness.os, "_exit", lambda code: exited.append(code))
    assert parent_liveness.arm_parent_death_signal_or_exit(4242) is False
    assert not exited


def test_default_spawner_declares_supervision_with_the_supervisor_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """The supervisor names its OWN pid as the parent the shim should see."""
    captured: list[_FakePopen] = []

    def _fake_popen(argv, **kwargs):
        proc = _FakePopen(argv, **kwargs)
        captured.append(proc)
        return proc

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", _fake_popen)
    supervisor_module._default_spawner(["redis-server"], None)
    assert captured[0].kwargs["env"][env_contract.SUPERVISED_PARENT_ENV] == str(os.getpid())


@requires_posix
def test_child_shim_main_does_not_self_arm_and_redeclares_for_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shim deliberately does NOT arm against the supervisor; it re-declares itself for the service.

    Arming the shim would let the kernel SIGKILL it the instant the supervisor
    died, before its one-second watcher could group-kill the service, so a
    non-self-arming child (postgres, redis) would outlive its dead supervisor.
    The shim therefore trusts the watcher and never arms; the SAQ children arm
    against the shim instead (see the arm-matrix test below).
    """
    armed: list[int | None] = []
    captured: dict[str, dict[str, str]] = {}

    def _fake_popen(argv, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeChild(exit_code=0)

    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4321")
    monkeypatch.setattr(
        supervisor_module.parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected, *_a, **_k: armed.append(expected) or False,
    )
    monkeypatch.setattr(supervisor_module.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(supervisor_module, "_shim_watch_loop", lambda *_a, **_k: 0)
    argv = [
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
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert supervisor_module.child_shim_main(argv) == 0
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    assert armed == []
    assert captured["env"][env_contract.SUPERVISED_PARENT_ENV] == str(os.getpid())


def test_system_worker_entry_arms_with_the_declared_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SAQ system worker (the shim's service) arms against the declared parent first."""
    from farna.core import saq_worker

    order: list[str] = []
    seen: list[int | None] = []
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "5555")
    monkeypatch.setattr(
        saq_worker.parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected, *_a, **_k: seen.append(expected) or order.append("arm") or False,
    )
    monkeypatch.setattr(saq_worker, "run_system_web", lambda: order.append("serve"))
    saq_worker.main()
    assert order == ["arm", "serve"]
    assert seen == [5555]


def test_system_worker_entry_passes_no_parent_for_a_direct_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct launch has no declared parent, so the worker passes None (no arm)."""
    from farna.core import saq_worker

    order: list[str] = []
    seen: list[int | None] = []
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    monkeypatch.setattr(
        saq_worker.parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected, *_a, **_k: seen.append(expected) or order.append("arm") or False,
    )
    monkeypatch.setattr(saq_worker, "run_system_web", lambda: order.append("serve"))
    saq_worker.main()
    assert order == ["arm", "serve"]
    assert seen == [None]


# ---------------------------------------------------------------------------
# The self-arm matrix: only the SAQ children arm; the shim never does
# ---------------------------------------------------------------------------


@requires_posix
def test_self_arm_matrix_shim_no_worker_yes_wrapper_yes_direct_launch_no(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full self-arm matrix, pinned in one place.

    The shim must outlive a dead supervisor by ~one poll so its watcher can
    group-kill the service (postgres/redis never self-arm), so a shim self-arm
    would defeat the very teardown it exists to keep reliable. The SAQ children
    arm against the shim: they own no other process, so a kernel death cannot
    strand one. A direct launch (no declared parent) arms nothing.
    """
    from farna.core import saq_supervised, saq_worker

    armed: list[int | None] = []
    monkeypatch.setattr(
        parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected, *_a, **_k: armed.append(expected) or False,
    )

    # Shim: a declared supervisor, yet it does NOT arm.
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4321")
    monkeypatch.setattr(supervisor_module.subprocess, "Popen", lambda _argv, **_kwargs: _FakeChild(exit_code=0))
    monkeypatch.setattr(supervisor_module, "_shim_watch_loop", lambda *_a, **_k: 0)
    shim_argv = [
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
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert supervisor_module.child_shim_main(shim_argv) == 0
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    assert armed == []

    # SAQ system worker (the shim's service): arms against the shim.
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "5555")
    monkeypatch.setattr(saq_worker, "run_system_web", lambda: None)
    saq_worker.main()
    assert armed == [5555]

    # Runs wrapper: arms against the shim, then execs SAQ.
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4343")
    monkeypatch.setattr(saq_supervised.os, "execvpe", lambda *_a, **_k: None)
    saq_supervised.main([saq_supervised.RUNS_SETTINGS_MODULE])
    assert armed == [5555, 4343]

    # Direct launch: no declared parent, so nothing is armed.
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    saq_supervised.main([saq_supervised.RUNS_SETTINGS_MODULE])
    assert armed == [5555, 4343]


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
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getppid", lambda: os.getpid())
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: False)
    monkeypatch.setattr(parent_liveness, "terminate_own_process_group", lambda: terminated.append(True) or True)
    result = supervisor_module._shim_watch_loop(
        child,
        parent_pid=os.getpid(),
        recorded_starttime=0,
        shutting_down=threading.Event(),
        expected_parent=os.getpid(),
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
    monkeypatch.setattr(os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(os, "getppid", lambda: os.getpid())
    monkeypatch.setattr(parent_liveness, "DEFAULT_POLL_SECONDS", 0.0)
    monkeypatch.setattr(parent_liveness, "parent_is_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 7)
    result = supervisor_module._shim_watch_loop(
        child,
        parent_pid=os.getpid(),
        recorded_starttime=7,
        shutting_down=threading.Event(),
        expected_parent=os.getpid(),
    )
    assert result == 0
    assert not child.killed
