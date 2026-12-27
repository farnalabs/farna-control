from __future__ import annotations

import posixpath

CONTROL_HOME = "/home/user"
WORKSPACE_MOUNT = "/workspace"
WORKSPACE_DIR_ENV = "FARNA_CONTROL_WORKSPACE_DIR"

MANAGED_INPUT_DEST_DENYLIST = frozenset(
    {
        ".git",
        "agent.log",
        "output.json",
        ".gitconfig",
        ".git-policy",
        ".ssh",
    }
)
MANAGED_INPUT_MAX_DEPTH = 8


class InvalidManagedInputDestError(ValueError):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def canonicalise_managed_input_dest(dest: object) -> str:
    if not isinstance(dest, str) or not dest.strip():
        raise InvalidManagedInputDestError("is not a non-empty string")
    canonical = dest.strip()
    if not posixpath.isabs(canonical):
        canonical = posixpath.join(CONTROL_HOME, canonical)
    canonical = posixpath.normpath(canonical)
    if canonical in (".", "/", CONTROL_HOME):
        raise InvalidManagedInputDestError(f"{canonical!r} is not a valid target — must be a specific subdirectory under {CONTROL_HOME}/")
    home_prefix = CONTROL_HOME + "/"
    if not canonical.startswith(home_prefix):
        raise InvalidManagedInputDestError(f"{canonical!r} resolves outside {CONTROL_HOME}/ — workspace inputs must not traverse to other filesystem locations")
    relative = canonical[len(home_prefix) :]
    parts = [part for part in relative.split("/") if part]
    if len(parts) > MANAGED_INPUT_MAX_DEPTH:
        raise InvalidManagedInputDestError(f"{canonical!r} is {len(parts)} levels deep (max {MANAGED_INPUT_MAX_DEPTH})")
    for part in parts:
        if part in MANAGED_INPUT_DEST_DENYLIST:
            raise InvalidManagedInputDestError(f"{canonical!r} contains denied path component {part!r}")
    return canonical


__all__ = [
    "CONTROL_HOME",
    "MANAGED_INPUT_DEST_DENYLIST",
    "MANAGED_INPUT_MAX_DEPTH",
    "WORKSPACE_DIR_ENV",
    "WORKSPACE_MOUNT",
    "InvalidManagedInputDestError",
    "canonicalise_managed_input_dest",
]
