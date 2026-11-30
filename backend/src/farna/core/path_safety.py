"""Filesystem path-component safety checks (shared by artifact + schema writers).

Several stores turn a caller-supplied string into ONE directory name beneath a
trusted root. The same hostile shapes must be rejected everywhere, so the check
lives here once instead of being re-implemented (and drifting) per store.
"""

from __future__ import annotations


def path_component_error(value: str) -> str | None:
    """Return why *value* is unsafe as a single path component, or ``None`` if safe.

    A component is used verbatim as one path segment, so it must not be able to
    traverse (``..``, ``/``, ``\\``), re-root (an absolute Windows drive path such
    as ``C:...``), or corrupt (a NUL byte). Colons elsewhere are harmless on
    POSIX and cannot name a file on Windows, so they are allowed.
    """
    if not value:
        return "empty path component"
    if value in (".", "..") or ".." in value or "/" in value or "\\" in value:
        return "path traversal characters not allowed"
    if "\x00" in value:
        return "NUL byte not allowed"
    # Reject an absolute Windows drive path (``C:...``). The leading alpha guard
    # leaves a bare ``.:foo`` (a relative segment on POSIX) alone.
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        return "absolute path not allowed"
    return None
