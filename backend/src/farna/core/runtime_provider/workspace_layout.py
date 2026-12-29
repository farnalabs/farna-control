from __future__ import annotations

import posixpath

CONTROL_HOME = "/home/user"
CONTAINER_TMPFS_TMP = "/tmp"  # noqa: S108  # nosec B108  # NOSONAR - container-side tmpfs mount path (mode=1777 sticky-bit, dropped caps)
WORKSPACE_MOUNT = "/workspace"
WORKSPACE_DIR_ENV = "FARNA_CONTROL_WORKSPACE_DIR"

BRIDGE_CMD_FILENAME = ".modulo_bridge_cmd.sh"
BRIDGE_CONFIG_FILENAME = "modulo_bridge_config.json"
BRIDGE_SCRIPT_FILENAME = "modulo_bridge.py"

MANAGED_INPUT_DEST_DENYLIST = frozenset(
    {
        ".farna",
        ".git",
        ".gitconfig",
        ".git-policy",
        BRIDGE_CMD_FILENAME,
        ".ssh",
        "agent-bundle.json",
        "agent.log",
        "agent_command.sh",
        "bootstrap-error.json",
        "harness-command.sh",
        "input.json",
        BRIDGE_SCRIPT_FILENAME,
        BRIDGE_CONFIG_FILENAME,
        "output.json",
        "prompt.md",
        "runner-manifest.json",
        "schemas",
    }
)
MANAGED_INPUT_MAX_DEPTH = 8


def _control_relative_parts(logical_path: str) -> list[str] | None:
    normalized = posixpath.normpath(logical_path.replace("\\", "/"))
    prefix = CONTROL_HOME + "/"
    if not normalized.startswith(prefix):
        return None
    return normalized[len(prefix) :].split("/")


def is_reserved_control_path(logical_path: str) -> bool:
    parts = _control_relative_parts(logical_path)
    if parts is None:
        return False
    return parts[0] in MANAGED_INPUT_DEST_DENYLIST


def is_managed_input_root(logical_root: str) -> bool:
    parts = _control_relative_parts(logical_root)
    if parts is None:
        return False
    return parts[0] not in MANAGED_INPUT_DEST_DENYLIST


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
    "BRIDGE_CMD_FILENAME",
    "BRIDGE_CONFIG_FILENAME",
    "BRIDGE_SCRIPT_FILENAME",
    "CONTAINER_TMPFS_TMP",
    "CONTROL_HOME",
    "MANAGED_INPUT_DEST_DENYLIST",
    "MANAGED_INPUT_MAX_DEPTH",
    "WORKSPACE_DIR_ENV",
    "WORKSPACE_MOUNT",
    "InvalidManagedInputDestError",
    "canonicalise_managed_input_dest",
    "is_managed_input_root",
    "is_reserved_control_path",
]
