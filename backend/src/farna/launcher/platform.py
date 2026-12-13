"""Platform seams for the native launcher.

The launcher deliberately keeps the service and bundled-database contract
explicit at this boundary.  POSIX implementations retain their existing
behaviour; Windows gets only decisions that are safe to make without a live
Windows host.  Windows installer, bundled Postgres/Redis, ACL, named-mutex or
Job Object validation remains an explicit integration requirement.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

__all__ = [
    "LEGACY_LINUX_DATA_DIR_NAME",
    "LauncherPlatformError",
    "binary_name",
    "default_data_dir",
    "initdb_locale",
    "is_windows",
    "legacy_data_dir",
    "supports_posix_file_locking",
    "supports_posix_process_groups",
    "supports_posix_security_bits",
    "windows_last_error",
]

#: The pre-rename Linux data-dir root, retained for backward compatibility
#: (FAR-3046). A single source of truth so callers never re-spell the legacy
#: name and the brand-consistency ratchet sees it exactly once.
LEGACY_LINUX_DATA_DIR_NAME = "modulo"


class LauncherPlatformError(RuntimeError):
    """Raised when a platform-dependent launcher contract is unavailable."""


def is_windows() -> bool:
    """Return whether the current interpreter is running on Windows."""
    return sys.platform == "win32"


def default_data_dir() -> Path:
    """Return the native install's data directory for the current OS.

    Windows installs per-user under ``%LOCALAPPDATA%`` (ADR 031 Decision 9).
    The machine-wide ``ProgramData`` shape is deliberately rejected: the bundled
    ``postgres.exe`` refuses to run elevated, and a ``ProgramData`` root inherits
    read for every local user, so the runtime credentials would be readable by
    any account on the box (POSIX 0600 bits are a no-op on Windows). The
    environment is required rather than guessed: a launcher started with a
    damaged Windows environment must fail closed instead of writing into an
    unexpected user directory.

    On Linux the data dir is the ``farna-control`` root (FAR-3046). An existing
    install that still lives under the pre-rename ``modulo`` root keeps using
    it: when the new root's data dir is absent AND the legacy one exists, the
    legacy path is returned so no data is moved, renamed or rewritten. A fresh
    install (neither exists) uses the new path. This is the single resolver the
    launcher and ``status`` both go through.
    """
    if is_windows():
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise LauncherPlatformError("LOCALAPPDATA is required for the Windows native launcher data directory")
        return Path(local_app_data) / "Farna Control" / "data"
    xdg = os.environ.get("XDG_DATA_HOME")
    if sys.platform == "darwin":
        if xdg:
            return Path(xdg).expanduser() / "farna-control" / "data"
        return Path.home() / "Library" / "Application Support" / "Farna Control" / "data"
    root = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    new_data_dir = root / "farna-control" / "data"
    legacy_linux_data_dir = root / LEGACY_LINUX_DATA_DIR_NAME / "data"
    # A pre-rename Linux install keeps its data where it is; only a new root
    # with no data dir of its own falls back to a populated legacy one.
    if not new_data_dir.exists() and legacy_linux_data_dir.exists():
        return legacy_linux_data_dir
    return new_data_dir


def legacy_data_dir() -> Path:
    """Return the pre-rebrand macOS data directory (the migration source).

    The drag path and the scripted installer both move its parent (the legacy
    ``Application Support`` root) to the Farna Control root on first use.
    """
    return Path.home() / "Library" / "Application Support" / "Modulo" / "data"


def binary_name(name: str) -> str:
    """Return a bundled executable name without importing Windows modules."""
    return f"{name}.exe" if is_windows() else name


def initdb_locale() -> str:
    """Return the deterministic locale accepted by bundled PostgreSQL.

    ``C.UTF-8`` is available on the supported POSIX bundles.  Windows
    PostgreSQL does not provide that POSIX locale name; ``C`` is the portable
    invariant locale and is the required Windows bootstrap choice.  A real
    Windows bundled-Postgres run must still validate the shipped binary and
    locale behaviour in the installer test environment.
    """
    return "C" if is_windows() else "C.UTF-8"


def supports_posix_file_locking() -> bool:
    """Whether POSIX ``flock`` is available for the data-dir lock."""
    return not is_windows()


def supports_posix_process_groups() -> bool:
    """Whether POSIX process-group supervision is available."""
    return not is_windows()


def supports_posix_security_bits() -> bool:
    """Whether chmod-style owner-only permission bits are meaningful."""
    return os.name == "posix" and not is_windows()


def windows_last_error() -> int:
    """The calling thread's last Windows error code (0 off Windows).

    ``ctypes.get_last_error`` only exists on Windows; off Windows the attribute
    is absent and this returns 0, so the Win32 callers in :mod:`win_lock` and
    the launcher supervisor format a failure uniformly on either host.
    """
    import ctypes

    getter = getattr(ctypes, "get_last_error", None)
    if getter is None:
        return 0
    return int(getter())
