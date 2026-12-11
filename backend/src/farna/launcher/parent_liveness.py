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
``os.killpg``, each of which exists on Linux and macOS. The Linux-only
``PR_SET_PDEATHSIG`` backstop, armed from *inside* the child by
:func:`arm_parent_death_signal_or_exit`, covers a SIGKILL of the parent that
leaves no scheduled poll; it never replaces this watcher.

The parent-death signal is armed by each spawned entry point itself (the shim
arms against the supervisor, the service arms against the shim), never through
``preexec_fn`` at the spawn seam. ``preexec_fn`` is documented as unsafe in a
multi-threaded parent — the child can inherit a lock another thread holds and
deadlock before ``exec`` — and the supervisor spawns from its monitor thread,
so arming inside the child is the only race-safe placement.

Contract:

* :func:`parent_is_alive` answers exactly "is the expected parent still my
  parent and still signalable". A changed ``getppid()`` is parent death even
  when the PID is now signalable, because reparenting to init is precisely the
  failure this guards.
* :func:`watch_parent` never returns while the parent is alive; on death it
  logs why it is exiting (an opaque orphan exit is worse than a crash), kills
  the process group and returns a non-zero code. It only kills a group it can
  prove it owns (this process is the session leader); otherwise it logs and
  returns non-zero without a blind group signal.
* :func:`set_parent_death_signal` sets the kernel guard and never raises;
  :func:`arm_parent_death_signal_or_exit` is the entry-point wrapper that also
  exits immediately if the parent already died (reparented to init).
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import signal
import sys
import time
from collections.abc import Callable

__all__ = [
    "DEFAULT_POLL_SECONDS",
    "arm_parent_death_signal_or_exit",
    "parent_is_alive",
    "set_parent_death_signal",
    "terminate_own_process_group",
    "watch_parent",
]

#: ``PR_SET_PDEATHSIG`` prctl option number (Linux ``<sys/prctl.h>``).
PR_SET_PDEATHSIG = 1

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


def set_parent_death_signal(signal_number: int = int(signal.SIGKILL)) -> bool:
    """Set ``PR_SET_PDEATHSIG`` on the current process (Linux only; never raises).

    The kernel backstop for a SIGKILLed parent: the kernel signals this process
    the moment its parent dies, with no scheduled poll to miss. It is Linux-only
    — every other platform has no such facility (macOS relies on
    :func:`watch_parent` alone) — and a missing ``libc.so.6`` or ``prctl``
    symbol reports False so the caller falls back to the watcher rather than
    failing startup. Returning False is never an error at a call site: it means
    "the kernel guard was not available", which the portable watcher covers.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        result = libc.prctl(PR_SET_PDEATHSIG, signal_number)
    except (OSError, AttributeError):
        return False
    return int(result) == 0


def arm_parent_death_signal_or_exit(signal_number: int = int(signal.SIGKILL)) -> bool:
    """Arm the parent-death signal from inside a child we spawned ourselves.

    Call as one of a spawned entry point's first actions: the shim arms itself
    against the supervisor, the service arms itself against the shim. This is
    race-safe in the way that matters — at this instant the parent is still the
    process that spawned us, and if it already died then ``getppid()`` is 1,
    the signal will never fire, so exit immediately with a non-zero code rather
    than run on as an orphan.

    Returns True when the signal was armed (Linux); False elsewhere, where
    :func:`watch_parent` is the only guard. A False return is not a failure.
    """
    armed = set_parent_death_signal(signal_number)
    if armed and os.getppid() == 1:
        os._exit(PARENT_GONE_EXIT_CODE)
    return armed


def terminate_own_process_group(*, signal_number: int = signal.SIGKILL) -> bool:
    """SIGKILL this process's group (service + descendants), if we own it.

    A group signal is only safe when the group is private to this child, which
    is true exactly when the process is its own session leader — the shape the
    supervisor's spawner gives a shim (``start_new_session=True``). If it is
    not the session leader, the group may be shared with an unrelated process
    (a test runner, a shell), so signalling it is refused: the caller logs and
    exits non-zero instead of destroying someone else's group.

    SIGKILL is deliberate: the supervisor is already gone, so there is nobody
    left to coordinate a graceful drain, and the bound on an orphan's lifetime
    is contractual. Returns True when the group was signalled.
    """
    if not hasattr(os, "getsid"):
        return False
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
