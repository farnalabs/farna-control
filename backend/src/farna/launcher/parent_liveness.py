"""Parent-liveness watcher a spawned child runs (FAR-3115).

The supervisor starts every child through a shim in its own session
(``start_new_session=True``). The shim's start-time watchdog is PID-reuse safe,
but it only samples the parent's identity every couple of seconds and it
depends on a platform backend (``/proc`` or libproc). When the supervisor is
stopped while a worker is only just starting, the worker can miss every
teardown path that would reap it — the runtime-manifest snapshot was taken
before it appeared, and the data-dir lock is free the moment the supervisor
dies — and then bind its health port after a "successful" stop.

This module closes that class from the child side. A child that owns a service
:func:`watch_parent` polls its expected parent at about one second; the moment
the parent is gone (or has been replaced) it terminates its own process group,
service included, and exits non-zero. It is deliberately tiny and portable: the
only primitives are ``os.getppid``, ``os.kill(pid, 0)``, ``os.getsid`` and
``os.killpg``, each of which exists on Linux and macOS.

Supervision is DECLARED, never guessed. The process that spawns a child writes
``FARNA_CONTROL_SUPERVISED_PARENT=<its own pid>`` into the child's environment
(:attr:`farna.launcher.env_contract.SUPERVISED_PARENT_ENV`); the supervisor does
this for the shim, and the shim does it for its service. A child with no such
variable is a DIRECT launch: it never arms the kernel guard, never runs the
watcher and never exits. That matters because a process legitimately parented by
PID 1 (an all-in-one image, supervisord, a Fly entrypoint) is indistinguishable
from a reparented orphan, so ``getppid() == 1`` is never read as death on its
own — only a change away from the DECLARED parent is.

The Linux-only ``PR_SET_PDEATHSIG`` backstop is armed from *inside* a child by
:func:`arm_parent_death_signal_or_exit` only when a parent is declared, and it
covers a SIGKILL of the parent that leaves no scheduled poll; it never replaces
the watcher. It is armed by each spawned entry point itself, never through
``preexec_fn`` at the spawn seam: ``preexec_fn`` is documented as unsafe in a
multi-threaded parent — the child can inherit a lock another thread holds and
deadlock before ``exec`` — and the supervisor spawns from its monitor thread, so
arming inside the child is the only race-safe placement, and it stays out.

The shim is deliberately the one process that does NOT arm it. Arming the shim
against the supervisor would let the kernel SIGKILL the shim the instant the
supervisor died, before its one-second poll could run, so the portable group
kill that reaches a non-self-arming service (postgres, redis) would never fire
and the service would survive its dead supervisor. The kernel guard therefore
lives only in the SAQ workers, each armed against the shim that spawned it
(:mod:`farna.core.saq_worker` and :mod:`farna.core.saq_supervised`), whose death
by kernel signal cannot strand another process. External binaries (postgres,
redis) are not Python entry points and never arm it: while the shim lives, its
watcher's group kill reaps them. If the shim is itself SIGKILLed so its watcher
never runs, they fall back to the supervisor's FAR-3069 teardown (descendant
capture + identity-checked SIGKILL) and boot-time orphan reconciliation — a
deliberate, documented residual.

Contract:

* :func:`parent_is_alive` answers exactly "is the expected parent still my
  parent and still signalable". A changed ``getppid()`` is parent death even
  when the PID is now signalable, because reparenting to init is precisely the
  failure this guards.
* :func:`supervised_parent_from_env` reads the declared parent pid, or None for
  a direct launch; a malformed or non-positive value is treated as absent and
  logged, never guessed.
* :func:`watch_parent` never returns while the parent is alive; on death it
  logs why it is exiting (an opaque orphan exit is worse than a crash), kills
  the process group and returns a non-zero code. It only kills a group it can
  prove it owns (this process is the session leader); otherwise it logs and
  returns non-zero without a blind group signal.
* :func:`set_parent_death_signal` sets the kernel guard and never raises;
  :func:`arm_parent_death_signal_or_exit` is the entry-point wrapper that is a
  no-op without a declared parent and exits only when ``getppid()`` has moved
  away from it. Both default their signal to ``SIGKILL``, resolved at CALL
  time: Windows has no ``signal.SIGKILL``, so importing this module must not
  touch it (FAR-3160).
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping

from farna.launcher import env_contract

__all__ = [
    "DEFAULT_POLL_SECONDS",
    "DEFAULT_SIGNAL_NUMBER",
    "arm_parent_death_signal_or_exit",
    "parent_death_signal",
    "parent_is_alive",
    "set_parent_death_signal",
    "supervised_parent_from_env",
    "terminate_own_process_group",
    "watch_parent",
]

#: ``PR_SET_PDEATHSIG`` prctl option number (Linux ``<sys/prctl.h>``).
PR_SET_PDEATHSIG = 1

#: The signal used to arm the kernel parent-death guard and to SIGKILL a child's
#: private process group. It is a module CONSTANT, not ``signal.SIGKILL`` evaluated
#: in a default argument, because Windows has no ``signal.SIGKILL``: FAR-3115 wrote
#: ``signal.SIGKILL`` into three default-argument expressions, which Python
#: evaluates at import, so ``farna.launcher.parent_liveness`` (and every module
#: importing it — ``farna.api.main``, ``farna.core.saq_worker``,
#: ``farna.launcher.supervisor``) failed to import on Windows. ``9`` is ``SIGKILL``
#: on every supported POSIX platform (Linux and macOS). On Windows this value is
#: NEVER sent: every Windows code path below returns False before it can reach
#: ``prctl`` or ``killpg`` (see each function's docstring), so no parent-death
#: protection is claimed where none exists.
DEFAULT_SIGNAL_NUMBER = 9

_log = logging.getLogger(__name__)

#: Poll cadence for the parent check. One second keeps an orphan's total
#: lifetime inside the ~2 s contract of a stop that kills the supervisor while
#: staying cheap (a getppid + kill(0) pair per second, no I/O).
DEFAULT_POLL_SECONDS = 1.0

#: Exit status of a child whose parent vanished. Non-zero so a supervising
#: ancestor (or a test) never mistakes an abandoned child for a clean exit.
PARENT_GONE_EXIT_CODE = 2


def parent_is_alive(expected_ppid: int) -> bool:
    """True while *expected_ppid* is still this process's live parent.

    Two conditions must both hold:

    1. ``os.getppid() == expected_ppid`` — a changed parent means the expected
       parent died and this process was reparented (normally to init / PID 1),
       which is exactly the orphan case. It is NOT enough that some process
       now answers to the old PID.
    2. ``os.kill(expected_ppid, 0)`` does not raise ``ESRCH`` — the parent is
       still addressable. ``EPERM`` means it exists but belongs to another
       user, which still proves liveness.

    ``expected_ppid <= 0`` is refused as "not alive" before it can reach
    ``kill``: ``os.kill(0, 0)`` signals the caller's whole process group and
    ``os.kill(-1, 0)`` every signalable process, so a malformed expected pid
    must never be passed through.
    """
    if expected_ppid <= 0:
        return False
    if os.getppid() != expected_ppid:
        return False
    try:
        os.kill(expected_ppid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def parent_death_signal() -> int | None:
    """The signal a parent death delivers, or None where the platform has none.

    ``SIGKILL`` on every platform that defines it. Resolved at CALL time and
    never as a default argument: Windows has no ``signal.SIGKILL``, and a
    default argument is evaluated once at import, so it made importing this
    module (and therefore ``farna.api.main``) raise ``AttributeError`` there
    (FAR-3160). ``None`` means the platform offers neither the kernel guard nor
    a group kill, so the callers report "not available" rather than raising.
    """
    resolved = getattr(signal, "SIGKILL", None)
    return resolved if isinstance(resolved, int) else None


def set_parent_death_signal(signal_number: int | None = None) -> bool:
    """Set ``PR_SET_PDEATHSIG`` on the current process (Linux only; never raises).

    The kernel backstop for a SIGKILLed parent: the kernel signals this process
    the moment its parent dies, with no scheduled poll to miss. It is Linux-only
    — every other platform has no such facility (macOS relies on
    :func:`watch_parent` alone) — and a missing ``libc.so.6`` or ``prctl``
    symbol reports False so the caller falls back to the watcher rather than
    failing startup. Returning False is never an error at a call site: it means
    "the kernel guard was not available", which the portable watcher covers.

    ``signal_number`` defaults to :func:`parent_death_signal` (``SIGKILL``);
    a platform without it returns False before any libc call.

    Windows (and macOS) semantics are explicit: this returns False immediately
    WITHOUT touching libc, because the kernel facility does not exist there. It is
    a documented no-op, not a silent success — callers see False and understand the
    guard is not armed.
    """
    if not sys.platform.startswith("linux"):
        return False
    if signal_number is None:
        resolved = parent_death_signal()
        if resolved is None:
            return False
        signal_number = resolved
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        result = libc.prctl(PR_SET_PDEATHSIG, signal_number)
    except (OSError, AttributeError):
        return False
    return int(result) == 0


def supervised_parent_from_env(environ: Mapping[str, str] | None = None) -> int | None:
    """Read the supervisor-declared expected parent pid, or None when unset.

    A process is supervised only when its supervisor DECLARED it, by writing
    ``FARNA_CONTROL_SUPERVISED_PARENT=<supervisor pid>`` into the child's
    environment at the spawn seam (:attr:`~farna.launcher.env_contract.SUPERVISED_PARENT_ENV`).
    A direct launch carries no such variable and is left untouched: it never
    arms and never watches. A malformed or non-positive value is treated as
    absent (and logged) rather than guessed — a bad value must never arm a
    guard against the wrong pid.
    """
    source = os.environ if environ is None else environ
    raw = env_contract.read_env(source, env_contract.SUPERVISED_PARENT_ENV)
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        _log.warning("launcher.parent_liveness.supervised_parent_malformed value=%r — treating as unsupervised", raw)
        return None
    if value <= 0:
        _log.warning("launcher.parent_liveness.supervised_parent_nonpositive value=%r — treating as unsupervised", raw)
        return None
    return value


def arm_parent_death_signal_or_exit(expected_parent: int | None, signal_number: int | None = None) -> bool:
    """Arm the parent-death signal for a child the supervisor explicitly spawned.

    Supervision is DECLARED, never inferred. The supervisor writes
    :attr:`~farna.launcher.env_contract.SUPERVISED_PARENT_ENV` (its own pid)
    into the shim's environment, and the shim writes its own pid into the
    service's, so each child knows the exact parent it should see; callers pass
    :func:`supervised_parent_from_env` here.

    ``expected_parent is None`` means a direct launch with no declared
    supervisor: this is a NO-OP — the process does not arm and never exits. A
    bare ``getppid() == 1`` is not treated as death, because a process
    legitimately parented by PID 1 is indistinguishable from a reparented
    orphan.

    When a parent IS declared, arm ``PR_SET_PDEATHSIG`` on Linux (a no-op
    elsewhere) and then exit non-zero only if ``os.getppid() != expected_parent``:
    a changed parent proves the supervisor is gone, closing the fork/prctl race.
    Returns whether the kernel guard was armed (Linux); False is never an error
    a caller should branch on, because :func:`watch_parent` is the portable
    guard.

    Windows (and macOS) semantics are explicit: :func:`set_parent_death_signal`
    returns False there, so this arms nothing, never exits, and returns False. It
    is a documented no-op — the process is NOT claimed to have parent-death
    protection on a platform that does not provide it.
    """
    if expected_parent is None:
        return False
    armed = set_parent_death_signal(signal_number)
    if armed and os.getppid() != expected_parent:
        os._exit(PARENT_GONE_EXIT_CODE)
    return armed


def terminate_own_process_group(*, signal_number: int | None = None) -> bool:
    """SIGKILL this process's group (service + descendants), if we own it.

    A group signal is only safe when the group is private to this child, which
    is true exactly when the process is its own session leader — the shape the
    supervisor's spawner gives a shim (``start_new_session=True``). If it is
    not the session leader, the group may be shared with an unrelated process
    (a test runner, a shell), so signalling it is refused: the caller logs and
    exits non-zero instead of destroying someone else's group.

    SIGKILL is deliberate: the supervisor is already gone, so there is nobody
    left to coordinate a graceful drain, and the bound on an orphan's lifetime
    is contractual. Returns True when the group was signalled. ``signal_number``
    defaults to :func:`parent_death_signal` (``SIGKILL``); a platform without it
    returns False rather than passing an unavailable signal to ``killpg``.

    Windows semantics are explicit: ``os.getsid``/``os.killpg`` do not exist
    there, so this returns False (not signalled) WITHOUT reaching ``killpg``. It
    is a documented refusal, not a silent "terminated" claim.
    """
    if not hasattr(os, "getsid"):
        return False
    if signal_number is None:
        resolved = parent_death_signal()
        if resolved is None:
            return False
        signal_number = resolved
    with contextlib.suppress(OSError):
        if os.getsid(0) != os.getpid():
            return False
        os.killpg(os.getpgid(0), signal_number)
        return True
    return False


def watch_parent(
    expected_ppid: int,
    *,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    on_parent_gone: Callable[[], None] | None = None,
    exit_code: int = PARENT_GONE_EXIT_CODE,
) -> int:
    """Block while the parent lives; when it vanishes, tear down and return.

    A child with nothing else to do (the standalone long-lived case) runs this
    as its main loop. A child that already runs a supervision loop shares the
    cheap :func:`parent_is_alive` predicate instead of a thread.

    ``on_parent_gone`` runs once, after the loss is detected and before the
    process group is signalled; the real-process test uses it to record that
    the watcher fired. It is not allowed to mask the teardown: a raising hook
    is logged and termination still happens. When the parent is gone at the
    first poll the function returns promptly; it never waits on the dead pid.
    """
    while True:
        if parent_is_alive(expected_ppid):
            time.sleep(poll_seconds)
            continue
        _log.warning(
            "launcher.parent_liveness.parent_gone expected_ppid=%s actual_ppid=%s — terminating process group and exiting %s",
            expected_ppid,
            os.getppid(),
            exit_code,
        )
        if on_parent_gone is not None:
            try:
                on_parent_gone()
            except Exception:
                _log.exception("launcher.parent_liveness.on_parent_gone_failed expected_ppid=%s", expected_ppid)
        if not terminate_own_process_group():
            _log.error("launcher.parent_liveness.group_kill_refused expected_ppid=%s — not the session leader", expected_ppid)
        return exit_code
