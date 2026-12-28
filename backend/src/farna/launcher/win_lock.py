"""Windows named-mutex data-dir lock; see FAR-2346.

The POSIX data-dir lock is ``flock(LOCK_EX | LOCK_NB)`` on ``<datadir>.lock``;
the kernel drops it when the holder dies. Windows has no ``flock``. The
equivalent exclusive, kernel-released primitive is a NAMED MUTEX:
``CreateMutexW`` + a non-blocking ``WaitForSingleObject(handle, 0)`` gives the
same "one holder, released by the kernel on process death" semantics. A holder
that dies without releasing leaves the mutex ABANDONED, and the next waiter
acquires it immediately (``WAIT_ABANDONED``) — the crash-recovery case the
POSIX kernel lock gets for free.

The mutex name is derived from the data dir's lock path, so two launchers
pointing at the same data dir contend on the same object:

    Local\\FarnaControl.DataDirLock.<sha256(normalised lock path)[:32]>

``Local\\`` (per-session) rather than ``Global\\`` keeps the guard inside the
logged-in user's session, matching the per-user install (ADR 031 Decision 9)
and avoiding a machine-wide name another local user could squat.

Why a registry of owned names: Windows mutexes are RECURSIVE per thread, so a
second acquire from the same thread would succeed and silently defeat the
single-instance guard. The POSIX lock refuses a same-process second acquire, so
this module tracks the names this process owns and refuses re-entry, reporting
``same_process=True`` so the caller can name it.

This module is imported on every platform (the supervisor dispatches to it only
on Windows); the ctypes bindings are resolved lazily, so importing it on Linux
never touches ``ctypes.WinDLL`` and the whole state machine is unit-testable
against an injected kernel32 stand-in.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from farna.launcher.platform import windows_last_error

__all__ = [
    "WindowsMutex",
    "WindowsMutexError",
    "WindowsMutexHeldError",
    "acquire",
    "is_free",
    "mutex_name",
    "process_starttime",
]

_log = logging.getLogger(__name__)

#: ``Local\`` is the per-session object namespace; the 32-char digest keeps the
#: name well inside the 260-char object-name limit while staying collision-safe.
_MUTEX_PREFIX = "Local\\FarnaControl.DataDirLock."

# winbase.h WaitForSingleObject return values.
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102

#: ``PROCESS_QUERY_LIMITED_INFORMATION`` — the least-privileged access that
#: still answers ``GetProcessTimes`` for a process of the same user.
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

#: Mutex names this process currently owns, mapped to the owning thread id.
#: Windows mutexes are recursive per thread, so without this a second acquire
#: from the same thread would succeed and defeat the single-instance guard.
_OWNED: dict[str, int] = {}


class WindowsMutexError(RuntimeError):
    """Raised when the Windows named-mutex primitive cannot be used."""


class WindowsMutexHeldError(WindowsMutexError):
    """Raised when another holder — or this process — already owns the mutex."""

    def __init__(self, message: str, *, same_process: bool) -> None:
        super().__init__(message)
        #: True when THIS process already holds the mutex (a same-process
        #: re-entry); False when a different process holds it.
        self.same_process = same_process


def mutex_name(lock_path: Path) -> str:
    """Return the per-user named-mutex name for *lock_path*.

    The lock path is made absolute and case-folded (Windows paths are
    case-insensitive, so ``...\\Data`` and ``...\\data`` must name one mutex)
    before hashing: a mutex name must be a single object-name component, so the
    directory path itself cannot be embedded.
    """
    normalised = os.path.normcase(str(lock_path.resolve()))
    digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:32]
    return f"{_MUTEX_PREFIX}{digest}"


def _kernel32() -> Any:
    """Load and bind kernel32 (Windows only). Tests replace this seam.

    ``restype``/``argtypes`` are mandatory, not cosmetic: ctypes defaults to a
    C ``int`` return, which truncates a 64-bit ``HANDLE`` on x64.
    """
    import ctypes

    if not hasattr(ctypes, "WinDLL"):
        raise WindowsMutexError("Windows named mutexes are only available on Windows")
    kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.ReleaseMutex.restype = ctypes.c_int
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    return kernel32


def _last_error() -> int:
    """The calling thread's last Windows error code (0 off Windows)."""
    return windows_last_error()


@dataclass
class WindowsMutex:
    """An acquired named mutex; :meth:`release` is idempotent."""

    name: str
    handle: int
    _released: bool = field(default=False, repr=False)

    def release(self) -> None:
        """Release and close the mutex, clearing this process's ownership.

        ``ReleaseMutex`` is thread-affine: called from a thread other than the
        owner it fails and the mutex stays owned until this process exits. That
        is a programming error, not a recoverable state, so it is logged and
        the ownership record is KEPT (a later acquire then correctly refuses as
        same-process rather than pretending the lock is free).
        """
        if self._released or not self.handle:
            return
        kernel32 = _kernel32()
        owner = _OWNED.get(self.name)
        if owner is not None and owner != threading.get_ident():
            _log.warning("win_lock.release_from_non_owning_thread name=%s owner_thread=%s", self.name, owner)
        if int(kernel32.ReleaseMutex(self.handle)):
            _OWNED.pop(self.name, None)
        else:
            _log.warning("win_lock.release_mutex_failed name=%s winerror=%s", self.name, _last_error())
        kernel32.CloseHandle(self.handle)
        self.handle = 0
        self._released = True


def acquire(lock_path: Path) -> WindowsMutex:
    """Take the exclusive named mutex for *lock_path* without blocking.

    ``WAIT_OBJECT_0`` is the normal acquire. ``WAIT_ABANDONED`` means a previous
    holder died without releasing (the process-crash case the POSIX kernel lock
    handles natively): the mutex is ours and the caller reconciles the stale
    holder record. ``WAIT_TIMEOUT`` means another process holds it.
    """
    name = mutex_name(lock_path)
    owner = _OWNED.get(name)
    if owner is not None:
        raise WindowsMutexHeldError(f"the data-dir mutex {name} is already held by this process (thread {owner})", same_process=True)
    kernel32 = _kernel32()
    handle = int(kernel32.CreateMutexW(None, False, name))
    if not handle:
        raise WindowsMutexError(f"CreateMutexW({name!r}) failed (winerror {_last_error()})")
    result = int(kernel32.WaitForSingleObject(handle, 0))
    if result in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
        _OWNED[name] = threading.get_ident()
        if result == _WAIT_ABANDONED:
            _log.warning("win_lock.abandoned_mutex_recovered name=%s", name)
        return WindowsMutex(name=name, handle=handle)
    kernel32.CloseHandle(handle)
    if result == _WAIT_TIMEOUT:
        raise WindowsMutexHeldError(f"the data-dir mutex {name} is held by another process", same_process=False)
    raise WindowsMutexError(f"WaitForSingleObject({name!r}) returned {result:#010x}")


def is_free(lock_path: Path) -> bool:
    """Probe whether the mutex is unheld, without leaving it held.

    Opens the named object, tries the same non-blocking wait, and releases
    immediately when the probe acquired it. A name this process owns reports
    False: the lock is not free while we hold it.
    """
    name = mutex_name(lock_path)
    if name in _OWNED:
        return False
    kernel32 = _kernel32()
    handle = int(kernel32.CreateMutexW(None, False, name))
    if not handle:
        return False
    try:
        result = int(kernel32.WaitForSingleObject(handle, 0))
        if result in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            kernel32.ReleaseMutex(handle)
            return True
        return False
    finally:
        kernel32.CloseHandle(handle)


def _creation_filetime(pid: int) -> tuple[int, int] | None:
    """The process creation time as ``(low, high)`` FILETIME words (None = unknown)."""
    import ctypes

    kernel32 = _kernel32()
    raw_handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not raw_handle:
        # OpenProcess restype is c_void_p: a NULL handle (no such process, or
        # access denied) comes back as None, and the documented "None = unknown"
        # contract means an unreadable identity is null, never a TypeError.
        return None
    handle = int(raw_handle)
    try:
        creation = ctypes.c_uint64(0)
        exit_time = ctypes.c_uint64(0)
        kernel_time = ctypes.c_uint64(0)
        user_time = ctypes.c_uint64(0)
        ok = int(kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)))
        if not ok:
            return None
        # GetProcessTimes fills a FILETIME, whose two DWORD words are a
        # little-endian 64-bit count of 100 ns intervals since 1601-01-01.
        raw = int(creation.value)
        return raw & 0xFFFFFFFF, raw >> 32
    finally:
        kernel32.CloseHandle(handle)


def process_starttime(pid: int) -> int | None:
    """An opaque start-time identity token for *pid* on Windows (None = unknown).

    The value is the process creation time in 100 ns ticks since 1601-01-01:
    stable for one process and different when the PID is recycled, which is the
    same "same process" test ``/proc`` STARTTIME and libproc give on the other
    platforms. This makes the launcher's recorded holder identity (and the
    PID-reuse guard built on it) meaningful on Windows instead of unverifiable.
    """
    if pid <= 0:
        return None
    words = _creation_filetime(pid)
    if words is None:
        return None
    low, high = words
    return (high << 32) | low
