"""In-app supervisor + data-dir lock (ADR 031 Decisions 5).

The supervisor owns the bundled Postgres/Redis AND the SAQ worker children —
all as child processes of the launcher process. The OS service manager (P1b)
owns only the launcher's own restart, never a child's.

Contracts locked by tests (``tests/unit/launcher/test_supervisor.py``):

* **Exclusive data-dir lock**: the launcher holds an OS-advisory
  ``flock`` on the ``<datadir>.lock`` sibling file for its WHOLE lifetime.
  The kernel releases it on process death, so a SIGKILLed launcher can never
  wedge the data dir. A concurrent start refuses and names the holder's
  PID + mode; the holder's platform start-time identity is recorded at
  acquire so ``request_stop`` can verify it before signalling (a recycled
  PID is never SIGTERMed) and a clean release truncates the holder record.
  POSIX-only: Windows carries the TODO(P3) Job-Object seam and refuses
  loudly.
* **Restart backoff + sliding-window crash cap**: a crashed/unhealthy child
  is restarted with exponential backoff (initial → max); crash timestamps
  land in a sliding window and reaching the cap (default 5 crashes within
  10 minutes — the cap trips ON the Nth crash, ``>=``) trips the terminal
  degraded state: ordered teardown, nonzero exit, and the ``farna-control status``
  /launcher-log repair hint. A CLEAN exit (code 0) is not a crash: it does
  not feed the window (the window is cleared — a service that ran long
  enough to exit cleanly proves its crashes were transient), the crash
  hook is not called, and the child is still respawned. Counters arm at
  spawn; deferred children (SAQ behind migration-head readiness) cannot
  crash before their start condition is met because they are not spawned
  until it is.
* **Child shim owns death**: every supervised child ON LINUX OR macOS runs
  under a shim process (``python -m farna.launcher.supervisor child-shim``)
  that polls the launcher's start-time identity at most every 2 seconds —
  PID-reuse safe — and kills the child when the parent is gone. The identity
  comes from ``/proc/<ppid>/stat`` STARTTIME (field 22) on Linux and from
  libproc's ``proc_pidinfo(PROC_PIDTBSDINFO)`` start time on macOS (one
  platform seam, :func:`_process_backend`). On top of that the shim checks the
  portable ``getppid()``/``kill(0)`` liveness every second
  (:mod:`farna.launcher.parent_liveness`), so reparenting is noticed even
  before the next start-time sample — the fix for a worker whose supervisor
  was stopped mid-start (FAR-3115). Supervision is DECLARED, never inferred:
  the spawn seam writes ``FARNA_CONTROL_SUPERVISED_PARENT`` (the supervisor
  pid) into the shim's environment, and the shim writes its own pid into the
  service's, so each child knows the exact parent it should see and a bare
  ``getppid() == 1`` is never read as death. A direct launch carries no such
  variable and is untouched (no arm, no watcher, no exit). The shim deliberately
  does NOT arm ``PR_SET_PDEATHSIG`` against the supervisor: the kernel would
  SIGKILL the shim the instant the supervisor died, before its one-second poll
  could run, so the portable group kill that reaches a non-self-arming service
  (postgres, redis) would never fire and the service would outlive its dead
  supervisor. The shim therefore survives a dead supervisor by ~one poll, then
  its watcher takes down its private group (service included) and exits. Only
  the SAQ workers arm the kernel guard, each against the shim that spawned it
  (never via ``preexec_fn`` at the spawn seam, which is unsafe from the monitor
  thread), and their death cannot strand another process. When the shim is
  itself SIGKILLed, the non-self-arming postgres/redis fall back to the FAR-3069
  teardown reaper and boot-time orphan reconciliation — a documented residual.
  A platform
  (or a backend that cannot read the launcher's identity) passes the argv
  through UNWRAPPED, because a wrapped shim would kill its child on the
  first watchdog tick; on Linux that sentinel is preserved exactly
  (TODO(P3) Windows Job Objects).
* **Probe tri-state + startup deadline**: a probe answers healthy,
  unhealthy, or PROBE-UNAVAILABLE (the probe TOOL itself is broken — e.g.
  the binary is missing). PROBE-UNAVAILABLE never terminates a child: the
  healthy flag is left untouched and the failure is logged once per child
  until a real outcome arrives. A child that never becomes healthy is not
  re-probed forever: ``spawn_time + health_check_timeout`` is the startup
  deadline — past it the child is terminated and its exit feeds the normal
  crash/backoff path. Children WITHOUT a probe (the SAQ workers) get the
  same deadline as a liveness contract: surviving the window without dying
  marks them healthy (their death remains the crash signal).
* **Ordered teardown on every exit path**: SAQ children → Postgres
  (fast shutdown via SIGINT to the process group, then smart SIGTERM, then
  SIGKILL) → Redis. Ctrl-C exits 0 with all children reaped. On Windows the
  per-child signal is ``CTRL_BREAK_EVENT`` to the child's group and the
  kill-on-close Job Object is the orphan-free backstop.
* **Teardown reaps the SERVICE, not only its shim (FAR-3069)**: the shim
  process is the supervisor's direct child, but it is not the process that
  serves anything. A service that outlives the shim's grace clock (a long SAQ
  drain) used to be orphaned the moment the shim was SIGKILLed, because macOS
  has no PDEATHSIG and only Linux does. The SAQ system worker then kept
  listening on its health port after a "clean" stop, so the next start
  collided with it. Teardown now captures the shim's process descendants
  BEFORE signalling and SIGKILLs any that outlive it, identity-checked by
  start time; a survivor is logged as ``supervisor.teardown_orphan_survived``.
* **A stop reports stopped only when the children are GONE (FAR-3069)**:
  :func:`request_stop` snapshots the runtime manifest's child identities
  before signalling the launcher and, after the launcher releases the data-dir
  lock, escalates SIGTERM→SIGKILL on any recorded child still alive and waits
  for it. A survivor makes the command exit 1 with a stderr message naming
  the process, instead of printing "Farna Control stopped" over an orphan.
* **A non-transient child fault is terminal for that child, never degrading
  (FAR-3069)**: a child that exits with ``policy.NON_TRANSIENT_CHILD_EXIT_CODE``
  hit a fault retrying cannot fix (today: the SAQ system worker's health port
  is held by another process). It is recorded, never respawned for the
  launcher's lifetime, never fed into the crash window, and NOT persisted as
  terminal degraded — the next start retries it, so a bind collision cannot
  convert into ``--clear-degraded`` state. Every other nonzero exit keeps the
  crash cap behaviour unchanged.
* **Boot-time orphan reconciliation**: a stale ``postmaster.pid`` is removed
  ONLY when provably not a live postgres (dead PID, PID reuse, or a
  STARTTIME mismatch); a live postgres holding it is a hard refusal.
  SIGKILL debris (initdb temp dirs + plaintext pwfiles) is swept via the
  slice-1 sweep.
* **FARNA_CONTROL_TEST_PAUSE_AT seam**: same deterministic pattern as slice 1 — a
  registered gate name pauses the supervisor right before the cap-trip
  teardown; an unregistered value is refused. The entry scrubs the variable
  before boot (env_safety), so the seam is inert in production.
* **Terminal degraded statefulness (FAR-674)**: on crash-cap exhaustion the
  ordered teardown STILL runs, and the degrade is PERSISTED to a sibling
  ``degraded.json`` next to state.json (mechanism choice: state.json's v1
  HMAC payload is frozen — its tests reject unknown fields — so the degrade
  record is a separate, schema-versioned, credential-free file mirroring the
  ``runtime.json`` precedent; 0600 on POSIX because persisted crash
  backtraces are free text that could quote sensitive material). The record
  carries the reason, the last ``policy.DEGRADED_BACKTRACE_RING`` crash
  records (child, exit code, epoch, backtrace) and optional extra context
  from the entry's ``degraded_context`` provider (the post-upgrade
  detection). A subsequent normal start REFUSES with the reason and the
  ``--clear-degraded`` resume path until the operator clears it. Child
  stderr tails (real tracebacks) are captured by the default spawner via a
  bounded, drain-threaded pipe so a crash's traceback survives into the
  record; supervisor-side exceptions are recorded with their formatted
  traceback.
* **Doctor/status surface (FAR-674)**: :func:`read_degraded_record` and
  :func:`collect_status`'s ``degraded`` key are the read-only accessors the
  doctor/status commands consume — status never mutates the data dir.

Timing knobs default to the shared policy constants
(:mod:`farna.launcher.policy` — the single source) and are overridden
directly by tests (≥6-8x tick-vs-window margins per the repo timing
lesson); the ``FARNA_CONTROL_LAUNCHER_*`` environment variables are the operator
override seam until Settings grows launcher knob fields.
"""

import argparse
import contextlib
import ctypes
import ctypes.util
import enum
import errno
import functools
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, NoReturn, Protocol, Self, cast

from farna.launcher import env_contract, parent_liveness, policy, win_lock
from farna.launcher.initdb import _sweep_stale_tmp_dirs
from farna.launcher.platform import binary_name, supports_posix_file_locking, supports_posix_process_groups, windows_last_error
from farna.launcher.port_holder import PortHolder, describe_port_holder, find_port_holder, loopback_port_is_free
from farna.launcher.state import STATE_FILENAME

_log = logging.getLogger(__name__)

LOCK_SUFFIX = ".lock"
RUNTIME_FILENAME = "runtime.json"
DEGRADED_FILENAME = "degraded.json"
UPGRADE_MARKER_FILENAME = "upgrade.json"
DEGRADED_SCHEMA_VERSION = 1
POSTMASTER_PIDFILE = "postmaster.pid"
# The identity of the postmaster a `restore --data-dir` WINDOW started (see
# cli/backup.py::_bundled_cluster_for_restore). That postmaster is deliberately
# in its own session, so nothing supervises it; if the restore is SIGKILLed the
# file is the only handle a later start/restore has on the stray process.
#
# It records an IDENTITY (pid + process start time + data dir), never a bare
# pid: the same number can belong to ANY live postgres after a reboot, a
# `kill -9`, a truncated write, or a data dir copied to another machine, and a
# bare pid was enough to make a later start/restore shut down a server it never
# started. All recorded fields must match before the record is acted on; a
# record that cannot be verified is REPORTED (file, pid, what to do) and never
# killed. `_postmaster_is_stale` pins a start time for the same reuse reason.
RESTORE_WINDOW_PIDFILE = "restore-window-postmaster.pid"
RESTORE_WINDOW_RECORD_VERSION = 1
# A start-time epoch derived from a boot-relative tick count agrees with a
# re-read to well under a second; five seconds is the same tolerance the stale
# `postmaster.pid` check uses.
PROCESS_START_TOLERANCE_SECONDS = 5.0
LAUNCHER_LOG_FILENAME = "launcher.log"
# Per-boot 0600 Redis config files (requirepass lives INSIDE the file so the
# password never appears on the world-readable /proc cmdline). Written fresh
# each boot next to pgdata; a SIGKILLed launcher leaves the previous one
# behind, so they are swept with the other SIGKILL debris.
REDIS_CONF_PREFIX = ".redis-conf-"

# The shim polls its parent at most this often (ADR 031 Decision 5).
SHIM_POLL_SECONDS = 2.0

# Registered FARNA_CONTROL_TEST_PAUSE_AT gates owned by this module (same seam shape
# as initdb's; the entry scrubs the variable so a production boot is inert).
GATE_SUPERVISOR_PRE_TEARDOWN = "supervisor_pre_teardown"
_REGISTERED_GATES = frozenset({GATE_SUPERVISOR_PRE_TEARDOWN})
_PAUSE_ENV_VAR = "FARNA_CONTROL_TEST_PAUSE_AT"

# Shutdown priorities: lower tears down first (SAQ -> PG -> Redis).
# Single-sourced from the shared policy module.
_PRIORITY_SAQ = policy.TEARDOWN_PRIORITY_SAQ
_PRIORITY_POSTGRES = policy.TEARDOWN_PRIORITY_POSTGRES
_PRIORITY_REDIS = policy.TEARDOWN_PRIORITY_REDIS

# Platform process-identity seam — exposed for the orphan-reconciliation
# tests (they import the private names directly).
# Read-only access helpers for doctor/status (FAR-676): the supervisor
# persists a degraded reason (and a crash-incident marker) next to the
# child-PID manifest when it degrades, and exposes pure readers so
# ``farna-control status`` / ``farna-control doctor`` can surface the degraded flag and
# crash backtraces (from the launcher/app log tail) READ-ONLY.
DEFAULT_LOG_TAIL_BYTES = 256 * 1024
ROTATE_DEFAULT_MAX_BYTES = 10 * 1024 * 1024
ROTATE_DEFAULT_KEEP = 5
LAUNCHER_LOG_FILENAME = "launcher.log"
LOGS_DIRNAME = "logs"
APP_LOG_NAME = "app"
CHILD_LOG_NAMES = ("postgres", "redis")

__all__ = [
    "DEFAULT_LOG_TAIL_BYTES",
    "DEGRADED_FILENAME",
    "DEGRADED_SCHEMA_VERSION",
    "GATE_SUPERVISOR_PRE_TEARDOWN",
    "REDIS_CONF_PREFIX",
    "RESTORE_WINDOW_PIDFILE",
    "RESTORE_WINDOW_RECORD_VERSION",
    "ROTATE_DEFAULT_KEEP",
    "ROTATE_DEFAULT_MAX_BYTES",
    "RUNTIME_FILENAME",
    "UPGRADE_MARKER_FILENAME",
    "ChildSpec",
    "CrashRecord",
    "DataDirLock",
    "DataDirLockError",
    "HeldSystemPort",
    "LauncherError",
    "ProbeOutcome",
    "RestoreWindowState",
    "RestoreWindowStatus",
    "Supervisor",
    "SupervisorKnobs",
    "_children_of",
    "child_shim_argv",
    "child_shim_main",
    "clear_degraded_record",
    "clear_restore_window_pidfile",
    "collect_status",
    "held_system_port_message",
    "inspect_restore_window_postmaster",
    "knobs_from_env",
    "launcher_is_running",
    "log_paths",
    "read_degraded_reason",
    "read_degraded_record",
    "read_log_tail",
    "read_non_transient_child_failures",
    "read_proc_starttime",
    "read_runtime_manifest",
    "read_upgrade_marker",
    "reconcile_orphans",
    "request_stop",
    "rotate_log",
    "snapshot_launcher_children",
    "system_port_held",
    "system_worker_port",
    "wait_for_system_port_free",
    "write_degraded_record",
    "write_restore_window_pidfile",
    "write_runtime_manifest",
]


class LauncherError(RuntimeError):
    """Base class for launcher failures surfaced to the CLI."""


class DataDirLockError(LauncherError):
    """Raised when another launcher holds the exclusive data-dir lock."""


class ProbeOutcome(enum.Enum):
    """Tri-state probe result.

    ``UNAVAILABLE`` means the probe TOOL could not produce an answer (the
    binary is missing, the invocation failed, the probe timed out) — it is
    NOT evidence that the child is down and must never terminate a healthy
    child or feed the crash cap.
    """

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNAVAILABLE = "probe_unavailable"


class ChildProcess(Protocol):
    """The duck-typed process handle the supervisor drives (Popen-compatible)."""

    pid: int

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


ChildSpawner = Callable[[list[str], dict[str, str] | None], ChildProcess]

# A spawner that can also set the spawned child's working directory. Only a
# ChildSpec that declares ``cwd_builder`` needs this shape; the default
# spawner implements it. A plain two-argument spawner (the test seam most
# callers pass) stays valid for every spec without a working directory.
CwdChildSpawner = Callable[[list[str], dict[str, str] | None, str | Path], ChildProcess]


@dataclass(frozen=True)
class CrashRecord:
    """One recorded crash (feeds the degraded record's backtrace ring).

    ``exit_code`` is None for supervisor-side failures (an exception while
    supervising a child); ``backtrace`` is the child's captured stderr tail
    (the real traceback) or, for supervisor-side failures, the formatted
    exception traceback.
    """

    child: str
    exit_code: int | None
    at: float
    backtrace: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "child": self.child,
            "exit_code": self.exit_code,
            "at": self.at,
            "backtrace": self.backtrace,
        }


# Bound on the per-child stderr tail kept in memory (and persisted with a
# crash record). Tracebacks are rarely larger.
STDERR_TAIL_BYTES = 16 * 1024
# Bound on the child-stderr detail persisted for a NON-transient failure
# (FAR-3069): the whole tail is echoed to the launcher log, but only the tail
# of it is carried into the runtime manifest and `status`.
NON_TRANSIENT_DETAIL_MAX_CHARS = 2 * 1024


class _StderrTail:
    """Bounded tail of a child's stderr, drained by a daemon thread.

    Without a drain thread a ``stderr=PIPE`` child would wedge on a full
    pipe buffer; the thread reads continuously and keeps only the last
    :data:`STDERR_TAIL_BYTES` bytes. A torn/closed pipe is not an error —
    teardown races routinely close the stream mid-read.
    """

    def __init__(self, stream: IO[bytes]) -> None:
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self._thread = threading.Thread(target=self._drain, args=(stream,), name="modulo-child-stderr", daemon=True)
        self._thread.start()

    def _drain(self, stream: IO[bytes]) -> None:  # pragma: no cover - thread body
        try:
            for chunk in iter(lambda: stream.read(4096), b""):
                with self._lock:
                    self._chunks.append(chunk)
                    self._size += len(chunk)
                    while self._size > STDERR_TAIL_BYTES and self._chunks:
                        self._size -= len(self._chunks.popleft())
        except Exception:
            _log.debug("supervisor.stderr_tail_closed")
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    def text(self) -> str | None:
        with self._lock:
            if not self._chunks:
                return None
            return b"".join(self._chunks).decode(errors="replace")


class _TailProcess:
    """Popen plus a captured stderr tail (duck-compatible with ChildProcess)."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self.pid = proc.pid
        self._tail: _StderrTail | None = _StderrTail(proc.stderr) if proc.stderr is not None else None

    def poll(self) -> int | None:
        return self._proc.poll()

    def terminate(self) -> None:
        self._proc.terminate()

    def kill(self) -> None:
        self._proc.kill()

    def wait(self, timeout: float | None = None) -> int:
        return self._proc.wait(timeout=timeout)

    def stderr_tail(self) -> str | None:
        return self._tail.text() if self._tail is not None else None


@dataclass(frozen=True)
class SupervisorKnobs:
    """Supervisor timing knobs (production defaults; tests shrink them).

    Tick-vs-reaction margins in tests follow the repo timing lesson: the
    tick is at least 6-8x smaller than the window it must observe, and the
    test runs long enough to outlast the window.

    Crash-cap semantics: ``crash_cap`` is the number of NON-CLEAN crashes
    that trips the degraded state — the cap trips ON the Nth crash
    (``>=``), so ``crash_cap=5`` degrades after the 5th crash inside the
    window. Clean exits (code 0) never count and clear the window.

    The defaults are the shared policy constants
    (:mod:`farna.launcher.policy`) — this dataclass binds them, it does not
    restate them.
    """

    tick_seconds: float = policy.TICK_SECONDS
    restart_backoff_initial: float = policy.RESTART_BACKOFF_INITIAL
    restart_backoff_max: float = policy.RESTART_BACKOFF_MAX
    crash_window_seconds: float = policy.CRASH_WINDOW_SECONDS
    crash_cap: int = policy.CRASH_CAP
    pg_fast_shutdown_timeout: float = policy.PG_FAST_SHUTDOWN_TIMEOUT
    shutdown_grace_seconds: float = policy.SHUTDOWN_GRACE_SECONDS
    health_check_timeout: float = policy.HEALTH_CHECK_TIMEOUT
    health_check_interval: float = policy.HEALTH_CHECK_INTERVAL


# Sane upper bounds for the env-override seam: an operator typo (or a
# hostile inherited variable) must not park a knob at an absurd value —
# out-of-range values are rejected LOUDLY (warning + default) instead of
# clamped silently.
_KNOB_BOUNDS: dict[str, tuple[float, float]] = {
    "tick_seconds": (0.001, 60.0),
    "restart_backoff_initial": (0.001, 60.0),
    "restart_backoff_max": (0.001, 3600.0),
    "crash_window_seconds": (1.0, 86400.0),
    "pg_fast_shutdown_timeout": (0.001, 600.0),
    "shutdown_grace_seconds": (0.001, 600.0),
    "crash_cap": (1, 1000),
}


def knobs_from_env(env: dict[str, str] | None = None) -> SupervisorKnobs:
    """Build knobs from ``FARNA_CONTROL_LAUNCHER_*`` env overrides (operator seam).

    Until Settings grows launcher fields, the launcher honours these env
    overrides; unknown/invalid/out-of-bounds values fall back to the
    production default with a loud warning.
    """
    source = dict(os.environ if env is None else env)
    defaults = SupervisorKnobs()
    overrides: dict[str, Any] = {}
    for attr, var in (
        ("tick_seconds", "FARNA_CONTROL_LAUNCHER_TICK_SECONDS"),
        ("restart_backoff_initial", "FARNA_CONTROL_LAUNCHER_RESTART_BACKOFF_INITIAL"),
        ("restart_backoff_max", "FARNA_CONTROL_LAUNCHER_RESTART_BACKOFF_MAX"),
        ("crash_window_seconds", "FARNA_CONTROL_LAUNCHER_CRASH_WINDOW_SECONDS"),
        ("pg_fast_shutdown_timeout", "FARNA_CONTROL_LAUNCHER_PG_FAST_SHUTDOWN_TIMEOUT"),
        ("shutdown_grace_seconds", "FARNA_CONTROL_LAUNCHER_SHUTDOWN_GRACE_SECONDS"),
        ("crash_cap", "FARNA_CONTROL_LAUNCHER_CRASH_CAP"),
    ):
        raw = source.get(var)
        if not raw:
            continue
        try:
            value = float(raw) if "." in raw else int(raw)
        except ValueError:
            _log.warning("supervisor.knob_ignored name=%s value=%r", var, raw)
            continue
        if not math.isfinite(value) or value <= 0:
            _log.warning("supervisor.knob_ignored_nonpositive name=%s value=%r", var, raw)
            continue
        lower, upper = _KNOB_BOUNDS[attr]
        if not lower <= value <= upper:
            _log.warning(
                "supervisor.knob_ignored_out_of_bounds name=%s value=%r bounds=(%s, %s)",
                var,
                raw,
                lower,
                upper,
            )
            continue
        default = getattr(defaults, attr)
        overrides[attr] = float(value) if isinstance(default, float) else int(value)
    return SupervisorKnobs(**overrides)


# ---------------------------------------------------------------------------
# Data-dir lock
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LockHolder:
    """The launcher identity recorded inside the lock file after acquiring.

    ``starttime`` is the holder's platform start-time identity token
    (``/proc`` STARTTIME on Linux, libproc's start time on macOS; None on a
    backend-less platform): it lets ``request_stop`` verify the identity
    before signalling so a RECYCLED PID is never SIGTERMed.
    """

    pid: int
    mode: str
    acquired_at: float
    starttime: int | None = None


def _read_lock_holder(path: Path) -> LockHolder | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = payload.get("pid")
    mode = payload.get("mode")
    acquired_at = payload.get("acquired_at")
    starttime = payload.get("starttime")
    if not isinstance(pid, int) or not isinstance(mode, str):
        return None
    return LockHolder(
        pid=pid,
        mode=mode,
        acquired_at=acquired_at if isinstance(acquired_at, float) else 0.0,
        starttime=starttime if isinstance(starttime, int) else None,
    )


def _holder_payload(holder: LockHolder) -> bytes:
    """Serialise a holder record (the one on-disk shape both lock arms write)."""
    return json.dumps(
        {
            "pid": holder.pid,
            "mode": holder.mode,
            "acquired_at": holder.acquired_at,
            "starttime": holder.starttime,
        }
    ).encode()


#: ``(requested mode, recorded holder mode)`` pairs that may COEXIST on one
#: data dir without the requester holding the flock.
#:
#: The data-dir lock is the LAUNCHER single-instance guard (ADR 031 Decision 5:
#: "two launchers cannot run against one data dir"), not a blanket mutex on
#: every operation that merely names the dir. ``farna-control backup`` is a
#: READER: it takes a logical ``pg_dump`` (never a copy of live ``pgdata``) and
#: copies only launcher config files that are written atomically (``state.json``:
#: temp file + fsync + rename), so accompanying a serving launcher is safe - and
#: on a native install it is the ONLY way to back up at all, because the bundled
#: PostgreSQL is a launcher child that ``farna-control stop`` tears down.
#:
#: Every MUTATING mode (``restore`` today, plus any future writer) stays
#: mutually exclusive with everything, backup included: a restore rewrites the
#: database and wipes the directory a dump is reading. The matrix is one-way on
#: purpose - a ``backup`` HOLDER never licenses another acquirer, because a
#: backup takes the flock exclusively whenever it can get it.
_COEXISTING_LOCK_MODES: frozenset[tuple[str, str]] = frozenset({("backup", "serve")})

#: Modes that WRITE the database / data dir and must never proceed while a
#: coexisting reader is still dumping it. ``restore`` is the only one today; a
#: new writer must be added here. This is checked as the mutating acquirer takes
#: the flock, against the reader-presence registry below, so the shared reader's
#: presence is what makes backup/restore exclusion real rather than implied.
_MUTATING_LOCK_MODES: frozenset[str] = frozenset({"restore"})

#: Sibling directory of the lock file holding one presence record per
#: COEXISTING reader (a backup accompanying a serving launcher). A reader holds
#: no flock, so the lock file's single holder record cannot describe it; a
#: mutating acquire therefore consults this registry. One file per reader (never
#: a shared append) means concurrent readers cannot race each other, and a stale
#: record (dead or recycled PID) is pruned when the registry is inspected.
READERS_SUFFIX = ".readers"


def _readers_dir(lock_path: Path) -> Path:
    return lock_path.parent / (lock_path.name + READERS_SUFFIX)


def _write_reader_record(lock_path: Path, holder: LockHolder) -> Path:
    """Atomically record this process's presence as a coexisting reader.

    Written before the reader proceeds and removed in ``release()``; the
    write-then-rename leaves no partial JSON for a mutating acquire to trip on.
    """
    directory = _readers_dir(lock_path)
    directory.mkdir(parents=True, exist_ok=True)
    token = f"{holder.pid}-{holder.starttime or 0}-{time.time_ns()}"
    final = directory / f"{token}.json"
    tmp = directory / f"{token}.tmp"
    tmp.write_text(
        json.dumps(
            {
                "pid": holder.pid,
                "mode": holder.mode,
                "acquired_at": holder.acquired_at,
                "starttime": holder.starttime,
            }
        ),
        encoding="utf-8",
    )
    tmp.replace(final)
    return final


def _deregister_reader(path: Path | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            path.unlink()


def _reader_is_live(holder: LockHolder) -> bool:
    """A reader record is live unless its identity proves the process gone."""
    identity = _holder_identity_matches(holder)
    if identity is not None:
        return identity
    return _pid_alive(holder.pid)


def _live_readers(lock_path: Path) -> list[LockHolder]:
    """LIVE coexisting-reader records, pruning stale ones as a side effect.

    A crashed reader leaves a record behind; without pruning it would block
    every future restore forever. The identity token distinguishes a live
    reader from a recycled PID, and an unparseable record is discarded.
    """
    directory = _readers_dir(lock_path)
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    live: list[LockHolder] = []
    for entry in entries:
        if entry.suffix == ".tmp":
            continue
        holder = _read_lock_holder(entry)
        if holder is not None and _reader_is_live(holder):
            live.append(holder)
        else:
            _deregister_reader(entry)
    return live


def _same_holder(left: LockHolder | None, right: LockHolder | None) -> bool:
    if left is None or right is None:
        return left is right
    return (left.pid, left.mode, left.starttime) == (right.pid, right.mode, right.starttime)


def _coexisting_lock_is_safe(requested_mode: str, holder: LockHolder) -> bool:
    """May *requested_mode* proceed WITHOUT the flock while *holder* holds it?

    Two conditions, both required: the ``(requested, holder)`` pair is in
    :data:`_COEXISTING_LOCK_MODES`, and the recorded holder carries a VERIFIED
    start-time identity that proves the live launcher it claims to be. A record
    with no verifiable identity (legacy, or a platform with no identity
    backend) is refused: PID liveness alone cannot tell a recycled PID apart,
    so it never licenses a lock-free reader and the guard cannot be switched off
    by a leftover or hand-edited record.
    """
    if (requested_mode, holder.mode) not in _COEXISTING_LOCK_MODES:
        return False
    return _holder_identity_matches(holder) is True


class DataDirLock:
    """Exclusive OS-advisory lock over one data dir (kernel-released).

    The lock file is the ``<datadir>.lock`` SIBLING of the data dir (outside
    it, so a data-dir reset cannot hide a live lock). Acquisition is
    ``flock(LOCK_EX | LOCK_NB)``; the kernel releases it when the holding
    process dies, which is exactly the semantics ADR 031 Decision 5 wants.
    The holder's PID + mode + start-time identity token are written into the file
    after acquiring so a refused concurrent start can name the culprit and
    ``farna-control stop`` can verify the identity before signalling. A clean
    release truncates the holder record — a stale identity must never
    outlive the lock.

    A request whose ``(mode, holder mode)`` pair is in
    :data:`_COEXISTING_LOCK_MODES` and whose holder is PROVEN live does not
    hold the flock at all: it proceeds alongside the serving launcher
    (:attr:`shared_with` names it) and records its presence in the reader
    registry (:func:`_live_readers`) so a MUTATING acquire refuses while it is
    still reading. Its ``release()`` holds no flock, drops that in-memory
    reference and removes its presence record, so it can never truncate or
    disturb the serving launcher's record.
    """

    def __init__(self, data_dir: Path, *, mode: str = "serve") -> None:
        self.data_dir = data_dir
        self.mode = mode
        self._path = data_dir.parent / (data_dir.name + LOCK_SUFFIX)
        self._fd: int | None = None
        self._mutex: win_lock.WindowsMutex | None = None
        self._shared_with: LockHolder | None = None
        self._reader_path: Path | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def holder(self) -> LockHolder | None:
        return _read_lock_holder(self._path)

    @property
    def shared_with(self) -> LockHolder | None:
        """The live holder this acquirer is sharing the dir with (None = owns the flock)."""
        return self._shared_with

    def acquire(self) -> None:
        """Take the exclusive lock or refuse naming the current holder."""
        # A reused object must not carry sharing/presence state from a previous
        # acquisition into this one.
        self._shared_with = None
        self._reader_path = None
        if not supports_posix_file_locking():
            self._acquire_windows()
            return
        import fcntl

        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            holder = _read_lock_holder(self._path)
            if holder is not None:
                if _coexisting_lock_is_safe(self.mode, holder):
                    # A reader that may accompany this holder proceeds WITHOUT
                    # the flock: the serving launcher keeps it, so this acquirer
                    # leaves _fd None, release() never touches the holder
                    # record, and _shared_with names who it accompanied. Record
                    # our presence FIRST, then re-confirm the serving holder is
                    # still the one on disk: a mutating acquire checks the
                    # registry under the flock, so if the launcher stopped
                    # between the safety check and our record, the restore may
                    # already be taking over - refuse and drop the record.
                    reader_holder = LockHolder(
                        pid=os.getpid(),
                        mode=self.mode,
                        acquired_at=time.time(),
                        starttime=read_proc_starttime(os.getpid()),
                    )
                    reader_path = _write_reader_record(self._path, reader_holder)
                    if not _same_holder(_read_lock_holder(self._path), holder):
                        _deregister_reader(reader_path)
                        raise DataDirLockError(f"Refusing to start: the serving launcher for data dir {self.data_dir} stopped while the (mode {self.mode!r}) acquire was starting; retry once it is running again.") from exc
                    self._shared_with = holder
                    self._reader_path = reader_path
                    return
                # A recorded holder means a launcher already owns this data
                # dir — even when that holder is *this* process (a same-process
                # second acquire must be refused and named, not treated as a
                # mid-boot re-entrancy). Name the holder AND the mode of the
                # acquire that is being refused.
                raise DataDirLockError(
                    f"Refusing to start: data dir {self.data_dir} is locked by another launcher "
                    f"(holder PID {holder.pid}, mode {holder.mode!r}); the requested acquire "
                    f"(mode {self.mode!r}) is refused. Stop that launcher first (or remove the "
                    "stale lock file only if the holder process is confirmed dead)."
                ) from exc
            raise DataDirLockError(f"Refusing to start: data dir {self.data_dir} is locked by another process ({exc}). Another launcher may be mid-boot.") from exc
        self._fd = fd
        if self.mode in _MUTATING_LOCK_MODES:
            live_readers = _live_readers(self._path)
            if live_readers:
                # A coexisting reader holds no flock, so taking the flock does
                # not exclude it. Refuse rather than rewrite the database and
                # the data dir underneath a dump that is still reading them.
                self._release_flock_after_refusal(fd)
                names = ", ".join(f"PID {reader.pid} (mode {reader.mode!r})" for reader in live_readers)
                raise DataDirLockError(f"Refusing to start: data dir {self.data_dir} is being read by a coexisting backup ({names}); the requested acquire (mode {self.mode!r}) is refused until it finishes.")
        holder = LockHolder(
            pid=os.getpid(),
            mode=self.mode,
            acquired_at=time.time(),
            starttime=read_proc_starttime(os.getpid()),
        )
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, _holder_payload(holder))
            os.fsync(fd)
        except OSError:
            self.release()
            raise

    def _acquire_windows(self) -> None:
        """Take the Windows named mutex, then write the holder record; see FAR-2346.

        The mutex is the exclusivity primitive; the kernel releases it when the
        holder dies, so a crashed launcher leaves an ABANDONED mutex that the
        next start recovers — the same semantics ``flock`` gives on POSIX. The
        ``<datadir>.lock`` file stays the holder RECORD so ``_read_lock_holder``,
        ``_lock_is_free`` and reconciliation keep working unchanged.

        The coexisting-reader path (``backup`` alongside a serving launcher)
        stays POSIX-only for now: licensing a lock-free reader requires a
        VERIFIED start-time identity, and although Windows now records one
        (:func:`win_lock.process_starttime`), the reader registry is written by
        the POSIX acquire arm only. Windows therefore fails closed (a backup
        refuses while a launcher serves) rather than guess.
        """
        try:
            mutex = win_lock.acquire(self._path)
        except win_lock.WindowsMutexHeldError as exc:
            self._raise_windows_held(exc)
        except win_lock.WindowsMutexError as exc:
            raise DataDirLockError(f"Refusing to start: could not take the Windows data-dir mutex for {self.data_dir}: {exc}") from exc
        self._mutex = mutex
        holder = LockHolder(
            pid=os.getpid(),
            mode=self.mode,
            acquired_at=time.time(),
            starttime=read_proc_starttime(os.getpid()),
        )
        try:
            self._write_holder_record(holder)
        except OSError:
            self.release()
            raise

    def _raise_windows_held(self, exc: win_lock.WindowsMutexHeldError) -> NoReturn:
        """Refuse a Windows acquire, naming the recorded holder where one exists."""
        holder = _read_lock_holder(self._path)
        if exc.same_process:
            held_mode = f" (mode {holder.mode!r})" if holder is not None else ""
            raise DataDirLockError(f"Refusing to start: data dir {self.data_dir} is already locked by this process{held_mode}; the requested acquire (mode {self.mode!r}) is a same-process re-entry and is refused.") from exc
        if holder is not None:
            raise DataDirLockError(
                f"Refusing to start: data dir {self.data_dir} is locked by another launcher (holder PID {holder.pid}, mode {holder.mode!r}); the requested acquire (mode {self.mode!r}) is refused. Stop that launcher first (or remove the stale lock file only if the holder process is confirmed dead)."
            ) from exc
        raise DataDirLockError(f"Refusing to start: data dir {self.data_dir} is locked by another process. Another launcher may be mid-boot.") from exc

    def _write_holder_record(self, holder: LockHolder) -> None:
        """Write the holder record for the Windows mutex arm (no locked fd).

        The mutex is already held when this runs, so a launcher that lost the
        mutex can never observe a record describing a holder that does not hold
        it. The record is the same JSON the POSIX arm writes, so every reader
        (``_read_lock_holder``, stop, reconciliation, doctor) is unchanged.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, _holder_payload(holder))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _truncate_holder_record(self) -> None:
        """Clear the holder JSON without unlinking the lock file (Windows arm)."""
        fd = os.open(str(self._path), os.O_WRONLY | os.O_TRUNC)
        os.close(fd)

    def _release_flock_after_refusal(self, fd: int) -> None:
        """Drop a flock taken only to discover a mutating acquire must refuse.

        No holder record was written, so this must NOT truncate the file (the
        on-disk record may still describe a holder that released between our
        probe and now).
        """
        if supports_posix_file_locking():
            import fcntl

            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)
        self._fd = None

    def release(self) -> None:
        """Release the OS lock AND clear the holder record (idempotent).

        The file itself is never unlinked, but a clean release truncates the
        holder JSON: a stale identity (PID + starttime) must never outlive
        the lock it described, otherwise ``farna-control stop`` would compare
        against a recycled PID's history forever.

        A Windows holder owns a named mutex instead of a descriptor
        (:attr:`_mutex`); releasing it releases the kernel object and then
        clears the record. A coexisting reader holds no flock (``_fd`` is
        None): releasing it removes its reader-presence record and drops the
        in-memory :attr:`shared_with` reference, leaving the serving
        launcher's on-disk holder record untouched.
        """
        if self._mutex is not None:
            # Windows arm: release the kernel mutex FIRST (so a waiting start
            # can proceed) and only then clear the record it described.
            self._mutex.release()
            self._mutex = None
            with contextlib.suppress(OSError):
                self._truncate_holder_record()
            return
        if self._fd is None:
            _deregister_reader(self._reader_path)
            self._reader_path = None
            self._shared_with = None
            return
        if supports_posix_file_locking():
            import fcntl

            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                _log.warning("supervisor.lock_unlock_failed path=%s", self._path)
        with contextlib.suppress(OSError):
            os.ftruncate(self._fd, 0)
            os.fsync(self._fd)
        os.close(self._fd)
        self._fd = None

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def _lock_is_free(lock_path: Path) -> bool:
    """True when no process holds the lock on *lock_path* (a probe only).

    POSIX: opens a FRESH descriptor and tries ``flock(LOCK_EX | LOCK_NB)``: a
    held lock fails the probe, a free lock succeeds and is immediately
    released. Windows: probes the named mutex the same way (create + a
    non-blocking wait, released immediately), because the mutex — not the
    holder JSON — is the ground truth there too. This is the ground truth for
    "has the launcher stopped" — the holder JSON can be stale or cleared
    independently of the kernel lock.
    """
    if not supports_posix_file_locking():
        try:
            return win_lock.is_free(lock_path)
        except win_lock.WindowsMutexError as exc:
            # A probe that cannot run is not evidence the lock is free: fail
            # closed (stop will refuse rather than declare a live launcher gone).
            _log.warning("supervisor.lock_probe_failed path=%s error=%s", lock_path, exc)
            return False
    import fcntl

    try:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    return True


def _holder_identity_matches(holder: LockHolder) -> bool | None:
    """True/False when the recorded holder identity can be verified.

    Mirrors ``_postmaster_is_stale``: a missing current STARTTIME (process
    gone) or a mismatched one (PID reused by another process) proves the
    recorded holder is gone. ``None`` = unverifiable (recorded before the
    STARTTIME field existed, or the platform has no identity backend) — the
    caller falls back to the recorded PID alone.
    """
    if holder.starttime is None:
        return None
    current = read_proc_starttime(holder.pid)
    if current is None:
        return False
    return current == holder.starttime


def _stop_with_no_holder(data_dir: Path, lock_path: Path) -> int:
    """No recorded holder: 0 when the flock is free, else a mid-boot refusal."""
    if _lock_is_free(lock_path):
        _log.info("stop.no_holder data_dir=%s", data_dir)
        return 0
    raise LauncherError(f"Refusing to stop: the data dir {data_dir} is locked but no holder is recorded (a launcher may be mid-boot) — retry in a moment.")


def _stop_with_stale_identity(holder: LockHolder, lock_path: Path) -> int:
    """PID-reuse holder: 0 when the flock is free, else a hard refusal."""
    _log.warning("stop.stale_holder_identity pid=%s", holder.pid)
    if _lock_is_free(lock_path):
        return 0
    raise LauncherError(f"Refusing to stop: the recorded launcher PID {holder.pid} was reused by another process and the lock is still held by an unidentified process — inspect the data dir manually before signalling anything.")


def _signal_holder(holder: LockHolder, lock_path: Path, timeout: float) -> int | None:
    """SIGTERM (POSIX) / CTRL_BREAK (Windows) the verified holder.

    Returns an exit code when the holder is already gone but the lock proves
    still held; None when the signal was delivered (the caller then awaits
    the lock release).
    """
    if sys.platform == "win32":
        return _signal_windows_holder(holder, lock_path, timeout)
    try:
        os.kill(holder.pid, signal.SIGTERM)
    except ProcessLookupError:
        return 0 if _lock_is_free(lock_path) else _raise_still_locked(holder.pid, timeout)
    except OSError as exc:
        raise LauncherError(f"could not signal launcher PID {holder.pid}: {exc}") from exc
    return None


def _signal_windows_holder(holder: LockHolder, lock_path: Path, timeout: float) -> int | None:
    """Windows stop: CTRL_BREAK the launcher group so its ordered teardown runs.

    The Python launcher is started ``CREATE_NEW_PROCESS_GROUP`` (the C shim and
    ``_default_spawner`` both do this), so ``CTRL_BREAK_EVENT`` targeted at its
    pid reaches its group and its console/SIGINT path. When the event cannot be
    generated the process is terminated directly; the kill-on-close Job Object
    then reaps the child tree.
    """
    ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
    try:
        if ctrl_break is not None:
            try:
                os.kill(holder.pid, ctrl_break)
            except ProcessLookupError:
                raise
            except OSError as exc:
                # The event cannot be generated for a launcher that is not
                # attached to this process's console (e.g. a separate
                # ``farna-control stop process``). Terminate it directly, exactly
                # as documented; the kill-on-close Job Object reaps the tree.
                _log.warning("stop.ctrl_break_unavailable pid=%s error=%s", holder.pid, exc)
                _terminate_pid_quietly(holder.pid)
        else:
            _terminate_pid_quietly(holder.pid)
    except ProcessLookupError:
        return 0 if _lock_is_free(lock_path) else _raise_still_locked(holder.pid, timeout)
    return None


def _await_lock_release(lock_path: Path, pid: int, timeout: float) -> int:
    """Wait for the lock to clear after signalling *pid* (0) or report 1."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _lock_is_free(lock_path):
            return 0
        # ``os.kill(pid, 0)`` is a POSIX liveness probe; on Windows it opens a
        # handle that can wedge later waits (see _pid_alive), so use the
        # OpenProcess-based probe there instead.
        if sys.platform == "win32":
            alive = _pid_alive(pid)
        else:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        if not alive:
            if _lock_is_free(lock_path):
                return 0
            return 1
        time.sleep(0.2)
    # The holder was signalled but the kernel lock is still held at the
    # deadline: we could not *confirm* a clean stop (the holder may be
    # unverifiable, e.g. a legacy record with no STARTTIME). Per the contract
    # this is a "could not confirm stopped" outcome, reported as 1 — never an
    # exception, which is reserved for outright refusals (mid-boot / PID reuse).
    _log.warning("stop.unconfirmed pid=%s timeout=%s", pid, timeout)
    return 1


def _escalate_holder(holder: LockHolder, lock_path: Path) -> int:
    """SIGKILL a VERIFIED launcher that ignored the ordered-stop grace.

    A launcher that does not act on SIGTERM (observed: a stop that printed
    ``stop.unconfirmed`` for the full window while every child stayed up, and
    the stack only died after SIGKILL) would otherwise leave the whole stack
    running. Only a holder whose start-time identity STILL matches is
    signalled — a recycled PID, or a legacy record with no identity token, is
    never SIGKILLed. Returns 0 once the lock clears, else 1.
    """
    identity = ProcessIdentity(pid=holder.pid, starttime=holder.starttime)
    if not _identity_is_current(identity):
        return 0 if _lock_is_free(lock_path) else 1
    _log.warning("stop.escalating pid=%s signal=SIGKILL", holder.pid)
    _kill_quietly(holder.pid)
    return _await_lock_release(lock_path, holder.pid, STOP_ESCALATION_TIMEOUT_SECONDS)


@dataclass(frozen=True)
class ProcessIdentity:
    """A PID plus its start-time identity token (None = identity unreadable).

    Captured BEFORE a signal so teardown can tell "the same process is still
    alive" from "this PID was recycled by something else" — the same reuse
    guard :func:`_postmaster_is_stale` and the data-dir lock use.
    """

    pid: int
    starttime: int | None


# How long `farna-control stop` waits for the launcher's ordered teardown (SAQ
# drain, API shutdown, postgres fast shutdown) to release the data-dir lock.
# 10s was shorter than that teardown on a loaded host, so a stop that was
# still progressing normally was reported as `stop.unconfirmed` (exit 1).
# The wait polls and returns 0 as soon as the lock is released (FAR-2581).
STOP_CONFIRM_TIMEOUT_SECONDS = 120.0
# How long the stop waits for a recorded CHILD to exit once the launcher has
# released the lock (FAR-3069). The launcher's own teardown already waited its
# shutdown grace, so anything still alive here is an orphan: give it a short
# bounded window, then reap it and report.
STOP_CHILD_REAP_TIMEOUT_SECONDS = 15.0
# After an escalation signal, how long to wait before deciding the process is
# still there. SIGTERM/SIGKILL take effect almost immediately; this only has to
# cover the scheduler's wake-up.
_STOP_CHILD_KILL_SETTLE_SECONDS = 2.0
_STOP_CHILD_POLL_SECONDS = 0.2
# A launcher that ignored the ordered-stop grace is SIGKILLed (identity-checked:
# only a VERIFIED holder — PID + start time — is ever signalled). SIGKILL is
# immediate, so this only has to cover the kernel releasing the flock and the
# process becoming a reapable zombie.
STOP_ESCALATION_TIMEOUT_SECONDS = 5.0
# How long a stop waits for the system worker's health port to be FREE after
# the children are reaped (FAR-3095). A just-killed listener releases its
# socket within milliseconds; the window is bounded so a survivor fails loudly
# rather than hanging the stop.
STOP_PORT_FREE_TIMEOUT_SECONDS = 15.0
STOP_PORT_POLL_SECONDS = 0.2


def system_worker_port() -> int:
    """The port the SAQ system worker binds (the single source is policy)."""
    return policy.SYSTEM_WORKER_HEALTH_PORT


@dataclass(frozen=True)
class HeldSystemPort:
    """The system worker's health port is in use (``holder`` may be unknown).

    ``holder is None`` means the port is bound but the owning process could not
    be identified on this host — the port is still NOT usable, so the caller
    must fail loudly either way; naming the PID is what makes it actionable.
    """

    port: int
    holder: PortHolder | None


def system_port_held(port: int | None = None) -> HeldSystemPort | None:
    """The held system-worker port right now, or None when it is free.

    The bind probe is authoritative (it asks the kernel what the worker's own
    bind asks); the holder lookup only names the culprit.
    """
    resolved = system_worker_port() if port is None else port
    if loopback_port_is_free(resolved):
        return None
    return HeldSystemPort(port=resolved, holder=find_port_holder(resolved))


def wait_for_system_port_free(
    *,
    port: int | None = None,
    timeout: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> HeldSystemPort | None:
    """Wait up to *timeout* for the system worker's port to be free.

    Returns None when it became free, or a :class:`HeldSystemPort` naming the
    holder when it is STILL held at the deadline. A held port is
    non-transient: the next stack's system worker would exit immediately, so
    the caller must fail loudly instead of reporting a clean stop/start.
    """
    resolved = system_worker_port() if port is None else port
    wait_seconds = STOP_PORT_FREE_TIMEOUT_SECONDS if timeout is None else timeout
    deadline = time.monotonic() + wait_seconds
    while not loopback_port_is_free(resolved):
        if time.monotonic() >= deadline:
            return HeldSystemPort(port=resolved, holder=find_port_holder(resolved))
        sleep(STOP_PORT_POLL_SECONDS)
    return None


def _held_system_port_detail(held: HeldSystemPort) -> str:
    """What the held-port message says about the holder (named, or unknown)."""
    if held.holder is not None:
        return f"is still held by {describe_port_holder(held.holder)}."
    return f"is still held and the holder could not be identified on this host; find it with `lsof -nP -iTCP:{held.port} -sTCP:LISTEN` (macOS) or `ss -ltnp 'sport = :{held.port}'` (Linux)."


def held_system_port_message(held: HeldSystemPort, *, context: str = "stop") -> str:
    """The loud, actionable text for a system port that is still held.

    *context* is ``"stop"`` or ``"start"`` so the sentence names the action the
    operator just took. The holder PID is named when it could be determined;
    when it could not, the message says so and gives the lookup command —
    never a false "a port is busy" with no way forward.
    """
    address = f"{policy.SYSTEM_WORKER_HEALTH_HOST}:{held.port}"
    detail = _held_system_port_detail(held)
    if context == "start":
        lead = "Farna Control cannot start: the SAQ system worker health port"
        tail = "A second system worker would exit immediately, so nothing was started. Stop the holder and retry."
    else:
        lead = "Farna Control did NOT stop cleanly: the SAQ system worker health port"
        tail = "The next stack cannot start while that port is held, so this stop is not reported as complete. Stop the holder and re-run `farna-control stop`."
    return f"{lead} {address} {detail} {tail}"


def snapshot_launcher_children(data_dir: Path) -> list[ProcessIdentity]:
    """Snapshot the live launcher's recorded children BEFORE any signal.

    The upgrade path stops a systemd/launchd unit FIRST, and that stop kills
    the launcher — after which the child is reparented and its ownership can no
    longer be proven, so a snapshot taken later would refuse to reap it and
    leave the system worker holding its port (FAR-3095). Taking the snapshot
    while the launcher is still live keeps the parent-link identity check that
    makes the later kill safe. Returns [] when no verified live launcher holds
    the data dir.
    """
    holder = _read_lock_holder(data_dir.parent / (data_dir.name + LOCK_SUFFIX))
    if holder is None or not _pid_alive(holder.pid):
        return []
    return _stop_child_snapshot(data_dir, launcher_pid=holder.pid)


def _stop_child_snapshot(data_dir: Path, *, launcher_pid: int) -> list[ProcessIdentity]:
    """The launcher's supervised children alive right now, with their identities.

    Read from the runtime manifest BEFORE the launcher is signalled: its
    shutdown rewrites the manifest with an empty child set, so a read after
    the fact could not name what to check. Each shim pid AND its service
    descendants are snapshotted, because the service is the process that
    actually holds a port (FAR-3069).

    A manifest entry is trusted ONLY when the process is a direct child of the
    launcher we verified and are about to signal. A manifest can outlive a
    SIGKILLed launcher, and by then a recorded PID can belong to a completely
    unrelated process; killing on such a record would be a foreign kill.
    """
    pids = read_runtime_manifest(data_dir / RUNTIME_FILENAME)
    snapshot: list[ProcessIdentity] = []
    seen: set[int] = set()
    for pid in pids.values():
        if _parent_of(pid) != launcher_pid:
            continue
        identities = (ProcessIdentity(pid=pid, starttime=read_proc_starttime(pid)), *_descendant_identities(pid))
        for identity in identities:
            if identity.pid in seen:
                continue
            seen.add(identity.pid)
            snapshot.append(identity)
    return snapshot


def _await_child_exit(
    snapshot: list[ProcessIdentity],
    *,
    timeout: float,
    sleep: Callable[[float], None] = time.sleep,
) -> list[ProcessIdentity]:
    """Wait for every snapshotted child to be gone; return any survivors.

    Once the wait is spent, a survivor is a genuine orphan the launcher left
    behind: it is SIGTERMed, given a short settle window, then SIGKILLed
    (identity-checked, so a recycled PID is never signalled). Whatever still
    survives after that is returned for the caller to report loudly.
    """
    survivors = [identity for identity in snapshot if _identity_is_current(identity)]
    survivors = _poll_until_gone(survivors, time.monotonic() + timeout, sleep)
    if not survivors:
        return []
    for identity in survivors:
        if _identity_is_current(identity):
            _signal_quietly(identity.pid, signal.SIGTERM)
    survivors = _poll_until_gone(survivors, time.monotonic() + _STOP_CHILD_KILL_SETTLE_SECONDS, sleep)
    if not survivors:
        return []
    for identity in survivors:
        if _identity_is_current(identity):
            _kill_quietly(identity.pid)
    return _poll_until_gone(survivors, time.monotonic() + _STOP_CHILD_KILL_SETTLE_SECONDS, sleep)


def _poll_until_gone(
    survivors: list[ProcessIdentity],
    deadline: float,
    sleep: Callable[[float], None],
) -> list[ProcessIdentity]:
    """Poll *survivors* until none are current or *deadline* passes."""
    remaining = list(survivors)
    while remaining and time.monotonic() < deadline:
        remaining = [identity for identity in remaining if _identity_is_current(identity)]
        if remaining:
            sleep(_STOP_CHILD_POLL_SECONDS)
    return remaining


def _signal_quietly(pid: int, signum: int) -> None:
    if sys.platform == "win32":
        # Windows has no per-pid signal semantics beyond TerminateProcess; the
        # caller already verified identity, so a hard terminate is the stop-path
        # equivalent of the POSIX SIGTERM offer.
        _terminate_pid_quietly(pid)
        return
    with contextlib.suppress(OSError):
        os.kill(pid, signum)


def _stop_orphan_message(data_dir: Path, survivors: list[ProcessIdentity]) -> str:
    """The loud, actionable text when a stop leaves child processes behind."""
    listed = ", ".join(f"PID {identity.pid}" for identity in survivors)
    kills = " ".join(str(identity.pid) for identity in survivors)
    return (
        f"Farna Control did NOT stop cleanly: the launcher exited but {len(survivors)} supervised "
        f"process(es) are still running for the data dir {data_dir} ({listed}). They still hold their "
        f"ports, so the next start would collide with them. Stop them manually "
        f"(`kill -9 {kills}`) and re-run `farna-control stop` to confirm, then `farna-control start`."
    )


def request_stop(
    data_dir: Path,
    *,
    timeout: float = STOP_CONFIRM_TIMEOUT_SECONDS,
    child_timeout: float = STOP_CHILD_REAP_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    children: list[ProcessIdentity] | None = None,
) -> int:
    """Ask the launcher holding *data_dir* to stop (the ``farna-control stop`` path).

    The recorded holder's start-time identity token is verified BEFORE
    signalling — a recycled PID is never signalled. Completion is detected
    by probing the kernel lock (``flock`` on POSIX, the named mutex on
    Windows — see :func:`_lock_is_free`) rather than the holder JSON; the
    Windows arm signals with ``CTRL_BREAK_EVENT``. Returns 0 when
    the launcher stopped (or no live holder exists), 1 when it could not be
    confirmed stopped.

    A launcher that ignores the stop request for the whole confirmation window
    is terminated (identity-checked) and awaited once more, so a wedged stack
    cannot survive a stop with every child still up (FAR-3095).

    "Stopped" also requires the supervised children to be GONE (FAR-3069): the
    runtime manifest is snapshotted before the signal, and any recorded child
    still alive after the lock clears is reaped and, failing that, reported on
    stderr with its PID and a non-zero exit — never a "stopped" message over an
    orphan that still holds the system worker's health port.

    *children* lets a caller that must stop a service unit FIRST hand in a
    snapshot taken while the launcher was still alive (:func:`snapshot_launcher_children`):
    the unit stop reparents the children, after which their ownership can no
    longer be proven and they would be left running (FAR-3095).
    """
    lock_path = data_dir.parent / (data_dir.name + LOCK_SUFFIX)
    captured: list[ProcessIdentity] = list(children or [])
    holder = _read_lock_holder(lock_path)
    if holder is None:
        code = _stop_with_no_holder(data_dir, lock_path)
    elif _holder_identity_matches(holder) is False:
        code = _stop_with_stale_identity(holder, lock_path)
    else:
        # Only a VERIFIED live launcher licenses reaping its recorded children:
        # the snapshot trusts the parent-pid link, which a stale record cannot
        # prove once the launcher is gone.
        if children is None:
            captured = _stop_child_snapshot(data_dir, launcher_pid=holder.pid)
        signalled = _signal_holder(holder, lock_path, timeout)
        code = signalled if signalled is not None else _await_lock_release(lock_path, holder.pid, timeout)
        if code != 0 and _holder_identity_matches(holder) is True:
            code = _escalate_holder(holder, lock_path)
    if code != 0:
        return code
    survivors = _await_child_exit(captured, timeout=child_timeout, sleep=sleep)
    if survivors:
        message = _stop_orphan_message(data_dir, survivors)
        _log.error("stop.orphan_children_survived data_dir=%s pids=%s", data_dir, [identity.pid for identity in survivors])
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
        return 1
    return 0


def _raise_still_locked(pid: int, timeout: float) -> int:
    """The signalled holder is gone but the lock is still held: report 1."""
    _log.warning("stop.holder_gone_lock_held pid=%s timeout=%s", pid, timeout)
    return 1


# ---------------------------------------------------------------------------
# Platform seam — process identity (Linux /proc, macOS libproc)
# ---------------------------------------------------------------------------
#
# Every platform-specific process query goes through ONE narrow backend,
# selected in exactly ONE place (:func:`_process_backend`). Linux reads
# /proc; macOS reads the same facts through libproc (``proc_pidinfo``,
# ``proc_pidpath``, ``proc_listchildpids``). A platform with no backend
# (Windows, TODO(P3)) keeps each caller's "unknown" contract — ``None`` for
# an identity, ``[]`` for children — never a guess.
#
# The start-time token both backends return is OPAQUE and only ever compared
# for EQUALITY on the machine that produced it: Linux uses /proc/<pid>/stat
# field 22 (clock ticks since boot), macOS uses the process start time from
# ``struct proc_bsdinfo`` encoded as ``tvsec * 1_000_000 + tvusec``. Either
# token changes when the kernel recycles the PID for a new process — the exact
# semantic the child shim and the data-dir lock's holder identity depend on.

MAXCOMLEN = 16
_PROC_PIDTBSDINFO = 3
# struct proc_bsdinfo.pbi_status value for an exited process (`SZOMB` in
# bsd/sys/proc.h): it has no sockets and no process group left, only a parent
# that has not reaped it yet.
_PROC_STATUS_ZOMBIE = 5
_PROC_PIDPATHINFO_MAXSIZE = 4096
_PROC_CHILDREN_CAPACITY = 256


class _ProcBsdInfo(ctypes.Structure):
    """``struct proc_bsdinfo`` (``bsd/sys/proc_info.h``).

    Only the start-time tail (``pbi_start_tvsec`` / ``pbi_start_tvusec``) is
    consumed, but the whole layout must be declared because ``proc_pidinfo``
    writes from the start of the struct. ``PROC_PIDTBSDINFO`` fills exactly
    ``sizeof(struct proc_bsdinfo)`` bytes on success, which the reader
    verifies before trusting any field.
    """

    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * MAXCOMLEN),
        ("pbi_name", ctypes.c_char * (2 * MAXCOMLEN)),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


_PROC_BSDINFO_SIZE = ctypes.sizeof(_ProcBsdInfo)


class _ProcessBackend(Protocol):
    """One platform's process-identity queries (selected once, above)."""

    def starttime(self, pid: int) -> int | None:
        """Opaque start-time identity token, or None when unknown/gone."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def shim_starttime(self, pid: int) -> int | None:
        """Token to bake into a wrapped child shim, or None to not wrap it.

        Platforms differ on the unreadable case: Linux preserves its
        historical ``-1`` sentinel (the shim then refuses to supervise),
        while a platform whose shim cannot tolerate a self-kill returns None
        so the argv passes through unwrapped instead of crash-looping.
        """
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def start_epoch(self, pid: int) -> float | None:
        """Approximate the epoch time *pid* started, or None when unknown."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def children(self, pid: int) -> list[int]:
        """Direct child PIDs of *pid* (empty when the platform cannot tell)."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def is_zombie(self, pid: int) -> bool | None:
        """True when *pid* has exited and awaits its parent's reap; None if unknown."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def parent(self, pid: int) -> int | None:
        """The parent PID of *pid* (None when the platform cannot tell)."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour

    def is_postgres(self, pid: int) -> bool | None:
        """True/False when the executable identity is readable; None if not."""
        ...  # pragma: no cover - typing-only stub, no runtime behaviour


class _LinuxProcessBackend:
    """Process identity via ``/proc`` (Linux)."""

    def starttime(self, pid: int) -> int | None:
        """Return STARTTIME (clock ticks since boot, stat field 22).

        ``/proc/<pid>/stat`` embeds the comm field which may contain spaces
        and parentheses, so everything up to the LAST ``)`` is skipped before
        counting fields. Returns None when the process does not exist.
        """
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")  # NOSONAR — pid is int, not user-controlled string
        except (OSError, ValueError):
            return None
        tail = raw.rpartition(")")[2].split()
        # tail[0] is stat field 3 (state); starttime is field 22 → index 19.
        if len(tail) < 20:
            return None
        try:
            return int(tail[19])
        except ValueError:
            return None

    def shim_starttime(self, pid: int) -> int | None:
        # Historical Linux behaviour, unchanged: an unreadable STARTTIME
        # becomes the -1 sentinel, which never matches a live process.
        starttime = self.starttime(pid)
        return -1 if starttime is None else starttime

    def start_epoch(self, pid: int) -> float | None:
        if sys.platform == "win32":  # pragma: no cover - win32 has no /proc or os.sysconf; also lets mypy pass there
            return None
        ticks = self.starttime(pid)
        if ticks is None:
            return None
        try:
            uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
            hz = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError):
            return None
        if hz <= 0:
            return None
        return time.time() - uptime + ticks / hz

    def children(self, pid: int) -> list[int]:
        try:
            raw = Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="ascii")
        except (OSError, ValueError):
            return []
        try:
            return [int(token) for token in raw.split()]
        except ValueError:
            return []

    def is_zombie(self, pid: int) -> bool | None:
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")  # NOSONAR — pid is int, not user-controlled string
        except (OSError, ValueError):
            return None
        tail = raw.rpartition(")")[2].split()
        if not tail:
            return None
        return tail[0] in {"Z", "X"}

    def parent(self, pid: int) -> int | None:
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")  # NOSONAR — pid is int, not user-controlled string
        except (OSError, ValueError):
            return None
        tail = raw.rpartition(")")[2].split()
        # tail[0] is stat field 3 (state); PPID is field 4 -> index 1.
        if len(tail) < 2:
            return None
        try:
            return int(tail[1])
        except ValueError:
            return None

    def is_postgres(self, pid: int) -> bool | None:
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
        except PermissionError:
            return None
        except OSError:
            return False
        return any(part.endswith(b"postgres") for part in cmdline if part)


@functools.lru_cache(maxsize=1)
def _load_libproc() -> Any | None:
    """Load ``libproc`` once; None when it (or a needed symbol) is unavailable.

    ``ctypes.util.find_library`` is tried first (it resolves the dyld shared
    cache path), then the bare dylib name. A library that loads but lacks the
    three symbols is treated as unavailable — every caller then answers
    "unknown" rather than raising.
    """
    candidates = [candidate for candidate in (ctypes.util.find_library("proc"), "libproc.dylib") if candidate]
    for candidate in candidates:
        try:
            lib: Any = ctypes.CDLL(candidate, use_errno=True)
            lib.proc_pidinfo.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            lib.proc_pidinfo.restype = ctypes.c_int
            lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            lib.proc_pidpath.restype = ctypes.c_int
            lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            lib.proc_listchildpids.restype = ctypes.c_int
            return lib
        except (OSError, AttributeError):
            continue
    return None


class _DarwinProcessBackend:
    """Process identity via libproc (macOS) — the /proc equivalent.

    ``proc_pidinfo(PROC_PIDTBSDINFO)`` carries ``pbi_start_tvsec`` /
    ``pbi_start_tvusec``: the same "when did this process start" fact as
    /proc's stat field 22, and what makes PID-reuse detection possible
    without /proc. ``proc_pidpath`` names the executable (the
    ``_is_postgres_process`` equivalent) and ``proc_listchildpids`` lists
    direct children.
    """

    def starttime(self, pid: int) -> int | None:
        info = self._bsdinfo(pid)
        if info is None:
            return None
        # Microseconds fit well inside the decimal multiplier, so the token is
        # injective over (seconds, microseconds) and stable for one process.
        return int(info.pbi_start_tvsec) * 1_000_000 + int(info.pbi_start_tvusec)

    def shim_starttime(self, pid: int) -> int | None:
        # No -1 sentinel on darwin: a shim that cannot verify its parent
        # would kill the service it just spawned on the first watchdog tick,
        # so an unreadable identity means "do not wrap".
        return self.starttime(pid)

    def start_epoch(self, pid: int) -> float | None:
        info = self._bsdinfo(pid)
        if info is None:
            return None
        return float(info.pbi_start_tvsec) + int(info.pbi_start_tvusec) / 1_000_000

    def children(self, pid: int) -> list[int]:
        lib = _load_libproc()
        if lib is None:
            return []
        buffer = (ctypes.c_int * _PROC_CHILDREN_CAPACITY)()
        try:
            count = int(lib.proc_listchildpids(pid, buffer, ctypes.sizeof(buffer)))
        except OSError:
            return []
        if count <= 0:
            return []
        return [int(buffer[index]) for index in range(min(count, _PROC_CHILDREN_CAPACITY)) if int(buffer[index]) > 0]

    def is_zombie(self, pid: int) -> bool | None:
        lib = _load_libproc()
        if lib is None:
            return None
        info = _ProcBsdInfo()
        ctypes.set_errno(0)
        try:
            written = int(lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.pointer(info), _PROC_BSDINFO_SIZE))
        except OSError:
            return None
        if written == _PROC_BSDINFO_SIZE:
            # bsd/sys/proc.h: SZOMB == 5 (exited, awaiting the parent's reap).
            return int(info.pbi_status) == _PROC_STATUS_ZOMBIE
        # libproc refuses a ZOMBIE with ESRCH: from its point of view the
        # process no longer exists, which is exactly the "has exited" answer.
        return ctypes.get_errno() == errno.ESRCH

    def parent(self, pid: int) -> int | None:
        info = self._bsdinfo(pid)
        if info is None:
            return None
        return int(info.pbi_ppid)

    def is_postgres(self, pid: int) -> bool | None:
        lib = _load_libproc()
        if lib is None:
            return None
        buffer = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
        try:
            length = int(lib.proc_pidpath(pid, buffer, _PROC_PIDPATHINFO_MAXSIZE))
        except OSError:
            return None
        if length <= 0:
            # The executable path is unknowable (permission denied, or the
            # process raced away). Never answer False here: reconciliation
            # would then delete a live foreign postmaster's pidfile.
            return None
        path = buffer.value
        return path.rsplit(b"/", 1)[-1] == b"postgres"

    @staticmethod
    def _bsdinfo(pid: int) -> _ProcBsdInfo | None:
        lib = _load_libproc()
        if lib is None:
            return None
        info = _ProcBsdInfo()
        try:
            written = int(lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.pointer(info), _PROC_BSDINFO_SIZE))
        except OSError:
            return None
        # ``proc_pidinfo`` returns the bytes written, or 0 on failure. A short
        # write means the struct layout did not match the kernel's — the
        # identity is then genuinely unknown, never half-trusted.
        if written != _PROC_BSDINFO_SIZE:
            return None
        return info


_PROCESS_BACKENDS: dict[str, _ProcessBackend] = {
    "linux": _LinuxProcessBackend(),
    "darwin": _DarwinProcessBackend(),
}


def _process_backend() -> _ProcessBackend | None:
    """The ONE place ``sys.platform`` selects a /proc or libproc backend.

    ``None`` means no /proc/libproc backend exists for this platform (Windows).
    Callers then keep their "unknown" contract; the one exception is
    :func:`read_proc_starttime`, which falls back to the Windows creation-time
    identity in :mod:`farna.launcher.win_lock`; see FAR-2346.

    The Windows arm answers through the Windows supervision seam instead: the
    creation-time identity comes from :mod:`farna.launcher.win_lock`, and
    children/parent/start-epoch/postgres identity come from
    :func:`_windows_process_table`, :func:`_windows_start_epoch` and
    :func:`_windows_is_postgres`. The shim decision deliberately
    still reads only this backend, so Windows passes its children through
    UNWRAPPED (the Job Object owns their death).
    """
    return _PROCESS_BACKENDS.get(sys.platform)


def read_proc_starttime(pid: int) -> int | None:
    """Return an opaque start-time identity token for *pid* (None = unknown).

    Linux reads ``/proc/<pid>/stat`` field 22 (clock ticks since boot); macOS
    reads ``pbi_start_tvsec``/``pbi_start_tvusec`` from
    ``proc_pidinfo(PROC_PIDTBSDINFO)``; Windows reads the process creation time
    via ``GetProcessTimes``; see FAR-2346. Each is stable for one process and
    changes when the PID is recycled, so equality is the "same process" test.
    """
    backend = _process_backend()
    if backend is None:
        # Windows has no /proc/libproc backend for children/parents yet, but it
        # does have a creation-time identity, so the holder record and the
        # PID-reuse guard are meaningful there; see FAR-2346. An unreadable
        # identity keeps the documented "unknown" contract: this is a
        # best-effort read, so it degrades to None with a log, never a crash.
        if sys.platform == "win32":
            try:
                return win_lock.process_starttime(pid)
            except win_lock.WindowsMutexError as exc:
                _log.debug("supervisor.process_identity_unavailable pid=%s error=%s", pid, exc)
                return None
        return None
    return backend.starttime(pid)


def _children_of(pid: int) -> list[int]:
    """Direct child PIDs of *pid* (empty when the platform cannot tell)."""
    backend = _process_backend()
    if backend is not None:
        return backend.children(pid)
    if sys.platform == "win32":
        return [child for child, parent in _windows_process_table() if parent == pid]
    return []


def _parent_of(pid: int) -> int | None:
    """The parent PID of *pid* (None when the platform cannot tell)."""
    backend = _process_backend()
    if backend is not None:
        return backend.parent(pid)
    if sys.platform == "win32":
        for child, parent in _windows_process_table():
            if child == pid:
                return parent
        return None
    return None


# ---------------------------------------------------------------------------
# Platform seam — Windows supervision (Job Objects, process tree, teardown)
# ---------------------------------------------------------------------------
#
# POSIX owns child death with process groups (``setpgrp``) and, for the SAQ
# children, ``PR_SET_PDEATHSIG``. Windows has neither: there is no process
# group that survives the parent and no parent-death signal. The equivalent
# "kill the whole tree when the launcher dies" primitive is a JOB OBJECT created
# with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``: the kernel terminates every
# member the instant the last handle closes, which a shortcut close or a
# launcher crash does for us. Console Ctrl-C / Ctrl-Break is owned by the C
# launcher, which forwards the event to the Python child's process group as a
# ``CTRL_BREAK_EVENT`` so the child's ordered shutdown path runs.
#
# Every Win32 call goes through ONE seam (:func:`_windows_supervision`) so the
# reconciliation / teardown STATE MACHINE — the descendant walk, the identity
# check, the job lifecycle — is driven on Linux against a fake, exactly as
# ``win_lock`` drives the named-mutex state machine. Importing this module on
# Linux never touches a real Win32 symbol: the concrete adapter is built lazily
# and only when a caller is already on Windows.

#: Seconds between the Win32 FILETIME epoch (1601-01-01) and the Unix epoch.
_FILETIME_EPOCH_OFFSET = 11_644_473_600.0
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002


class WindowsSupervisionError(RuntimeError):
    """Raised when a Windows supervision primitive cannot be used."""


class _IoCounters(ctypes.Structure):
    """``IO_COUNTERS`` (winnt.h) — the tail of the extended job limit struct."""

    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _BasicLimitInformation(ctypes.Structure):
    """``JOBOBJECT_BASIC_LIMIT_INFORMATION`` (winnt.h)."""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION`` (winnt.h)."""

    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ProcessEntry32W(ctypes.Structure):
    """``PROCESSENTRY32W`` (tlhelp32.h) — one Toolhelp process-table row."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_int),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


#: Keeps every registered console-control callback wrapper alive for the whole
#: process. A CFUNCTYPE object that is garbage-collected while Windows still
#: holds its pointer crashes the interpreter on the next console event.
_CONSOLE_HANDLER_KEEPALIVE: list[Any] = []

#: ``(HANDLE)-1`` at the platform pointer width. A ``c_void_p`` restype renders
#: a Win32 ``INVALID_HANDLE_VALUE`` failure as this *unsigned* integer (only a
#: NULL handle becomes ``None``), so e.g. the Toolhelp32 failure guard must
#: compare against it rather than the signed ``-1`` the real binding never emits.
_INVALID_HANDLE_VALUE: int = ctypes.c_void_p(-1).value  # type: ignore[assignment]


class _WindowsSupervision:
    """Thin ctypes wrappers over the Win32 supervision primitives (Windows only).

    Only the OS calls live here; every decision (which pid is a descendant of
    which, whether an identity is current, when the job closes) stays in
    ordinary module functions so the state machine is exercised on Linux
    against :func:`_windows_supervision`'s fake. Constructing this on a
    non-Windows host raises — the seam is only ever built on Windows.
    """

    def __init__(self, kernel32: Any | None = None) -> None:
        # The optional ``kernel32`` is the test seam: a fake Win32 object with
        # the same camelCase methods exercises every method below on Linux,
        # exactly as ``win_lock`` drives its state machine through FakeKernel32.
        if kernel32 is not None:
            self._kernel32 = kernel32
            return
        if not hasattr(ctypes, "WinDLL"):
            raise WindowsSupervisionError("Windows Job Object supervision is only available on Windows")
        bound: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        binding = (
            ("CreateJobObjectW", ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_wchar_p]),
            ("SetInformationJobObject", ctypes.c_int, [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]),
            ("AssignProcessToJobObject", ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
            ("TerminateJobObject", ctypes.c_int, [ctypes.c_void_p, ctypes.c_uint32]),
            ("OpenProcess", ctypes.c_void_p, [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]),
            ("TerminateProcess", ctypes.c_int, [ctypes.c_void_p, ctypes.c_uint32]),
            ("CloseHandle", ctypes.c_int, [ctypes.c_void_p]),
            ("CreateToolhelp32Snapshot", ctypes.c_void_p, [ctypes.c_uint32, ctypes.c_uint32]),
            ("Process32FirstW", ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
            ("Process32NextW", ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
            ("QueryFullProcessImageNameW", ctypes.c_int, [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_void_p]),
            ("SetConsoleCtrlHandler", ctypes.c_int, [ctypes.c_void_p, ctypes.c_int]),
        )
        for name, restype, argtypes in binding:
            function = getattr(bound, name)
            function.restype = restype
            function.argtypes = argtypes
        self._kernel32 = bound

    def _last_error(self) -> int:
        return windows_last_error()

    def create_job(self) -> int:
        """Create an unnamed Job Object; return its handle (raises on failure)."""
        # ``c_void_p`` hands a NULL handle back as ``None``; ``int(None)`` would
        # raise TypeError before the ``if not handle`` guard could convert it
        # into the documented WindowsSupervisionError. Coerce to int only after
        # the guard proves the handle is non-NULL.
        handle = self._kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise WindowsSupervisionError(f"CreateJobObjectW failed (winerror {self._last_error()})")
        return int(handle)

    def bind_kill_on_close(self, job: int) -> None:
        """Set ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so the tree dies with us."""
        limits = _ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = int(self._kernel32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(limits), ctypes.sizeof(limits)))
        if not ok:
            raise WindowsSupervisionError(f"SetInformationJobObject failed (winerror {self._last_error()})")

    def assign_process(self, job: int, pid: int) -> None:
        """Put *pid* in *job* (raises when the process cannot be opened/assigned)."""
        handle = self._kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not handle:
            raise WindowsSupervisionError(f"OpenProcess({pid}) failed (winerror {self._last_error()})")
        try:
            if not int(self._kernel32.AssignProcessToJobObject(job, handle)):
                raise WindowsSupervisionError(f"AssignProcessToJobObject({pid}) failed (winerror {self._last_error()})")
        finally:
            self._kernel32.CloseHandle(handle)

    def terminate_job(self, job: int) -> None:
        """Terminate every process in *job*."""
        self._kernel32.TerminateJobObject(job, 1)

    def close_handle(self, handle: int) -> None:
        """Close a kernel handle (closing the job handle triggers kill-on-close)."""
        if handle:
            self._kernel32.CloseHandle(handle)

    def terminate_process(self, pid: int) -> None:
        """TerminateProcess *pid* (the SIGKILL equivalent); a gone pid is a no-op."""
        handle = self._kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if not handle:
            return
        try:
            self._kernel32.TerminateProcess(handle, 1)
        finally:
            self._kernel32.CloseHandle(handle)

    def process_table(self) -> list[tuple[int, int]]:
        """A ``(pid, parent_pid)`` snapshot of every process (Toolhelp32)."""
        snapshot = self._kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            raise WindowsSupervisionError(f"CreateToolhelp32Snapshot failed (winerror {self._last_error()})")
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            table: list[tuple[int, int]] = []
            if not int(self._kernel32.Process32FirstW(snapshot, ctypes.byref(entry))):
                return table
            while True:
                table.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID)))
                if not int(self._kernel32.Process32NextW(snapshot, ctypes.byref(entry))):
                    break
            return table
        finally:
            self._kernel32.CloseHandle(snapshot)

    def image_name(self, pid: int) -> str | None:
        """The executable path of *pid* (None when it cannot be read)."""
        handle = self._kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buffer = ctypes.create_unicode_buffer(32_768)
            size = ctypes.c_uint32(len(buffer))
            if not int(self._kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))):
                return None
            return buffer.value or None
        finally:
            self._kernel32.CloseHandle(handle)

    def install_console_ctrl_handler(self, handler: Callable[[int], bool]) -> None:
        """Register *handler* for Ctrl-C / Ctrl-Break console control events.

        The callback returns True to claim the event or False to let the next
        handler (Python's own SIGINT trampoline, then the default terminator)
        see it. The CFUNCTYPE wrapper is kept alive in
        :data:`_CONSOLE_HANDLER_KEEPALIVE`: a garbage-collected callback would
        crash the interpreter on the next console event.
        """
        winfunc = getattr(ctypes, "WINFUNCTYPE", None)
        if winfunc is None:
            raise WindowsSupervisionError("console control handlers are only available on Windows")
        callback = winfunc(ctypes.c_int, ctypes.c_uint32)(handler)
        if not int(self._kernel32.SetConsoleCtrlHandler(callback, True)):
            raise WindowsSupervisionError(f"SetConsoleCtrlHandler failed (winerror {self._last_error()})")
        _CONSOLE_HANDLER_KEEPALIVE.append(callback)


#: The lazily-built concrete adapter. Tests replace :func:`_windows_supervision`
#: with a fake, so this sentinel stays None on Linux.
_WINDOWS_SUPERVISION: _WindowsSupervision | None = None


def _windows_supervision() -> _WindowsSupervision:
    """The single Windows-supervision OS-call seam (tests replace this)."""
    global _WINDOWS_SUPERVISION
    if _WINDOWS_SUPERVISION is None:
        _WINDOWS_SUPERVISION = _WindowsSupervision()
    return _WINDOWS_SUPERVISION


def _windows_process_table() -> list[tuple[int, int]]:
    """The current ``(pid, parent_pid)`` table (empty when unavailable).

    A snapshot that cannot be taken is logged and read as "no children known":
    reconciliation stays a best-effort path that never crashes the launcher.
    """
    try:
        return _windows_supervision().process_table()
    except WindowsSupervisionError as exc:
        _log.debug("supervisor.windows_process_table_unavailable error=%s", exc)
        return []


def _windows_start_epoch(pid: int) -> float | None:
    """Approximate the epoch *pid* started, from its creation FILETIME."""
    try:
        token = win_lock.process_starttime(pid)
    except win_lock.WindowsMutexError as exc:
        # Best-effort identity read: an unavailable Win32 seam degrades to
        # "unknown", never a crash (the documented contract of this helper).
        _log.debug("supervisor.windows_start_epoch_unavailable pid=%s error=%s", pid, exc)
        return None
    if token is None:
        return None
    return token / 10_000_000.0 - _FILETIME_EPOCH_OFFSET


def _windows_is_postgres(pid: int) -> bool | None:
    """True/False when the executable identity is readable; None if not."""
    try:
        name = _windows_supervision().image_name(pid)
    except WindowsSupervisionError:
        return None
    if name is None:
        return None
    return name.replace("/", "\\").rsplit("\\", 1)[-1].lower() in {"postgres", "postgres.exe"}


# The supervisor's process-global kill-on-close Job Object. A single handle is
# kept for the process lifetime so the kernel's kill-on-close fires when the
# launcher dies (a crash closes the handle for us). Guarded by a lock because a
# spawn from the monitor thread races the first assignment.
_JOB_LOCK = threading.Lock()
_LAUNCHER_JOB: int | None = None


def _launcher_job() -> int:
    """The supervisor's kill-on-close Job Object, created on first use."""
    global _LAUNCHER_JOB
    with _JOB_LOCK:
        if _LAUNCHER_JOB is None:
            supervision = _windows_supervision()
            job = supervision.create_job()
            supervision.bind_kill_on_close(job)
            _LAUNCHER_JOB = job
        return _LAUNCHER_JOB


def _assign_child_to_launcher_job(pid: int) -> None:
    """Put a freshly spawned child in the kill-on-close Job (best effort + log).

    Assignment can legitimately fail (the child may already sit in a
    non-nestable job on a locked-down host), so a failure is logged and the
    spawn continues: explicit teardown still kills the child, and the Job is
    only the durable "launcher died" backstop — never the only kill.
    """
    try:
        _windows_supervision().assign_process(_launcher_job(), pid)
    except WindowsSupervisionError as exc:
        _log.warning("supervisor.job_assign_failed pid=%s error=%s", pid, exc)


def _release_launcher_job(*, terminate: bool) -> None:
    """Terminate (kill the tree) and/or close the Job Object (idempotent)."""
    global _LAUNCHER_JOB
    with _JOB_LOCK:
        job = _LAUNCHER_JOB
        if job is None:
            return
        supervision = _windows_supervision()
        try:
            if terminate:
                supervision.terminate_job(job)
        except WindowsSupervisionError as exc:
            _log.warning("supervisor.job_terminate_failed error=%s", exc)
        finally:
            # Closing the last handle triggers kill-on-close, so even the
            # terminate=False path (ordered teardown already ran) reaps stragglers.
            supervision.close_handle(job)
            _LAUNCHER_JOB = None


def _terminate_pid_quietly(pid: int) -> None:
    """TerminateProcess *pid* on Windows, ignoring races (the SIGKILL equivalent)."""
    with contextlib.suppress(WindowsSupervisionError):
        _windows_supervision().terminate_process(pid)


def _install_console_ctrl_handler(handler: Callable[[int], bool]) -> bool:
    """Register a Windows console control handler through the seam.

    Returns True once the handler is installed, False (with a warning) when it
    could not be — a console-handler failure must never stop the launcher
    booting, because the C launcher's own handler and the Job Object remain.
    """
    try:
        _windows_supervision().install_console_ctrl_handler(handler)
        return True
    except WindowsSupervisionError as exc:
        _log.warning("supervisor.console_ctrl_handler_unavailable error=%s", exc)
        return False


def _signal_windows_child(process: ChildProcess) -> None:
    """Signal a Windows child's process GROUP, or terminate it as a fallback.

    A child is spawned ``CREATE_NEW_PROCESS_GROUP`` (see
    :func:`_default_spawner`), so ``CTRL_BREAK_EVENT`` targeted at its pid
    reaches the whole group and lets a console-aware service (postgres, redis)
    shut down gracefully. When the group id is not deliverable (or the host
    declines the generated event) the child is terminated directly so the
    teardown still makes progress; the Job Object is the last-resort backstop.
    """
    ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
    if ctrl_break is not None:
        try:
            os.kill(process.pid, ctrl_break)
            return
        except OSError:
            pass
    with contextlib.suppress(OSError):
        process.terminate()
    _terminate_pid_quietly(process.pid)


# How often teardown polls for a descendant that must die (real elapsed time,
# not the supervisor's injected clock: this runs during shutdown, bounded by
# the shutdown grace knob).
_ORPHAN_REAP_POLL_SECONDS = 0.05
# A supervised child is a shim + its service; recurse a little to catch a
# service that wraps its own helper, but never walk the whole process tree.
_DESCENDANT_DEPTH = 3


def _descendant_identities(pid: int, *, max_depth: int = _DESCENDANT_DEPTH) -> list[ProcessIdentity]:
    """Identity-carrying descendants of *pid* (shallowest first, bounded)."""
    found: list[ProcessIdentity] = []
    seen = {pid}
    frontier = [pid]
    for _ in range(max_depth):
        next_frontier: list[int] = []
        for parent in frontier:
            for child_pid in _children_of(parent):
                if child_pid in seen:
                    continue
                seen.add(child_pid)
                found.append(ProcessIdentity(pid=child_pid, starttime=read_proc_starttime(child_pid)))
                next_frontier.append(child_pid)
        if not next_frontier:
            break
        frontier = next_frontier
    return found


def _identity_is_current(identity: ProcessIdentity) -> bool:
    """Is the SAME process (pid + start time) still running?

    An unreadable identity token degrades to a liveness check: never claim a
    live unknown-identity process is gone, and never signal a recycled one.
    """
    if not _pid_alive(identity.pid):
        return False
    if identity.starttime is None:
        return True
    current = read_proc_starttime(identity.pid)
    if current is None:
        return True
    return current == identity.starttime


def _kill_quietly(pid: int) -> None:
    """SIGKILL *pid*, ignoring 'already gone' and permission races.

    ``signal.SIGKILL`` does not exist on Windows, whose SIGKILL equivalent is
    ``TerminateProcess`` reached through the supervision seam.
    """
    if sys.platform == "win32":
        _terminate_pid_quietly(pid)
        return
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Child shim (owns death detection)
# ---------------------------------------------------------------------------


def child_shim_argv(argv: list[str], *, parent_pid: int | None = None) -> list[str]:
    """Wrap *argv* in the child-shim invocation (the supervisor's spawn unit).

    The shim process is the direct parent of the real service process; it
    watches the launcher (its own parent) and kills the service when the
    launcher dies — PID-reuse safe via the start-time identity comparison.
    The shim is viable wherever a process-identity backend exists: Linux
    (/proc STARTTIME) and macOS (libproc ``proc_pidinfo``). Every other
    platform — and a backend that cannot read this process's identity — has
    no way to tell a live launcher from a recycled PID, so the argv passes
    through UNWRAPPED rather than wrapping a shim that would kill the service
    it just spawned. Windows owns child death with a kill-on-close Job Object
    instead, so it too passes through unwrapped.
    """
    backend = _process_backend()
    if backend is None:
        return list(argv)
    parent = os.getpid() if parent_pid is None else parent_pid
    starttime = backend.shim_starttime(parent)
    if starttime is None:
        _log.warning("supervisor.shim_identity_unreadable pid=%s — spawn unwrapped", parent)
        return list(argv)
    return [
        sys.executable,
        # -B from the first import: the shim runs inside the signed bundle, and
        # a child interpreter does not inherit the parent's bytecode flag.
        "-B",
        "-m",
        "farna.launcher.supervisor",
        "child-shim",
        "--parent-pid",
        str(parent),
        "--parent-starttime",
        str(starttime),
        "--",
        *argv,
    ]


def _child_shim_pythonpath() -> str:
    """Return only the relocated bundle paths needed to import the shim.

    The launcher deliberately scrubs the caller's ``PYTHONPATH`` before boot,
    and bundled service environments must not inherit it.  The shim is still
    started with the bundled interpreter, so it needs a trusted path back to
    this checkout in order to import ``farna.launcher.supervisor`` after the
    service environment has been reduced to its allowlist.
    """
    source_root = Path(__file__).resolve().parents[2]
    backend_root = source_root.parent
    site_package_roots = [path for pattern in ("lib/python*/site-packages", "Lib/site-packages") for path in backend_root.joinpath(".venv").glob(pattern) if path.is_dir()]
    return os.pathsep.join(str(path) for path in [source_root, *site_package_roots])


def _child_shim_env(env: dict[str, str] | None) -> dict[str, str]:
    """Build the shim environment without forwarding caller-controlled paths.

    ``PYTHONHOME`` is recomputed from this interpreter (never inherited): the
    launcher scrubs the caller's value at startup, and without it the bundled
    ``runtime/bin/python3.exe`` resolves its stdlib against the install root
    instead of ``runtime/python`` — ``ModuleNotFoundError: No module named
    'encodings'``. The shim's own child inherits this env.
    """
    shim_env = dict(os.environ) if env is None else dict(env)
    shim_env["PYTHONPATH"] = _child_shim_pythonpath()
    shim_env["PYTHONHOME"] = sys.base_prefix
    return shim_env


def _shim_should_abandon(
    *,
    recorded_starttime: int,
    current_starttime: int | None,
) -> bool:
    """True when the launcher (shim's parent) is gone or was PID-reused."""
    if current_starttime is None:
        return True
    return current_starttime != recorded_starttime


def _parse_shim_argv(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse the shim's own options and split off the child argv.

    argparse's REMAINDER positional mis-parses when optionals follow a
    positional, so split the child argv off on the first "--" ourselves and
    parse only the shim's own options.
    """
    parser = argparse.ArgumentParser(prog="modulo-child-shim", add_help=False)
    parser.add_argument("child_shim")
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--parent-starttime", type=int, required=True)
    dash = argv.index("--") if "--" in argv else len(argv)
    return parser.parse_args(argv[:dash]), argv[dash + 1 :]


def _make_forward_signal(
    shutting_down: threading.Event,
    child_holder: list[subprocess.Popen[bytes]],
) -> Callable[[int, object], None]:
    """Build the ONE SIGTERM+SIGINT handler, installed before the spawn.

    A signal arriving in the spawn window must not kill the shim by default
    action. The group signal already reached the service; a signal aimed at
    THIS pid only (not the group) is forwarded on SIGTERM.
    """

    def _forward_signal(signum: int, _frame: object) -> None:
        shutting_down.set()
        if signum == signal.SIGTERM and child_holder:
            with contextlib.suppress(OSError):
                os.kill(child_holder[0].pid, signal.SIGTERM)

    return _forward_signal


def _kill_child_and_abandon(child_proc: subprocess.Popen[bytes]) -> int:
    """Kill + reap the service, then return the shim's abandon exit code."""
    try:
        child_proc.kill()
        child_proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return 2


def _drain_shim_child(child_proc: subprocess.Popen[bytes]) -> int:
    """Wait for a shutting-down service; SIGKILL it if the grace expires."""
    try:
        return child_proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        child_proc.kill()
        return child_proc.wait(timeout=5)


def _abandon_orphaned_shim(
    child_proc: subprocess.Popen[bytes],
    *,
    parent_pid: int,
    kill_group: bool,
) -> int:
    """The supervisor is gone: kill + reap the service, then leave.

    The portable parent check and the start-time watchdog share this exit so
    the service teardown is identical either way. Only the portable branch
    kills the shim's process group: that branch proves the watched pid was
    this shim's real parent (see :func:`_shim_watch_loop`), so the group is
    private and taking it down reaches any service descendants. The start-time
    watchdog keeps its original contract — reap the direct service, return 2 —
    because it also serves a harness that hands the shim a synthetic watched
    pid whose group the shim does not own.
    """
    _log.warning(
        "supervisor.shim_parent_gone parent_pid=%s actual_ppid=%s — killing service and exiting",
        parent_pid,
        os.getppid(),
    )
    code = _kill_child_and_abandon(child_proc)
    if kill_group:
        parent_liveness.terminate_own_process_group()
    return code


@dataclass
class _ShimWatch:
    """Mutable deadline state for :func:`_shim_watch_loop`.

    ``watch_liveness`` is True only for a DECLARED supervision (the shim's
    environment names the supervisor pid) when this shim owns its process
    group, so a direct launch, or a harness handing the shim a stand-in pid,
    never runs the portable branch.
    """

    watch_liveness: bool
    next_liveness: float = 0.0
    next_watchdog: float = 0.0


def _shim_owns_process_group() -> bool:
    """True when this shim is its own session leader (a private group to kill)."""
    return hasattr(os, "getsid") and os.getsid(0) == os.getpid()


def _shim_liveness_exit(
    child_proc: subprocess.Popen[bytes],
    *,
    parent_pid: int,
    expected_parent: int,
) -> int | None:
    """Abandon if the DECLARED parent is gone or was replaced; else None."""
    if parent_liveness.parent_is_alive(expected_parent):
        return None
    return _abandon_orphaned_shim(child_proc, parent_pid=parent_pid, kill_group=True)


def _shim_watchdog_exit(
    child_proc: subprocess.Popen[bytes],
    *,
    parent_pid: int,
    recorded_starttime: int,
) -> int | None:
    """Abandon on the PID-reuse-safe STARTTIME watchdog firing; else None."""
    current_starttime = read_proc_starttime(parent_pid)
    if not _shim_should_abandon(recorded_starttime=recorded_starttime, current_starttime=current_starttime):
        return None
    return _abandon_orphaned_shim(child_proc, parent_pid=parent_pid, kill_group=False)


def _shim_liveness_step(
    child_proc: subprocess.Popen[bytes],
    state: _ShimWatch,
    *,
    parent_pid: int,
    expected_parent: int | None,
    now: float,
) -> int | None:
    """Run the portable liveness check when it is due; return an exit code or None."""
    if expected_parent is None or not state.watch_liveness or now < state.next_liveness:
        return None
    state.next_liveness = now + parent_liveness.DEFAULT_POLL_SECONDS
    return _shim_liveness_exit(child_proc, parent_pid=parent_pid, expected_parent=expected_parent)


def _shim_watchdog_step(
    child_proc: subprocess.Popen[bytes],
    state: _ShimWatch,
    *,
    parent_pid: int,
    recorded_starttime: int,
    now: float,
) -> int | None:
    """Run the STARTTIME watchdog when it is due; return an exit code or None."""
    if now < state.next_watchdog:
        return None
    state.next_watchdog = now + SHIM_POLL_SECONDS
    return _shim_watchdog_exit(child_proc, parent_pid=parent_pid, recorded_starttime=recorded_starttime)


def _shim_watch_step(
    child_proc: subprocess.Popen[bytes],
    state: _ShimWatch,
    *,
    parent_pid: int,
    expected_parent: int | None,
    recorded_starttime: int,
    shutting_down: threading.Event,
) -> int | None:
    """One non-blocking supervision tick; return an exit code or None to continue."""
    code = child_proc.poll()
    if code is not None:
        return code
    now = time.monotonic()
    liveness_exit = _shim_liveness_step(child_proc, state, parent_pid=parent_pid, expected_parent=expected_parent, now=now)
    if liveness_exit is not None:
        return liveness_exit
    watchdog_exit = _shim_watchdog_step(child_proc, state, parent_pid=parent_pid, recorded_starttime=recorded_starttime, now=now)
    if watchdog_exit is not None:
        return watchdog_exit
    if shutting_down.is_set():
        return _drain_shim_child(child_proc)
    return None


def _shim_watch_loop(
    child_proc: subprocess.Popen[bytes],
    *,
    parent_pid: int,
    recorded_starttime: int,
    shutting_down: threading.Event,
    expected_parent: int | None = None,
) -> int:
    """Poll the launcher's liveness / STARTTIME / child exit until return.

    Two launcher signals are checked:

    * the portable ``getppid``/``kill(0)`` check every second
      (:mod:`farna.launcher.parent_liveness`) — immediate on reparenting, and
      the reason a shim whose supervisor was stopped mid-start cannot leave a
      service behind. It runs only for a DECLARED supervision
      (``expected_parent`` is not None, i.e. the supervisor set the env var) when
      this shim owns its process group — the supervisor's spawn shape. A direct
      launch, or a harness that hands the shim a stand-in pid (the
      ``test_orphan_is_reaped_when_its_launcher_dies`` shape), has no declared
      parent to check and is covered by the STARTTIME watchdog;
    * the PID-reuse-safe STARTTIME comparison every couple of seconds, the
      original ADR 031 watchdog, which covers both the harness shape and a
      parent that died before this loop's first tick.
    """
    state = _ShimWatch(watch_liveness=expected_parent is not None and _shim_owns_process_group())
    while True:
        exit_code = _shim_watch_step(
            child_proc,
            state,
            parent_pid=parent_pid,
            expected_parent=expected_parent,
            recorded_starttime=recorded_starttime,
            shutting_down=shutting_down,
        )
        if exit_code is not None:
            return exit_code
        time.sleep(0.05)


def child_shim_main(argv: list[str]) -> int:
    """Run the child shim: supervise the launcher, carry the service process.

    Behaviour (ADR 031 Decision 5):

    * spawns the service and does NOT swallow group signals: the launcher
      signals the shim's process group, so both shim and service receive it;
      the shim stays alive just long enough to reap the service and propagates
      its exit code (a lone SIGTERM to the shim pid is forwarded to the
      service for the direct-kill edge);
    * deliberately does NOT arm ``PR_SET_PDEATHSIG`` against the supervisor. If it
      did, a SIGKILL of the supervisor would take the shim down in the kernel
      before the portable watcher below could run, and the service's group kill
      — the only teardown that reaches the non-self-arming children (postgres,
      redis) — would never fire, so a spawned service would survive its dead
      supervisor. The shim therefore outlives a dead supervisor by ~one poll,
      then its watcher killpgs the private group (service included) and exits.
      The self-arm lives only in the SAQ children, which arm against this shim,
      so their kernel death cannot strand another process. The spawn seam
      deliberately does NOT use ``preexec_fn`` (unsafe from a multi-threaded
      parent);
    * re-declares the same variable as its OWN pid for the service it spawns,
      so the service arms against the shim rather than guessing from
      ``getppid()``;
    * polls the launcher's STARTTIME at most every 2 s; a missing or changed
      STARTTIME (parent death or PID reuse) kills the service and exits;
    * polls the portable parent-liveness check (``getppid``/``kill(0)``) every
      second while it owns this session AND a parent is declared, so a
      supervisor stopped mid-start cannot leave the service bound to its port
      (FAR-3115);
    * exits with the service's exit code so the supervisor's crash bookkeeping
      sees the real failure.
    """
    ns, child_argv = _parse_shim_argv(argv)
    if not child_argv:
        _log.error("shim.no_child_argv")
        return 2
    expected_parent = parent_liveness.supervised_parent_from_env()
    shutting_down = threading.Event()
    child_holder: list[subprocess.Popen[bytes]] = []
    signal.signal(signal.SIGTERM, _make_forward_signal(shutting_down, child_holder))
    signal.signal(signal.SIGINT, _make_forward_signal(shutting_down, child_holder))
    child_env = dict(os.environ)
    if not child_argv or not Path(child_argv[0]).name.startswith("python"):
        child_env.pop("PYTHONPATH", None)
    # Declare supervision for the service: it should see THIS shim as parent.
    child_env[env_contract.SUPERVISED_PARENT_ENV] = str(os.getpid())
    child_proc = subprocess.Popen(  # noqa: S603 — argv built by the supervisor, never shell  # NOSONAR — supervisor-built argv, not user input
        child_argv,
        env=child_env,
    )
    child_holder.append(child_proc)
    return _shim_watch_loop(
        child_proc,
        parent_pid=ns.parent_pid,
        recorded_starttime=ns.parent_starttime,
        shutting_down=shutting_down,
        expected_parent=expected_parent,
    )


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------


@dataclass
class ChildSpec:
    """What the supervisor needs to own one child service."""

    name: str
    argv_builder: Callable[[], list[str]]
    # The probe answers True (healthy), False (unhealthy) or
    # ProbeOutcome.UNAVAILABLE (tool failure — never terminate on it).
    probe: Callable[[], bool | ProbeOutcome] | None = None
    start_condition: Callable[[], bool] | None = None
    env_builder: Callable[[dict[str, str]], dict[str, str]] | None = None
    # Optional working directory for the spawned child. None keeps the
    # launcher's own cwd. The bundled MSYS2 Redis server needs it on Windows:
    # its runtime cannot open an absolute Windows path handed in argv, so the
    # config is passed by bare filename and resolved against this cwd
    # (see entry._redis_child).
    cwd_builder: Callable[[], str | Path] | None = None
    shutdown_priority: int = 100
    # First teardown signal (SIGINT = PG fast shutdown); escalated to
    # SIGTERM then SIGKILL.
    teardown_signal: int = int(signal.SIGTERM)
    escalate_signal: int | None = int(signal.SIGTERM)
    # Optional longer first-phase wait (Postgres fast shutdown needs more
    # than the generic grace before escalating to smart/SIGTERM).
    shutdown_escalation_timeout: float | None = None


@dataclass
class _Child:
    spec: ChildSpec
    process: ChildProcess | None = None
    next_spawn_at: float | None = None
    backoff: float = 0.0
    healthy: bool = False
    spawned_at: float | None = None
    terminating_since: float | None = None
    probe_unavailable_logged: bool = False
    crash_times: deque[float] = field(default_factory=deque)
    supervision_error_count: int = 0
    # Set when the child exited with policy.NON_TRANSIENT_CHILD_EXIT_CODE: the
    # fault retrying cannot clear, so this launcher must never respawn it and
    # must never feed it into the crash window (FAR-3069). Recoverable on the
    # next start; the reason is persisted in the runtime manifest for `status`.
    terminal_failure: str | None = None


class Supervisor:
    """Owns the bundled-service + SAQ children of one launcher process.

    The monitor loop is a plain ``tick()`` so tests drive time explicitly
    (no wall-clock sleeps); the entry runs :meth:`monitor_loop` on a thread
    while uvicorn serves in the main thread.
    """

    def __init__(
        self,
        knobs: SupervisorKnobs,
        *,
        spawner: ChildSpawner | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        crash_hook: Callable[[str, int], None] | None = None,
        pause_hook: Callable[[str], None] | None = None,
        on_degraded: Callable[[str], None] | None = None,
        runtime_path: Path | None = None,
        degraded_path: Path | None = None,
        degraded_context: Callable[[], dict[str, Any]] | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.knobs = knobs
        self._spawner: ChildSpawner = spawner if spawner is not None else _default_spawner
        self._clock = clock
        self._sleep = sleep
        self._crash_hook = crash_hook
        self._pause_hook = pause_hook
        self._on_degraded = on_degraded
        self._runtime_path = runtime_path
        self._degraded_path = degraded_path
        self._degraded_context = degraded_context
        self._wall_clock = wall_clock
        self._children: dict[str, _Child] = {}
        self._mutex = threading.RLock()
        self._stop_event = threading.Event()
        self._degraded_reason: str | None = None
        self._monitor_thread: threading.Thread | None = None
        # Bundled postgres version, resolved once at boot (best effort) and
        # persisted into the runtime manifest so doctor's
        # `installed_bundle_pg_version` axis can detect a downgrade/upgrade
        # against the cluster's last-run version. None until `start()` runs
        # (or the binary is unresolvable).
        self._installed_bundle_pg_version: str | None = None
        self._crash_records: deque[CrashRecord] = deque(maxlen=policy.DEGRADED_BACKTRACE_RING)
        # name -> {"exit_code": int, "detail": str} for children that stopped on
        # a non-transient fault. Kept after the child's process handle is gone
        # so the runtime manifest and `status` can name the cause (FAR-3069).
        self._non_transient_failures: dict[str, dict[str, Any]] = {}

    # -- registration / lifecycle -------------------------------------------

    def add(self, spec: ChildSpec) -> None:
        with self._mutex:
            if spec.name in self._children:
                raise LauncherError(f"child {spec.name!r} is already registered")
            self._children[spec.name] = _Child(spec=spec, backoff=self.knobs.restart_backoff_initial)

    @property
    def degraded_reason(self) -> str | None:
        return self._degraded_reason

    def child_pids(self) -> dict[str, int]:
        with self._mutex:
            return {name: child.process.pid for name, child in self._children.items() if child.process is not None}

    def start(self, *, start_monitor: bool = True) -> None:
        """Spawn immediately-ready children and (optionally) the monitor thread."""
        if sys.platform == "win32":
            # Register a console handler for Ctrl-C / Ctrl-Break. It requests a
            # graceful monitor stop and returns False so Python's own console
            # handler (the SIGBREAK/SIGINT handler ``entry`` installs) still
            # drives the serve loop's ordered teardown.
            _install_console_ctrl_handler(self._console_ctrl_event)
        self._installed_bundle_pg_version = _resolve_bundled_postgres_version()
        self.tick()
        if start_monitor:
            thread = threading.Thread(target=self.monitor_loop, name="modulo-supervisor", daemon=True)
            self._monitor_thread = thread
            thread.start()

    def _console_ctrl_event(self, ctrl_type: int) -> bool:
        """Windows console control callback: request a stop, never swallow it.

        Returning False leaves the event for Python's own console handler - the
        SIGBREAK handler ``entry`` installs for a forwarded Ctrl-Break, or the
        SIGINT handler for a direct console Ctrl-C - which sets the serve loop's
        stop event so the ordered teardown runs. The explicit ``request_stop``
        only shortens the monitor thread's exit.
        """
        _log.info("supervisor.console_ctrl_event type=%s", ctrl_type)
        self.request_stop()
        return False

    def request_stop(self) -> None:
        self._stop_event.set()

    def monitor_thread_alive(self) -> bool:
        """True while the monitor thread is running (None = never started)."""
        return self._monitor_thread is not None and self._monitor_thread.is_alive()

    def monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:
                # An unexpected raise must never kill the monitor silently:
                # degrade so the entry tears everything down and exits
                # nonzero instead of leaving orphaned children behind.
                _log.exception("supervisor.monitor_loop_failed")
                reason = f"supervisor monitor crashed: {sys.exc_info()[1]!r}"
                with self._mutex:
                    self._crash_records.append(
                        CrashRecord(
                            child="supervisor-monitor",
                            exit_code=None,
                            at=self._wall_clock(),
                            backtrace=traceback.format_exc(),
                        )
                    )
                self._degrade_locked(reason)
                return
            if self._degraded_reason is not None:
                return
            self._sleep(self.knobs.tick_seconds)

    # -- monitor pass ---------------------------------------------------------

    def tick(self) -> None:
        """One supervision pass: deferred spawns, crash detection, backoff.

        Each child is guarded: ANY unexpected exception while supervising it
        (a race with a dying process, a spawn failure, a manifest write
        error) is logged and skipped — the monitor loop must survive to
        restart the remaining children.
        """
        if self._degraded_reason is not None:
            return
        with self._mutex:
            for child in self._children.values():
                try:
                    self._tick_child_locked(child)
                    child.supervision_error_count = 0
                except Exception:
                    # Unexpected supervision failure for this child: record
                    # it (traceback) in the crash ring — it may be the last
                    # known state persisted with a later degrade — then
                    # skip so the monitor survives for the other children.
                    # A child whose supervision keeps failing every tick is
                    # not transient: after `crash_cap` consecutive raises we
                    # stop swallowing and re-raise so the monitor loop
                    # degrades instead of spinning forever.
                    child.supervision_error_count += 1
                    _log.exception("supervisor.tick_child_failed name=%s", child.spec.name)
                    self._crash_records.append(
                        CrashRecord(
                            child=child.spec.name,
                            exit_code=None,
                            at=self._wall_clock(),
                            backtrace=traceback.format_exc(),
                        )
                    )
                    if child.supervision_error_count >= self.knobs.crash_cap:
                        raise
                    continue

    def _tick_child_locked(self, child: _Child) -> None:
        now = self._clock()
        process = child.process
        if process is None:
            self._tick_unstarted_locked(child, now)
            return
        code = process.poll()
        if code is not None:
            self._on_exit_locked(child, code)
            return
        if child.spec.probe is None:
            self._tick_probe_less_locked(child, now)
            return
        self._tick_probed_locked(child, process, now)

    def _tick_unstarted_locked(self, child: _Child, now: float) -> None:
        """Spawn a never-started child once its backoff window has elapsed."""
        if child.terminal_failure is not None:
            # A non-transient fault (a held health port) cannot be fixed by
            # retrying: respawning it would only feed the crash cap and convert
            # the collision into TERMINAL degraded state (FAR-3069). Terminal
            # for this child; the next launcher start retries it.
            return
        if child.next_spawn_at is not None and now < child.next_spawn_at:
            return
        if self._ready_to_spawn(child):
            self._spawn_locked(child)

    def _tick_probe_less_locked(self, child: _Child, now: float) -> None:
        # No probe: the startup deadline is the liveness contract — a
        # child that survives the window without dying is presumed live
        # (its death remains the crash signal).
        if not child.healthy and child.spawned_at is not None:
            self._enforce_startup_deadline_locked(child, now)

    def _tick_probed_locked(self, child: _Child, process: ChildProcess, now: float) -> None:
        """Run a child's probe and act on the tri-state outcome."""
        outcome = self._run_probe(child)
        if outcome is ProbeOutcome.UNAVAILABLE:
            # The probe TOOL is broken, not the child: leave the healthy
            # flag (and the child) untouched; log once per spell.
            if not child.probe_unavailable_logged:
                child.probe_unavailable_logged = True
                _log.warning("supervisor.probe_unavailable name=%s", child.spec.name)
            return
        if outcome is not ProbeOutcome.UNHEALTHY:
            child.healthy = True
            child.probe_unavailable_logged = False
            child.terminating_since = None
            child.backoff = self.knobs.restart_backoff_initial
            return
        child.probe_unavailable_logged = False
        if child.healthy:
            # A once-healthy child that now fails its probe is
            # restarted through the same crash/backoff path: stop it
            # here and let the exit poll record the real crash.
            self._terminate_unhealthy_child_locked(child, process, now)
            return
        self._enforce_startup_deadline_locked(child, now)

    def _terminate_unhealthy_child_locked(self, child: _Child, process: ChildProcess, now: float) -> None:
        """Stop (then kill after the grace window) a once-healthy failing child."""
        if child.terminating_since is None:
            self._terminate_locked(child)
            child.terminating_since = now
        elif now - child.terminating_since > self.knobs.shutdown_grace_seconds:
            with contextlib.suppress(OSError):
                process.kill()

    def _enforce_startup_deadline_locked(self, child: _Child, now: float) -> None:
        """A never-healthy child must not wedge the supervisor forever.

        Past ``spawn_time + health_check_timeout``: probed children are
        terminated (the exit feeds the normal crash/cap path); children
        WITHOUT a probe (the SAQ workers) get the same deadline as a
        liveness contract — surviving the window without dying marks them
        healthy (their death remains the crash signal).
        """
        if child.spawned_at is None:
            return
        if now - child.spawned_at <= self.knobs.health_check_timeout:
            return
        if child.spec.probe is None:
            child.healthy = True
            _log.info("supervisor.child_presumed_live name=%s", child.spec.name)
            return
        process = child.process
        if process is None:
            return
        if child.terminating_since is None:
            _log.warning("supervisor.startup_deadline_missed name=%s", child.spec.name)
            self._terminate_locked(child)
            child.terminating_since = now
        elif now - child.terminating_since > self.knobs.shutdown_grace_seconds:
            with contextlib.suppress(OSError):
                process.kill()

    def _ready_to_spawn(self, child: _Child) -> bool:
        condition = child.spec.start_condition
        if condition is None:
            return True
        try:
            return bool(condition())
        except Exception:
            _log.exception("supervisor.start_condition_failed name=%s", child.spec.name)
            return False

    def _run_probe(self, child: _Child) -> ProbeOutcome:
        probe = child.spec.probe
        if probe is None:
            return ProbeOutcome.UNHEALTHY
        try:
            result = probe()
        except Exception:
            _log.exception("supervisor.probe_failed name=%s", child.spec.name)
            return ProbeOutcome.UNAVAILABLE
        if result is ProbeOutcome.UNAVAILABLE:
            return ProbeOutcome.UNAVAILABLE
        return ProbeOutcome.HEALTHY if result else ProbeOutcome.UNHEALTHY

    def _spawn_locked(self, child: _Child) -> None:
        argv = child.spec.argv_builder()
        env = child.spec.env_builder(dict(os.environ)) if child.spec.env_builder else None
        cwd = child.spec.cwd_builder() if child.spec.cwd_builder is not None else None
        if cwd is None:
            child.process = self._spawner(argv, env)
        else:
            # Declaring a cwd makes the spawner contract three-argument; the
            # default spawner implements it and only such a spec (the Windows
            # Redis child) needs it.
            child.process = cast(CwdChildSpawner, self._spawner)(argv, env, cwd)
        child.next_spawn_at = None
        child.healthy = False
        child.spawned_at = self._clock()
        child.probe_unavailable_logged = False
        child.terminating_since = None
        self._record_runtime_locked()

    def _on_exit_locked(self, child: _Child, code: int) -> None:
        name = child.spec.name
        now = self._clock()
        stderr_tail = _child_stderr_tail(child.process)
        child.process = None
        child.healthy = False
        child.spawned_at = None
        child.terminating_since = None
        child.probe_unavailable_logged = False
        if code == policy.NON_TRANSIENT_CHILD_EXIT_CODE:
            self._record_non_transient_failure_locked(child, code, stderr_tail)
            return
        if code == 0:
            # A clean exit is NOT a crash: it never feeds the cap or the
            # crash hook, and it clears the sliding window (a service that
            # ran to a clean exit proves its earlier crashes were
            # transient). The child is still respawned with the initial
            # backoff — the supervisor owns long-running services.
            child.crash_times.clear()
            child.backoff = self.knobs.restart_backoff_initial
            child.next_spawn_at = now + child.backoff
            _log.info("supervisor.child_clean_exit name=%s code=0", name)
            self._record_runtime_locked()
            return
        child.crash_times.append(now)
        window = self.knobs.crash_window_seconds
        while child.crash_times and now - child.crash_times[0] > window:
            child.crash_times.popleft()
        self._crash_records.append(CrashRecord(child=name, exit_code=code, at=self._wall_clock(), backtrace=stderr_tail))
        if self._crash_hook is not None:
            self._crash_hook(name, code)
        if len(child.crash_times) >= self.knobs.crash_cap:
            self._degrade_locked(f"child {name!r} crashed {len(child.crash_times)} times in the last {window:.0f}s (cap {self.knobs.crash_cap})")
            return
        if child.backoff <= 0:
            child.backoff = self.knobs.restart_backoff_initial
        child.next_spawn_at = now + child.backoff
        child.backoff = min(child.backoff * 2, self.knobs.restart_backoff_max)
        _log.warning("supervisor.child_restarting name=%s code=%s backoff=%.2f", name, code, child.backoff)
        self._record_runtime_locked()

    def _record_non_transient_failure_locked(self, child: _Child, code: int, stderr_tail: str | None) -> None:
        """Stop supervising a child on a fault retrying cannot clear (FAR-3069).

        The child stays registered (so `status` can name it) but is never
        respawned for this launcher's lifetime, never enters the crash window
        (so the crash cap can never convert a bind collision into terminal
        degraded state), and does NOT write ``degraded.json``. The next start
        retries it, which is the recovery path once the port holder is gone.

        The child's own stderr tail carries the actionable detail (the PID that
        holds the port), so it is logged and persisted rather than dropped.
        """
        detail = (stderr_tail or "").strip()
        if detail:
            detail = detail[-NON_TRANSIENT_DETAIL_MAX_CHARS:]
        child.terminal_failure = f"child {child.spec.name!r} stopped on a non-transient fault (exit code {code}) and will not be retried until the next start"
        self._non_transient_failures[child.spec.name] = {"exit_code": code, "detail": detail or None}
        _log.error(
            "supervisor.child_non_transient_failure name=%s code=%s detail=%s",
            child.spec.name,
            code,
            detail or "(no child stderr captured)",
        )
        self._record_runtime_locked()

    def _degrade_locked(self, reason: str) -> None:
        self._degraded_reason = reason
        _log.error("supervisor.crash_cap_tripped reason=%s", reason)
        self._record_runtime_locked()
        if self._pause_hook is not None:
            self._pause_hook(GATE_SUPERVISOR_PRE_TEARDOWN)
        else:
            _pause_at(GATE_SUPERVISOR_PRE_TEARDOWN)
        self.shutdown()
        self._persist_degraded_locked(reason)
        if self._on_degraded is not None:
            self._on_degraded(reason)
        self._stop_event.set()

    def _persist_degraded_locked(self, reason: str) -> None:
        """Persist the terminal-degraded record (post-teardown, pre-exit).

        0600, atomic, credential-free by construction (backtraces are free
        text, so the file stays 0600 like the secrets file). The entry's
        ``degraded_context`` provider (post-upgrade detection) is merged in
        when supplied; a provider failure must never mask the degrade.
        """
        if self._degraded_path is None:
            return
        record: dict[str, Any] = {
            "schema_version": DEGRADED_SCHEMA_VERSION,
            "degraded_at": self._wall_clock(),
            "reason": reason,
            "crashes": [record.to_payload() for record in self._crash_records],
        }
        launcher_log = self._degraded_path.parent / LAUNCHER_LOG_FILENAME
        if launcher_log.exists():
            record["launcher_log"] = str(launcher_log)
        if self._degraded_context is not None:
            try:
                record.update(self._degraded_context())
            except Exception:
                _log.exception("supervisor.degraded_context_failed")
        try:
            write_degraded_record(self._degraded_path, record)
        except OSError:
            # Persistence failure must not skip the degraded exit itself:
            # the exit code + message remain the degrade contract.
            _log.exception("supervisor.degraded_persist_failed path=%s", self._degraded_path)

    # -- teardown -------------------------------------------------------------

    def _terminate_locked(self, child: _Child) -> None:
        process = child.process
        if process is None:
            return
        with contextlib.suppress(OSError):
            process.terminate()

    def shutdown(self) -> None:
        """Ordered teardown: SAQ -> Postgres (fast/smart) -> Redis. Idempotent."""
        with self._mutex:
            ordered = sorted(self._children.values(), key=lambda child: (child.spec.shutdown_priority, child.spec.name))
            for child in ordered:
                self._teardown_child_locked(child)
            if sys.platform == "win32":
                # Final backstop: terminate + close the kill-on-close Job so any
                # process the per-child teardown could not reach dies with it.
                _release_launcher_job(terminate=True)
            self._stop_event.set()
            self._record_runtime_locked()

    @staticmethod
    def _wait_or_none(process: ChildProcess, timeout: float) -> int | None:
        """Reap the process within *timeout* (None = still running / failed)."""
        try:
            return process.wait(timeout=timeout)
        except Exception:
            return None

    def _teardown_child_locked(self, child: _Child) -> None:
        """Stop one child and REAP its service, not only its shim (FAR-3069).

        ``child.process`` is the shim, so waiting on it only proves the shim
        exited. The shim's own grace clock (30s) can outlast the supervisor's,
        and the shim no longer arms ``PR_SET_PDEATHSIG`` (see
        :func:`child_shim_main`): a SIGKILLed shim leaves its non-self-arming
        service (postgres, redis) running as an orphan — which is how the SAQ
        system worker kept holding 127.0.0.1:8081 after a stop printed
        "stopped". The service descendants are therefore captured BEFORE
        signalling and any that outlive the shim are killed here and waited for,
        with boot-time orphan reconciliation as the residual backstop.
        """
        process = child.process
        if process is None:
            return
        descendants: list[ProcessIdentity] = []
        try:
            grace = self.knobs.shutdown_grace_seconds
            self._signal_group(process, child.spec.teardown_signal)
            first_wait = grace
            if child.spec.shutdown_escalation_timeout is not None:
                first_wait = max(grace, child.spec.shutdown_escalation_timeout)
            if self._wait_or_none(process, first_wait) is not None:
                return
            if child.spec.escalate_signal is not None:
                self._signal_group(process, child.spec.escalate_signal)
                if self._wait_or_none(process, grace) is not None:
                    return
            # Only killing the shim can orphan the service, so capture the
            # descendants at exactly that point.
            descendants = _descendant_identities(process.pid)
            process.kill()
            if self._wait_or_none(process, grace) is None:
                _log.error("supervisor.teardown_kill_failed name=%s", child.spec.name)
        finally:
            self._reap_descendants(child.spec.name, descendants)
            child.process = None

    def _reap_descendants(self, name: str, captured: list[ProcessIdentity]) -> None:
        """SIGKILL + wait for captured service descendants that outlived the shim.

        Identity-checked (pid + start time) so a recycled PID is never
        signalled. A survivor past the wait is logged loudly; the caller (or
        ``farna-control stop``) still reports it rather than pretending the
        teardown was clean.
        """
        if not captured:
            return
        grace = self.knobs.shutdown_grace_seconds
        survivors = [identity for identity in captured if _identity_is_current(identity)]
        for identity in survivors:
            _kill_quietly(identity.pid)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            survivors = [identity for identity in survivors if _identity_is_current(identity)]
            if not survivors:
                return
            self._sleep(_ORPHAN_REAP_POLL_SECONDS)
        for identity in survivors:
            _log.error("supervisor.teardown_orphan_survived name=%s pid=%s", name, identity.pid)

    @staticmethod
    def _signal_group(process: ChildProcess, signum: int) -> None:
        """Signal the child's whole process group (shim + service together)."""
        if not supports_posix_process_groups():
            _signal_windows_child(process)
            return
        try:
            pgid = os.getpgid(process.pid)
        except OSError:
            pgid = -1
        if pgid == process.pid:
            # A dying process can lose its group between getpgid and killpg
            # — that race must never break the teardown of the remaining
            # children.
            with contextlib.suppress(OSError):
                os.killpg(pgid, signum)
        else:
            # The process is not the head of its own group (or we could not
            # resolve its group), so signal the single PID directly. Mirror
            # the contract the test doubles (and a real non-grouped child)
            # expose via process.terminate() as well, so the teardown is
            # observable regardless of whether the group signal went out.
            with contextlib.suppress(OSError):
                process.terminate()
            with contextlib.suppress(OSError):
                os.kill(process.pid, signum)

    def _record_runtime_locked(self) -> None:
        if self._runtime_path is None:
            return
        extra: dict[str, Any] = {}
        if self._degraded_reason is not None:
            extra["degraded_reason"] = self._degraded_reason
        if self._installed_bundle_pg_version is not None:
            extra["installed_bundle_pg_version"] = self._installed_bundle_pg_version
        if self._non_transient_failures:
            extra["non_transient_child_failures"] = dict(self._non_transient_failures)
        # FAR-3543: persist how many native runs workers this launcher expects
        # so `status` can tell a missing worker from a fully healthy set.
        expected_runs_workers = sum(1 for name in self._children if _is_saq_runs_child(name))
        if expected_runs_workers:
            extra["saq_runs_workers_expected"] = expected_runs_workers
        try:
            write_runtime_manifest(self._runtime_path, self.child_pids(), extra=extra or None)
        except OSError:
            _log.exception("supervisor.runtime_manifest_write_failed path=%s", self._runtime_path)


# ---------------------------------------------------------------------------
# Read-only helpers for doctor/status (FAR-676): log paths, log tails,
# size-based rotation, degraded reason. NEVER mutate data-dir state.
# ---------------------------------------------------------------------------


def log_paths(data_dir: Path) -> dict[str, Path]:
    """Map log component name -> path inside the data dir (no files created).

    ``app`` is the launcher/supervisor log (launcher.log); ``postgres`` and
    ``redis`` are the bundled children's logs under ``logs/``.
    """
    return {
        APP_LOG_NAME: data_dir / LAUNCHER_LOG_FILENAME,
        "postgres": data_dir / LOGS_DIRNAME / "postgres.log",
        "redis": data_dir / LOGS_DIRNAME / "redis.log",
    }


def read_log_tail(path: Path, *, max_bytes: int = DEFAULT_LOG_TAIL_BYTES) -> str:
    """Return at most *max_bytes* of the tail of *path* (decode-tolerant)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def rotate_log(
    path: Path,
    *,
    max_bytes: int | None = None,
    keep: int | None = None,
) -> bool:
    """Shift-size rotation: rotate *path* to ``<name>.1`` when over *max_bytes*.

    Defaults to the module constants (resolved at CALL time so the operator
    seam stays monkeypatchable). At most *keep* retained numeric generations
    (``.1`` .. ``.keep``), the oldest is dropped. Returns True when a
    rotation happened; False when the file is absent or below the threshold.
    Safe ONLY while no process holds the file open for appending (an
    attached fd keeps writing after the rename); callers must guarantee
    that (e.g. the launcher is stopped).
    """
    effective_max = max_bytes if max_bytes is not None else ROTATE_DEFAULT_MAX_BYTES
    effective_keep = keep if keep is not None else ROTATE_DEFAULT_KEEP
    if effective_keep < 1:
        raise ValueError("keep must be >= 1")
    try:
        if not path.is_file() or path.stat().st_size < effective_max:
            return False
        oldest = path.with_name(f"{path.name}.{effective_keep}")
        if oldest.exists():
            oldest.unlink()
        for generation in range(effective_keep - 1, 0, -1):
            src = path.with_name(f"{path.name}.{generation}")
            if src.exists():
                src.replace(path.with_name(f"{path.name}.{generation + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
        return True
    except OSError:
        _log.warning("supervisor.log_rotation_failed path=%s", path)
        return False


def _resolve_bundled_postgres_version() -> str | None:
    """Best-effort bundled postgres version (``postgres --version`` output).

    Used at supervisor boot to persist ``installed_bundle_pg_version`` into the
    runtime manifest so doctor can detect a bundled-binary downgrade/upgrade
    against the cluster's last-run version. Returns None when the binary is
    missing or unresolvable (the doctor axis then honestly skips).
    """
    from farna.launcher.entry import resolve_bin_dir

    bin_dir = resolve_bin_dir()
    binary = bin_dir / binary_name("postgres")
    if not binary.is_file():
        return None
    try:
        result = subprocess.run(  # noqa: S603 — argv fully pinned
            [str(binary), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for token in result.stdout.split():
        if token and token[0].isdigit() and "." in token:
            return token
    return None


def _default_spawner(argv: list[str], env: dict[str, str] | None, cwd: str | Path | None = None) -> ChildProcess:
    """Spawn a shim-wrapped child in its own process group (POSIX).

    stderr is captured through a bounded, drain-threaded pipe
    (:class:`_TailProcess`) so a crash's real traceback survives into the
    degraded record; stdout stays inherited (service output belongs in the
    launcher log, unbuffered by us).

    ``cwd`` sets the spawned child's working directory (None keeps the
    launcher's). The POSIX shim inherits it and hands it to the service it
    spawns; on Windows the argv is unwrapped so it applies to the service
    directly.

    The supervisor DECLARES supervision here: it writes its own pid into
    ``FARNA_CONTROL_SUPERVISED_PARENT`` so the shim arms its parent-death guard
    against exactly this process. It is never inferred from ``getppid()`` — a
    child legitimately parented by PID 1 must not be mistaken for an orphan.
    """
    shim_argv = child_shim_argv(argv)
    shim_env = _child_shim_env(env)
    shim_env[env_contract.SUPERVISED_PARENT_ENV] = str(os.getpid())
    popen_kwargs: dict[str, Any] = {
        "env": shim_env,
        "stderr": subprocess.PIPE,
        "start_new_session": sys.platform != "win32",
    }
    if cwd is not None:
        popen_kwargs["cwd"] = os.fspath(cwd)
    if sys.platform == "win32":
        # A new process group lets the Windows teardown target the child tree
        # with CTRL_BREAK_EVENT; the kill-on-close Job Object makes the tree die
        # with the launcher (there is no POSIX process group or PDEATHSIG here).
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(shim_argv, **popen_kwargs)  # noqa: S603 — argv fully constructed by the supervisor
    if sys.platform == "win32":
        _assign_child_to_launcher_job(proc.pid)
    return _TailProcess(proc)


def _child_stderr_tail(process: ChildProcess | None) -> str | None:
    """The child's captured stderr tail (None when unavailable/double-free)."""
    if process is None:
        return None
    provider = getattr(process, "stderr_tail", None)
    if not callable(provider):
        return None
    try:
        tail = provider()
    except Exception:
        return None
    return tail if isinstance(tail, str) else None


def _pause_at(gate: str) -> None:
    """Deterministic pre-teardown pause for tests (see module docstring)."""
    if os.environ.get(_PAUSE_ENV_VAR) != gate:
        return
    sys.stderr.write(f"PAUSED:{gate}\n")
    sys.stderr.flush()
    sys.stdin.readline()


# ---------------------------------------------------------------------------
# Boot-time orphan reconciliation
# ---------------------------------------------------------------------------


def _pid_starttime_epoch(pid: int) -> float | None:
    """Approximate the epoch time *pid* started (None when unknown)."""
    backend = _process_backend()
    if backend is not None:
        return backend.start_epoch(pid)
    if sys.platform == "win32":
        # Windows has no /proc/libproc backend; its creation FILETIME gives the
        # same "when did this process start" fact.
        return _windows_start_epoch(pid)
    return None


def reconcile_orphans(pgdata: Path, *, tolerance_seconds: float = PROCESS_START_TOLERANCE_SECONDS) -> str | None:
    """Validate/remove a stale ``postmaster.pid`` and sweep SIGKILL debris.

    Returns a short description of what was done (for logs); raises
    :class:`LauncherError` when a LIVE postgres still holds the pidfile —
    that instance must be stopped by its owner, never raced. When that live
    postmaster is provably the one a ``restore --data-dir`` window started
    (:func:`inspect_restore_window_postmaster` — pid, start time AND data dir
    all match), the refusal names it by pid: nothing supervises that process,
    so its pid is the only handle on it. A record that cannot be verified is
    reported with its file and pid and is NOT blamed for the live postmaster.
    """
    pidfile = pgdata / POSTMASTER_PIDFILE
    action: str | None = None
    window = inspect_restore_window_postmaster(pgdata.parent, tolerance_seconds=tolerance_seconds)
    if pidfile.exists():
        stale = _postmaster_is_stale(pidfile, tolerance_seconds=tolerance_seconds)
        if stale is not True:
            raise LauncherError(_live_postmaster_refusal(pidfile, window, pgdata.parent))
        pidfile.unlink(missing_ok=True)
        action = "removed_stale_postmaster_pid"
        _log.warning("supervisor.stale_postmaster_pid_removed path=%s", pidfile)
    # A record that PROVABLY names nothing live (SIGKILL, crash recovery, or a
    # pid now reused by a different process) is debris: drop it, so a later
    # start never reports a process that no longer exists. A record that cannot
    # be identified is kept and reported instead — it may be the only handle on
    # a live postmaster, and clearing it would destroy that handle.
    if window.state is RestoreWindowState.STALE:
        _log.warning(
            "supervisor.stale_restore_window_record_removed path=%s pid=%s reason=%s",
            window.path,
            window.pid,
            window.detail,
        )
        clear_restore_window_pidfile(pgdata.parent)
    elif window.state is RestoreWindowState.UNVERIFIABLE:
        _log.warning(
            "supervisor.restore_window_record_unidentifiable path=%s pid=%s reason=%s",
            window.path,
            window.pid,
            window.detail,
        )
    if pgdata.parent.exists():
        _sweep_stale_tmp_dirs(pgdata.parent)
        _sweep_stale_redis_confs(pgdata.parent)
        action = action or "swept_debris"
    return action


def restore_window_pidfile(data_dir: Path) -> Path:
    """Where the restore window records the postmaster it started."""
    return data_dir / RESTORE_WINDOW_PIDFILE


@dataclass(frozen=True)
class _WindowRecord:
    """A record that parsed completely: the identity a window wrote."""

    pid: int
    start_epoch: float
    data_dir: str


class RestoreWindowState(enum.Enum):
    """Whether a restore-window record can be trusted as a process identity.

    ``ABSENT``: no record. ``IDENTIFIED``: every recorded field matches a live
    postgres of THIS data dir, so the record may be acted on. ``STALE``: the
    record provably names nothing live (the pid is gone, or its start time or
    program differs), so it may be dropped. ``UNVERIFIABLE``: the identity
    cannot be established (legacy/truncated/unreadable record, a foreign data
    dir, an unreadable start time or executable) — REPORT it, never kill on it.
    """

    ABSENT = "absent"
    IDENTIFIED = "identified"
    STALE = "stale"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class RestoreWindowStatus:
    """What a restore-window record says, and whether it can be trusted.

    ``pid`` is the best-effort pid the file names (for the operator message
    only — it is NEVER an identity on its own). ``detail`` explains a
    ``STALE``/``UNVERIFIABLE`` verdict.
    """

    state: RestoreWindowState
    path: Path
    pid: int | None = None
    detail: str | None = None

    @property
    def identified_pid(self) -> int | None:
        """The pid, but only when the record is a verified identity."""
        return self.pid if self.state is RestoreWindowState.IDENTIFIED else None


def _path_identity(path: Path) -> str:
    """A data dir's stable identity for the record: absolute, links resolved.

    Recorded and compared so a data dir COPIED to another machine (or another
    path) can never be mistaken for the install the window actually ran on.
    """
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:  # pragma: no cover - unresolvable path
        return os.path.normcase(str(path.absolute()))


def _parse_window_record(text: str) -> tuple[_WindowRecord | None, int | None, str | None]:
    """(record, best-effort pid, problem) for a record's text.

    ``record`` is None exactly when ``problem`` says why the file cannot be
    trusted; ``pid`` is whatever number the file names, in ANY format (the
    current JSON record or the legacy bare pid), for the operator message.
    """
    try:
        payload: Any = json.loads(text)
    except ValueError as exc:
        return None, None, f"it is not a valid record ({exc})"
    if isinstance(payload, int) and not isinstance(payload, bool):
        legacy_pid = int(payload)
        return (
            None,
            legacy_pid if legacy_pid > 0 else None,
            f"it is a legacy bare pid ({legacy_pid}) with no start time and no data dir, so that number cannot be proven to be this window's postmaster",
        )
    if not isinstance(payload, dict):
        return None, None, "it holds no record object"
    raw_pid = payload.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
    version = payload.get("version")
    if version != RESTORE_WINDOW_RECORD_VERSION:
        return None, pid, f"it records format version {version!r}, which this release cannot verify"
    start_epoch = payload.get("start_epoch")
    recorded_data_dir = payload.get("data_dir")
    if pid is None:
        return None, None, "it records no usable pid"
    if not isinstance(start_epoch, (int, float)) or isinstance(start_epoch, bool):
        return None, pid, f"it records no process start time for pid {pid}"
    if not isinstance(recorded_data_dir, str) or not recorded_data_dir:
        return None, pid, f"it records no data dir for pid {pid}"
    return _WindowRecord(pid=pid, start_epoch=float(start_epoch), data_dir=recorded_data_dir), pid, None


def inspect_restore_window_postmaster(
    data_dir: Path,
    *,
    tolerance_seconds: float = PROCESS_START_TOLERANCE_SECONDS,
) -> RestoreWindowStatus:
    """Identify the postmaster a ``restore --data-dir`` window recorded.

    The record is an IDENTITY, and every field must agree before any caller
    treats the process as the window's postmaster: the pid must be alive, its
    start time must still be the recorded one (a reused pid is a DIFFERENT
    process, however postgres-looking), the executable must still be postgres,
    and the record must have been written for THIS data dir. Anything less is
    not identification, and the one thing that must never happen is a
    fast-shutdown/SIGTERM/SIGKILL of a PostgreSQL this install did not start —
    so an unreadable, truncated or legacy record yields ``UNVERIFIABLE`` (to be
    reported, carrying its file and pid), never a guess.
    """
    path = restore_window_pidfile(data_dir)
    try:
        text = path.read_text(encoding="ascii")
    except FileNotFoundError:
        return RestoreWindowStatus(state=RestoreWindowState.ABSENT, path=path)
    except (OSError, ValueError) as exc:
        return RestoreWindowStatus(
            state=RestoreWindowState.UNVERIFIABLE,
            path=path,
            detail=f"the file cannot be read ({exc.__class__.__name__}: {exc})",
        )
    record, pid, problem = _parse_window_record(text)
    if pid is not None and not _pid_alive(pid):
        return RestoreWindowStatus(
            state=RestoreWindowState.STALE,
            path=path,
            pid=pid,
            detail="that pid is not running" if problem is None else f"that pid is not running ({problem})",
        )
    if record is None:
        return RestoreWindowStatus(state=RestoreWindowState.UNVERIFIABLE, path=path, pid=pid, detail=problem)
    expected_data_dir = _path_identity(data_dir)
    if record.data_dir != expected_data_dir:
        return RestoreWindowStatus(
            state=RestoreWindowState.UNVERIFIABLE,
            path=path,
            pid=record.pid,
            detail=f"it was written for the data dir {record.data_dir}, not {expected_data_dir}",
        )
    actual_start = _pid_starttime_epoch(record.pid)
    if actual_start is None:
        return RestoreWindowStatus(
            state=RestoreWindowState.UNVERIFIABLE,
            path=path,
            pid=record.pid,
            detail="this host cannot read a process start time, so the pid cannot be proven to be this window's postmaster",
        )
    if abs(actual_start - record.start_epoch) > tolerance_seconds:
        return RestoreWindowStatus(
            state=RestoreWindowState.STALE,
            path=path,
            pid=record.pid,
            detail="the pid now belongs to a different process (its start time changed), so it is not this window's postmaster",
        )
    is_postgres = _is_postgres_process(record.pid)
    if is_postgres is None:
        return RestoreWindowStatus(
            state=RestoreWindowState.UNVERIFIABLE,
            path=path,
            pid=record.pid,
            detail="this host cannot read that process's executable identity, so it cannot be proven to be a postgres",
        )
    if not is_postgres:
        return RestoreWindowStatus(
            state=RestoreWindowState.STALE,
            path=path,
            pid=record.pid,
            detail="that pid now belongs to a different program, not a postgres",
        )
    return RestoreWindowStatus(state=RestoreWindowState.IDENTIFIED, path=path, pid=record.pid)


def write_restore_window_pidfile(data_dir: Path, pid: int) -> Path:
    """Record the IDENTITY of the postmaster a ``restore --data-dir`` window started.

    That postmaster runs in its own session for up to the whole dump-and-replay
    window (minutes), so nothing supervises it. SIGTERM/SIGINT/SIGHUP are
    handled by the window, but SIGKILL (a timeout, the OOM killer, a service
    manager) cannot be: it leaves the postmaster holding ``pgdata`` and the
    port. This file is how a LATER start or restore names that process instead
    of failing on a stale ``postmaster.pid`` or a bound port.

    A bare pid is NOT enough: the same number can belong to any live postgres
    after a reboot or a ``kill -9``, so the record carries the pid, that
    process's start-time epoch and the data dir it belongs to, and readers
    require all three to agree (:func:`inspect_restore_window_postmaster`). A
    host that cannot read the start time writes it as null; the record is then
    UNVERIFIABLE and is reported rather than acted on.

    Credential-free by construction (a pid, a float and a path), mode 0600.
    """
    path = restore_window_pidfile(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": RESTORE_WINDOW_RECORD_VERSION,
        "pid": int(pid),
        "start_epoch": _pid_starttime_epoch(int(pid)),
        "data_dir": _path_identity(data_dir),
    }
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="ascii")
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return path


def clear_restore_window_pidfile(data_dir: Path) -> None:
    """Drop the record. Idempotent and never raises."""
    with contextlib.suppress(OSError):
        restore_window_pidfile(data_dir).unlink(missing_ok=True)


def _live_postmaster_refusal(pidfile: Path, window: RestoreWindowStatus, data_dir: Path) -> str:
    """The refusal text when a LIVE postgres holds ``postmaster.pid``.

    Blames the restore-window postmaster only when the record is a verified
    identity. An unidentifiable record is reported with its file and pid and is
    explicitly NOT treated as this cluster's postmaster — the operator decides.
    """
    generic = f"Refusing to start: {pidfile} belongs to a live postgres process. Stop that postgres first; the launcher never races another postmaster."
    if window.state is RestoreWindowState.IDENTIFIED and window.pid is not None:
        return _restore_window_refusal(pidfile, window.pid, data_dir)
    if window.state is not RestoreWindowState.UNVERIFIABLE:
        return generic
    named = f"pid {window.pid}" if window.pid is not None else "no readable pid"
    stop_hint = f"`kill -INT {window.pid}` (PostgreSQL's fast shutdown)" if window.pid is not None else "`kill -INT <pid>`"
    return (
        f"{generic} Note: {window.path} records a restore-window postmaster ({named}, for {data_dir}) that cannot "
        f"be verified — {window.detail}. It is NOT assumed to be this cluster's postmaster, and it will not be "
        f"signalled. If that process is a PostgreSQL an interrupted restore left behind, stop it with {stop_hint}; "
        f"if it is not, delete {window.path}. The record is kept until then: nothing is killed on a guess."
    )


def _restore_window_refusal(pidfile: Path, window_pid: int, data_dir: Path) -> str:
    """Refusal text naming the stray postmaster a killed restore left behind."""
    return (
        f"Refusing to start: {pidfile} belongs to a live postgres process, and it is the PostgreSQL that an "
        f"interrupted `farna-control restore` left running (PID {window_pid}, recorded in "
        f"{restore_window_pidfile(data_dir)}). Nothing supervises it, so it still holds its data directory and "
        f"its port. Stop it with `kill -INT {window_pid}` (PostgreSQL's fast shutdown, which is immediate when "
        f"no client is connected), then re-run this command."
    )


def _sweep_stale_redis_confs(parent: Path) -> None:
    """Remove per-boot Redis config files left by a killed previous attempt.

    Each boot writes a fresh ``.redis-conf-<random>`` (0600, requirepass
    inside) next to pgdata; the SIGKILL-debris sweep treats them like the
    initdb pwfiles — a surviving file carries the Redis password and must
    never accumulate.
    """
    for entry in parent.glob(f"{REDIS_CONF_PREFIX}*"):
        if entry.is_file():
            with contextlib.suppress(OSError):
                entry.unlink()


def _postmaster_is_stale(pidfile: Path, *, tolerance_seconds: float) -> bool | None:
    """True = stale (safe to remove); False/None = live postgres (refuse).

    A missing/unparseable pidfile counts as stale debris. A live PID is
    provably not postgres when its STARTTIME no longer matches the recorded
    start (PID reuse) or its /proc identity is not a postgres process.
    """
    try:
        lines = pidfile.read_text(encoding="ascii").splitlines()
        recorded_pid = int(lines[0].strip())
        recorded_start = float(lines[2].strip())
    except (OSError, ValueError, IndexError):
        return True
    if not _pid_alive(recorded_pid):
        return True
    actual_start = _pid_starttime_epoch(recorded_pid)
    if actual_start is not None and abs(actual_start - recorded_start) > tolerance_seconds:
        return True  # PID reused by a different process
    is_postgres = _is_postgres_process(recorded_pid)
    if is_postgres is None:
        return None  # identity unknowable (no access) — never race a live postgres
    return not is_postgres


def _is_postgres_process(pid: int) -> bool | None:
    """True/False when the executable identity is readable; None when unknowable.

    Linux reads ``/proc/<pid>/cmdline``; macOS resolves the executable path
    with libproc's ``proc_pidpath``; Windows resolves it with
    ``QueryFullProcessImageNameW``. When the identity is UNKNOWABLE
    (permission denied, no backend, a raced-away process) the only safe
    answer is None: returning False would let reconciliation delete a live
    foreign postgres's pidfile.
    """
    backend = _process_backend()
    if backend is not None:
        return backend.is_postgres(pid)
    if sys.platform == "win32":
        return _windows_is_postgres(pid)
    return None


# ---------------------------------------------------------------------------
# Runtime manifest (child PIDs) — credential-free bookkeeping
# ---------------------------------------------------------------------------


def write_runtime_manifest(path: Path, pids: dict[str, int], *, extra: dict[str, Any] | None = None) -> None:
    """Persist supervisor child PIDs next to state.json (atomic, 0o600).

    state.json's v1 payload is frozen (slice-1 HMAC contract + its tests),
    so the child PIDs live in this sibling manifest until a schema-2 bump
    can fold them in. Credential-free by construction. ``extra`` lets the
    supervisor persist one-off bookkeeping beside the PIDs (the degraded
    reason when it degrades); extra values must themselves be
    credential-free and JSON-serialisable.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"children": pids}
    if extra:
        payload["extra"] = extra
    tmp_path = path.parent / f"{path.name}.tmp-{os.getpid()}"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(payload, sort_keys=True).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp_path.replace(path)


def read_runtime_manifest(path: Path) -> dict[str, int]:
    """Read the child-PID manifest (missing/corrupt = no children known)."""
    children = _read_manifest_fields(path).get("children", {})
    if not isinstance(children, dict):
        return {}
    return {name: pid for name, pid in children.items() if isinstance(pid, int)}


def read_degraded_reason(path: Path) -> str | None:
    """Read the persisted degraded reason (None = not degraded / no manifest)."""
    extra = _read_manifest_fields(path).get("extra")
    if not isinstance(extra, dict):
        return None
    reason = extra.get("degraded_reason")
    return reason if isinstance(reason, str) else None


def read_non_transient_child_failures(path: Path) -> dict[str, dict[str, Any]]:
    """Read children stopped on a non-transient fault (FAR-3069).

    Empty when none / no manifest / a malformed entry: this is a READ-ONLY
    diagnostic surface for ``farna-control status``, never a control path.
    """
    extra = _read_manifest_fields(path).get("extra")
    if not isinstance(extra, dict):
        return {}
    failures = extra.get("non_transient_child_failures")
    if not isinstance(failures, dict):
        return {}
    return {name: payload for name, payload in failures.items() if isinstance(name, str) and isinstance(payload, dict)}


def read_saq_runs_workers_expected(path: Path) -> int | None:
    """Read the expected native runs worker count from the runtime manifest.

    Read-only diagnostic bookkeeping persisted by the supervisor
    so ``status`` can tell a missing worker from a fully healthy set. None
    when absent or malformed.
    """
    extra = _read_manifest_fields(path).get("extra")
    if not isinstance(extra, dict):
        return None
    expected = extra.get("saq_runs_workers_expected")
    if isinstance(expected, int) and not isinstance(expected, bool) and expected >= 1:
        return expected
    return None


def _read_manifest_fields(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


# ---------------------------------------------------------------------------
# Terminal-degraded persistence (FAR-674) — credential-free sibling record
# ---------------------------------------------------------------------------


def write_degraded_record(path: Path, record: dict[str, Any]) -> None:
    """Persist the terminal-degraded record (atomic, 0o600).

    Mechanism note (ADR 031, FAR-674): state.json's v1 HMAC payload is
    FROZEN — its tests reject unknown fields — so the degrade record lives
    in this sibling file instead (the ``runtime.json`` precedent). It is
    schema-versioned and written 0600 because the persisted backtraces are
    free text that could quote sensitive material.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{path.name}.tmp-{os.getpid()}"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(record, sort_keys=True).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp_path.replace(path)


def read_degraded_record(path: Path) -> dict[str, Any] | None:
    """Read the terminal-degraded record (missing/corrupt = not degraded).

    Tolerant by design: a missing file means a healthy data dir; a corrupt
    or truncated file must never wedge boot forever, so it degrades to
    None (the exit-code + message contract is the primary persistence
    channel anyway). Unknown FIELDS are preserved (forward compatibility).
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("reason"), str):
        return None
    return payload


def clear_degraded_record(path: Path) -> bool:
    """Remove the persisted terminal-degraded state (``--clear-degraded``).

    True when a record was removed. Idempotent and best-effort: the file
    is only written by a now-dead launcher, so no lock coordination is
    required (the kernel lock is already free).
    """
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def read_upgrade_marker(path: Path) -> dict[str, Any] | None:
    """Read the upgrade marker (FAR-675's seam) — read-only and tolerant.

    FAR-675's upgrade machinery writes ``upgrade.json`` into the data dir
    (``upgraded_at`` epoch, optional ``pre_upgrade_snapshot`` path). This
    slice only consumes it: the entry's degraded-context provider uses it
    to attach post-upgrade refuse/restore guidance to a degrade that
    happens within ``policy.UPGRADE_DEGRADED_WINDOW_SECONDS`` of the boot.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _pid_alive(pid: int) -> bool:
    """Is *pid* running? POSIX uses kill(0); Windows uses OpenProcess.

    Windows must NOT use ``os.kill(pid, 0)`` as a liveness probe: it opens a
    SYNCHRONIZE|PROCESS_TERMINATE handle and (empirically, Python 3.12 on
    Windows) leaves subsequent ``WaitForSingleObject`` waits on OTHER
    process handles hanging forever — which wedged every later
    ``subprocess.Popen().wait()`` in the test session.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        synchronize = 0x00100000
        wait_timeout = 0x00000102
        kernel32: Any = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            return int(kernel32.WaitForSingleObject(handle, 0)) == wait_timeout
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # A ZOMBIE has already exited: it holds no ports and no process group, it
    # only awaits its parent's reap. Counting it as alive made `stop` report an
    # orphan it had already killed, and made teardown chase a PID that could
    # never release anything (FAR-3069).
    backend = _process_backend()
    if backend is None:
        return True
    return backend.is_zombie(pid) is not True


def launcher_is_running(data_dir: Path) -> bool:
    """Return whether a live launcher currently holds *data_dir*'s lock.

    The lock sibling of the data dir names the holder; a holder whose pid is
    alive means the launcher is running (FAR-3046). Single source of truth for
    both ``doctor._probe_launcher_running`` and ``ui.launcher_running``.
    """
    holder = _read_lock_holder(data_dir.parent / (data_dir.name + LOCK_SUFFIX))
    return holder is not None and _pid_alive(holder.pid)


def _load_status_state(data_dir: Path) -> tuple[Any, str | None]:
    """(state, error) — read-only state.json verification for status.

    The secrets file is parsed WITHOUT the create-if-missing behaviour (a
    missing file is an error string; a missing state.json alongside readable
    secrets is an honest unknown with no error).
    """
    from farna.launcher import secrets_file as secrets_file_module
    from farna.launcher.secrets_file import SecretsFileError
    from farna.launcher.state import StateIntegrityError, StateVersionError, load_state

    secrets_path = data_dir / "secrets.json"
    try:
        if not secrets_path.exists():
            return None, "data dir is not initialized (no secrets file)"
        secrets_loaded = secrets_file_module._parse(secrets_path.read_bytes())
        return load_state(data_dir / STATE_FILENAME, secrets_loaded.state_hmac_key), None
    except SecretsFileError as exc:
        return None, f"secrets unavailable: {exc}"
    except (StateIntegrityError, StateVersionError) as exc:
        return None, f"state unreadable: {exc}"
    except FileNotFoundError:
        return None, None


def _apply_degraded_record(data_dir: Path, status: dict[str, Any]) -> None:
    """Surface the persisted degraded record (readable without state.json)."""
    degraded = read_degraded_record(data_dir / DEGRADED_FILENAME)
    if degraded is None:
        return
    crashes = degraded.get("crashes")
    status["degraded"] = {
        "reason": degraded.get("reason"),
        "degraded_at": degraded.get("degraded_at"),
        "crashes": crashes if isinstance(crashes, list) else [],
    }


def _apply_degraded_reason(status: dict[str, Any], degraded_reason: str | None) -> None:
    """Overlay the runtime-manifest degraded reason (its remediation text)."""
    if degraded_reason is None:
        return
    status["degraded"] = {
        "reason": degraded_reason,
        "remediation": ("the supervisor trip is terminal — restart `farna-control start` once the underlying fault is cleared, and inspect the app log (`farna-control logs`) for crash backtraces"),
    }


def _apply_component_status(
    status: dict[str, Any],
    state: Any,
    pids: dict[str, int],
    failures: dict[str, dict[str, Any]] | None = None,
    saq_runs_expected: int | None = None,
) -> None:
    """Add the postgres/redis/SAQ rows of the component table.

    A child that stopped on a NON-transient fault (FAR-3069) is reported with
    its own remediation text instead of the generic "restart start" hint,
    because restarting is exactly what will NOT fix it while the port holder
    is alive. The multiple native runs workers are aggregated into
    the single ``saq-runs`` component, which is alive only when every expected
    worker is running.
    """
    for name, port in (
        ("postgres", state.postgres_port),
        ("redis", state.redis_port),
        ("saq-system", None),
    ):
        pid = pids.get(name)
        failure = (failures or {}).get(name)
        status["components"][name] = {
            "pid": pid,
            "alive": _pid_alive(pid) if pid is not None else False,
            "port": port,
            "state": _component_state(pid, port),
            "remediation": _component_remediation(name, pid, port),
        }
        if failure is not None:
            status["components"][name]["remediation"] = _non_transient_remediation(name, failure)
    status["components"]["saq-runs"] = _saq_runs_component_status(pids, failures, saq_runs_expected)


def _is_saq_runs_child(name: str) -> bool:
    """True for one of the native runs worker children (saq-runs, saq-runs-2, ...)."""
    return name == "saq-runs" or name.startswith("saq-runs-")


def _saq_runs_worker_names(expected: int) -> list[str]:
    """Expected runs worker child names for *expected* workers (>= 1)."""
    if expected <= 1:
        return ["saq-runs"]
    return ["saq-runs", *(f"saq-runs-{number}" for number in range(2, expected + 1))]


def _saq_runs_remediation(missing: list[str], dead: list[str]) -> str:
    """Operator hint when one or more runs workers are missing or not alive."""
    if missing:
        return f"saq-runs worker is not running (missing: {', '.join(missing)}) — restart `farna-control start`"
    return f"saq-runs worker is not running (not alive: {', '.join(dead)}) — restart `farna-control start`"


def _saq_runs_component_status(
    pids: dict[str, int],
    failures: dict[str, dict[str, Any]] | None,
    expected: int | None,
) -> dict[str, Any]:
    """Aggregate every runs worker into the single ``saq-runs`` component.

    FAR-3543: the runtime manifest carries one child per runs worker
    (``saq-runs``, ``saq-runs-2``, ...). ``alive`` is true only when EVERY
    expected worker is running, and any matching non-transient failure is
    surfaced on this component's remediation.
    """
    observed = {name: pid for name, pid in sorted(pids.items()) if _is_saq_runs_child(name)}
    expected_count = expected if expected is not None and expected >= 1 else max(1, len(observed))
    names = _saq_runs_worker_names(expected_count)
    for name in observed:
        if name not in names:
            names.append(name)
    alive_observed = {name: pid for name, pid in observed.items() if _pid_alive(pid)}
    missing = [name for name in names if name not in pids]
    dead = [name for name in names if name in pids and name not in alive_observed]
    alive = not missing and not dead
    primary_pid = observed.get("saq-runs")
    if primary_pid is None and observed:
        primary_pid = next(iter(observed.values()))
    component: dict[str, Any] = {
        "pid": primary_pid,
        "pids": observed,
        "workers": len(alive_observed),
        "workers_expected": expected_count,
        "alive": alive,
        "port": None,
        "state": "healthy" if alive else "stopped",
        "remediation": None if alive else _saq_runs_remediation(missing, dead),
    }
    failure_name = next((name for name in names if (failures or {}).get(name) is not None), None)
    if failure_name is not None and failures is not None:
        component["remediation"] = _non_transient_remediation(failure_name, failures[failure_name])
    return component


def _apply_api_component_status(status: dict[str, Any], state: Any, holder: LockHolder | None) -> None:
    """Add the api row — its PID is the launcher lock holder's."""
    api_pid = holder.pid if holder is not None else None
    status["components"]["api"] = {
        "pid": api_pid,
        "alive": bool(api_pid is not None and _pid_alive(api_pid)),
        "port": state.api_port,
        "state": _component_state(api_pid, state.api_port),
        "remediation": _component_remediation("api", api_pid, state.api_port),
    }


def _apply_runtime_status(data_dir: Path, status: dict[str, Any], state: Any) -> None:
    """Add the launcher/pid/component table once state.json is verified."""
    runtime_path = data_dir / RUNTIME_FILENAME
    holder = _read_lock_holder(data_dir.parent / (data_dir.name + LOCK_SUFFIX))
    pids = read_runtime_manifest(runtime_path)
    failures = read_non_transient_child_failures(runtime_path)
    saq_runs_expected = read_saq_runs_workers_expected(runtime_path)
    _apply_degraded_reason(status, read_degraded_reason(runtime_path))
    if failures:
        status["child_failures"] = failures
    if holder is not None:
        status["launcher"] = {
            "pid": holder.pid,
            "mode": holder.mode,
            "alive": _pid_alive(holder.pid),
        }
    _apply_component_status(status, state, pids, failures, saq_runs_expected)
    _apply_api_component_status(status, state, holder)


def collect_status(data_dir: Path) -> dict[str, Any]:
    """Assemble the ``farna-control status`` payload (state + pids + lock holder).

    Strictly READ-ONLY — a status query must never mutate the data dir: the
    secrets file is parsed WITHOUT the create-if-missing behaviour (a
    missing file simply means ``initialized: false``), nothing is created,
    chmodded, or rewritten. state.json is verified with the secrets-file
    HMAC key when readable, and the result carries only ports/PIDs/modes.
    """
    status: dict[str, Any] = {"data_dir": str(data_dir), "initialized": False, "components": {}}
    state, error = _load_status_state(data_dir)
    if error is not None:
        status["error"] = error
    # Terminal-degraded state (FAR-674): read-only surface for status/doctor,
    # surfaced even when state.json is unreadable (it is the launcher's
    # last-word record about WHY it stopped).
    _apply_degraded_record(data_dir, status)
    if state is None:
        return status
    status["initialized"] = True
    status["postgres_port"] = state.postgres_port
    status["redis_port"] = state.redis_port
    status["api_port"] = state.api_port
    _apply_runtime_status(data_dir, status, state)
    return status


def _component_state(pid: int | None, _port: int | None) -> str:
    """One-word per-component state (``farna-control status --json`` enrichment)."""
    if pid is not None and _pid_alive(pid):
        return "healthy"
    return "stopped"


def _non_transient_remediation(name: str, failure: dict[str, Any]) -> str:
    """Operator hint for a child stopped by a non-transient fault (FAR-3069)."""
    detail = failure.get("detail")
    suffix = f" Detail from the child: {detail}" if isinstance(detail, str) and detail else ""
    return f"{name} stopped on a fault that retrying cannot clear (exit code {failure.get('exit_code')}); it will not be respawned until the next `farna-control start`. Clear the underlying fault (a held port is the usual cause) and restart.{suffix}"


def _component_remediation(name: str, pid: int | None, port: int | None) -> str | None:
    """A short operator hint when the component is NOT healthy."""
    if pid is not None and _pid_alive(pid):
        return None
    if name == "postgres":
        return f"postgres is not running on 127.0.0.1:{port} — restart `farna-control start`"
    if name == "redis":
        return f"redis is not running on 127.0.0.1:{port} — restart `farna-control start`"
    if name == "api":
        return "the api process owns the data-dir lock while serving; restart `farna-control start`"
    return f"{name} worker is not running — restart `farna-control start`"


def _shim_cli_entry(argv: list[str]) -> int:  # pragma: no cover - __main__ only
    """Dispatch ``python -m farna.launcher.supervisor child-shim ...``."""
    if argv and argv[0] == "child-shim":
        return child_shim_main(argv)
    _log.error("shim.unknown_subcommand argv=%r", argv)
    return 2


if __name__ == "__main__":  # pragma: no cover - the child-shim entrypoint
    sys.exit(_shim_cli_entry(sys.argv[1:]))
