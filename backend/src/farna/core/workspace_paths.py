"""Host run directory path rules for the built-in runner.

The built-in runner may only work inside host folders an administrator has
explicitly added to the organisation allowlist (stored in
``organisations.settings_json["runner_workspace_folders"]``). This module owns
the path rules every entry point shares:

- :func:`validate_host_workspace_path` — canonicalisation, symlink resolution,
  traversal rejection, filesystem-root refusal and existence/directory checks;
- :func:`validate_docker_host_workspace_path` — syntactic validation of a
  Docker-daemon-visible host path (used for the explicit container-to-host
  default mapping, where the path exists on the host but not inside the app
  container);
- :func:`validate_path_within_root` — the containment predicate for a selected
  path (resolves symlinks so a link cannot escape its allowlisted root);
- :func:`default_workspace_path` / :func:`ensure_default_workspace_dir` — the
  idempotent per-user default folder (``~/.farna-control/workspace``, or the
  ``FARNA_CONTROL_LOCAL_WORKSPACE_DIR`` override).

Allowlist entries are ROOT folders: selecting an entry mounts exactly that
canonical directory. Subfolders are not implicitly selectable through an
allowed root — to expose a subfolder, add it as its own allowlisted folder.
A symlink that resolves outside an allowlisted root is always refused.
"""

from __future__ import annotations

import contextlib
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from farna.launcher.env_contract import (
    LOCAL_WORKSPACE_DIR_ENV,
    LOCAL_WORKSPACE_HOST_DIR_ENV,
    read_env,
)

__all__ = [
    "DEFAULT_WORKSPACE_SUBPATH",
    "WorkspacePathValidationError",
    "default_workspace_host_path",
    "default_workspace_path",
    "ensure_default_workspace_dir",
    "is_filesystem_root",
    "validate_docker_host_workspace_path",
    "validate_host_workspace_path",
    "validate_path_within_root",
]

#: Per-user default workspace directory relative to the home directory.
DEFAULT_WORKSPACE_SUBPATH: tuple[str, ...] = (".farna-control", "workspace")

#: Windows drive root: ``C:`` / ``C:\`` / ``C:/``.
_WINDOWS_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]?$")
#: UNC share root: ``\\server\share`` (with optional trailing separator).
_UNC_ROOT_RE = re.compile(r"^(?:\\\\|//)[^\\/]+[\\/][^\\/]+[\\/]?$")
_TRAVERSAL_PART = ".."


class WorkspacePathValidationError(ValueError):
    """A host run directory path was refused by the allowlist path rules.

    ``code`` is a stable machine-readable discriminator the API/UI can branch on;
    the message is actionable prose naming the offending path and rule.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class SelectedWorkspaceFolder:
    """A validated allowlisted folder selected for one dispatch.

    ``path`` is the canonical folder path as visible to this process (the
    local runner and the allowlist store use it). For the Docker runner the
    bind source must be a path the Docker daemon resolves on the HOST:
    ``docker_host_path`` carries that path when an explicit container-to-host
    mapping applies (Compose's default run directory), and
    ``docker_host_mapped`` marks it as a translated daemon-only path whose
    existence is checked by the daemon rather than this process.
    """

    id: uuid.UUID
    name: str
    path: str
    read_only: bool
    is_default: bool = False
    docker_host_path: str | None = None
    docker_host_mapped: bool = False

    def docker_bind_path(self) -> tuple[str, bool]:
        """Return ``(bind_source, mapped)`` for a Docker bind mount."""
        if self.docker_host_path:
            return self.docker_host_path, self.docker_host_mapped
        return self.path, False


def is_filesystem_root(path: str | Path) -> bool:
    """True when *path* names a filesystem root (POSIX, drive or UNC root)."""
    raw = str(path)
    if not raw:
        return False
    if raw in ("/", "\\"):
        return True
    if _WINDOWS_DRIVE_ROOT_RE.match(raw):
        return True
    if _UNC_ROOT_RE.match(raw):
        return True
    pure = Path(raw)
    anchor = pure.anchor
    if anchor and str(pure) == anchor:
        return True
    return pure.parent == pure


def _has_traversal(raw: str) -> bool:
    parts = re.split(r"[\\/]+", raw)
    return _TRAVERSAL_PART in parts


_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _validate_absolute_host_path(raw: Any, *, require_directory: bool) -> Path:
    """Shared syntactic + canonical host path validation (fail closed)."""
    if isinstance(raw, Path):
        raw = str(raw)
    if not isinstance(raw, str):
        raise WorkspacePathValidationError("workspace_path_invalid", "Run directory path must be a string.")
    value = raw.strip()
    if not value:
        raise WorkspacePathValidationError("workspace_path_empty", "Run directory path must not be empty.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise WorkspacePathValidationError("workspace_path_invalid", "Run directory path contains control characters.")
    if _has_traversal(value):
        raise WorkspacePathValidationError("workspace_path_traversal", f"Run directory path {raw!r} must not contain '..' traversal components.")
    if is_filesystem_root(value):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Refusing to allow the filesystem root {raw!r}; choose a dedicated folder.")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        raise WorkspacePathValidationError("workspace_path_not_absolute", f"Run directory path {raw!r} must be an absolute path.")
    if is_filesystem_root(candidate):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Refusing to allow the filesystem root {raw!r}; choose a dedicated folder.")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise WorkspacePathValidationError("workspace_path_not_found", f"Run directory {raw!r} does not exist on this host.") from exc
    except OSError as exc:
        raise WorkspacePathValidationError("workspace_path_unresolvable", f"Run directory {raw!r} could not be resolved: {exc}") from exc
    if is_filesystem_root(resolved):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Refusing to allow a run directory path that resolves to the filesystem root ({raw!r}).")
    if require_directory and not resolved.is_dir():
        raise WorkspacePathValidationError("workspace_path_not_directory", f"Run directory path {raw!r} is not a directory.")
    return resolved


def validate_host_workspace_path(raw: Any) -> Path:
    """Validate and canonicalise one host run directory path.

    Rules (fail closed, each with a typed ``code``):

    - a non-empty string without NUL/control characters;
    - no ``..`` traversal component anywhere in the supplied path;
    - not a filesystem root (POSIX ``/``, Windows drive root, UNC root);
    - absolute after ``~`` expansion;
    - the path exists and is a directory;
    - symlinks are resolved (``strict=True``); the CANONICAL resolved path is
      returned and must itself not be a filesystem root.

    Returns the resolved absolute directory :class:`pathlib.Path`.
    """
    return _validate_absolute_host_path(raw, require_directory=True)


def _is_syntactically_absolute_host_path(value: str) -> bool:
    """Absolute on any supported host platform (POSIX, Windows drive, UNC).

    The app may run inside a Linux container while the Docker daemon resolves
    a Windows or UNC host path (Docker Desktop), so the check cannot rely on
    this process's :meth:`Path.is_absolute`.
    """
    if value.startswith("/"):
        return True
    if _WINDOWS_ABSOLUTE_RE.match(value):
        return True
    return value.startswith("\\\\")


def validate_docker_host_workspace_path(raw: Any) -> str:
    """Syntactically validate a Docker-daemon-visible host run directory path.

    Used only for an explicit server-side container-to-host mapping (the
    Compose default folder), where the host path exists on the Docker host but
    is not visible inside the app container. Rules (fail closed, same codes as
    :func:`validate_host_workspace_path`): non-empty string without control
    characters, no ``..`` traversal component, an absolute POSIX / Windows
    drive / UNC path, and not a filesystem root. Existence is checked by the
    Docker daemon when the container is created.
    """
    if not isinstance(raw, str):
        raise WorkspacePathValidationError("workspace_path_invalid", "Run directory host path must be a string.")
    value = raw.strip()
    if not value:
        raise WorkspacePathValidationError("workspace_path_empty", "Run directory host path must not be empty.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise WorkspacePathValidationError("workspace_path_invalid", "Run directory host path contains control characters.")
    if _has_traversal(value):
        raise WorkspacePathValidationError("workspace_path_traversal", f"Run directory host path {raw!r} must not contain '..' traversal components.")
    if is_filesystem_root(value):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Refusing to allow the filesystem root {raw!r}; choose a dedicated folder.")
    if not _is_syntactically_absolute_host_path(value):
        raise WorkspacePathValidationError("workspace_path_not_absolute", f"Run directory host path {raw!r} must be an absolute path.")
    return value


def validate_path_within_root(candidate: str | Path, root: str | Path) -> Path:
    """Resolve *candidate* and prove it is *root* or inside it (symlink-safe).

    Both sides are resolved with ``strict=True``; a missing candidate raises
    ``workspace_path_not_found``. A symlink inside the root whose target leaves
    the root is refused with ``workspace_path_outside_root``. The root must be
    an existing directory; the candidate may be a file or a directory.
    """
    canonical_root = validate_host_workspace_path(str(root))
    canonical_candidate = _validate_absolute_host_path(candidate, require_directory=False)
    if canonical_candidate != canonical_root and canonical_root not in canonical_candidate.parents:
        raise WorkspacePathValidationError(
            "workspace_path_outside_root",
            f"Run directory path {str(candidate)!r} resolves outside the allowlisted root {str(canonical_root)!r}.",
        )
    return canonical_candidate


def default_workspace_host_path() -> str | None:
    """Explicit host-visible default folder path for the Docker daemon, if set.

    ``FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`` is read only when an operator
    configures a container-to-host mapping (Compose); native installs leave it
    empty so the default folder path is identical for both runners and the
    folder is never translated to an arbitrary path.
    """
    raw = read_env(os.environ, LOCAL_WORKSPACE_HOST_DIR_ENV)
    if not raw:
        return None
    return validate_docker_host_workspace_path(raw)


def default_workspace_path() -> Path:
    """The configured or per-user default run directory (not created)."""
    configured = read_env(os.environ, LOCAL_WORKSPACE_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path.home().joinpath(*DEFAULT_WORKSPACE_SUBPATH)


def ensure_default_workspace_dir() -> Path:
    """Create the default run directory idempotently and return its path.

    Creates the folder (and parents) only when missing, with owner-only mode
    ``0700``. An existing directory is kept exactly as it is — an upgrade never
    clobbers or recreates it. The path rules refuse a root or a non-directory
    at the target. Returns the canonical resolved path.
    """
    configured = read_env(os.environ, LOCAL_WORKSPACE_DIR_ENV)
    raw = configured or str(Path.home().joinpath(*DEFAULT_WORKSPACE_SUBPATH))
    if _has_traversal(raw):
        raise WorkspacePathValidationError("workspace_path_traversal", f"Default run directory path {raw!r} must not contain '..' traversal components.")
    if is_filesystem_root(raw):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Default run directory path {raw!r} must not be the filesystem root.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise WorkspacePathValidationError("workspace_path_not_absolute", f"Default run directory path {raw!r} must be an absolute path.")
    existed = path.exists()
    if existed:
        if not path.is_dir():
            raise WorkspacePathValidationError("workspace_path_not_directory", f"Default run directory path {raw!r} exists but is not a directory.")
    else:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise WorkspacePathValidationError("workspace_path_uncreatable", f"Default run directory {raw!r} could not be created: {exc}") from exc
        # Best-effort hardening on platforms/filesystems that refuse chmod.
        with contextlib.suppress(OSError):
            path.chmod(0o700)
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise WorkspacePathValidationError("workspace_path_unresolvable", f"Default run directory {raw!r} could not be resolved: {exc}") from exc
    if is_filesystem_root(resolved):
        raise WorkspacePathValidationError("workspace_path_root_forbidden", f"Default run directory {raw!r} resolves to the filesystem root.")
    return resolved
