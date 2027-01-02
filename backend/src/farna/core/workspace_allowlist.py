"""Org-scoped runner workspace-folder allowlist backed by ``settings_json``.

The host folders the built-in runner may mount live in the existing
organisation configuration store (``organisations.settings_json``) under the
single top-level key :data:`RUNNER_WORKSPACE_FOLDERS_KEY`, as an object mapping
folder UUID -> ``{name, path, read_only, is_default, created_at}``.

Using the established settings store keeps the allowlist org-scoped and
tenant-guarded without a new table, and the atomic sub-field patch helpers
(``update_org_settings_patch`` ``nested_patch`` / ``nested_delete``) make
concurrent add/remove of different folders safe: each write merges or removes
one sub-key of the map in a single statement, never a read-modify-write of the
whole allowlist.

The default folder (``~/.farna-control/workspace`` or the configured
``FARNA_CONTROL_LOCAL_WORKSPACE_DIR``) is auto-seeded on the first allowlist
read for an organisation that has never had a folder block. Once the block
exists — including an empty object after the operator removed every folder — the
default is never silently re-added, so an explicit removal sticks.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.workspace_paths import (
    WorkspacePathValidationError,
    ensure_default_workspace_dir,
    validate_host_workspace_path,
)
from farna.db.crud.organisation import get_organisation, update_org_settings_patch
from farna.db.models.organisation import Organisation

__all__ = [
    "MAX_RUNNER_WORKSPACE_FOLDERS",
    "RUNNER_WORKSPACE_FOLDERS_KEY",
    "RunnerWorkspaceFolder",
    "WorkspaceFolderAlreadyAllowedError",
    "WorkspaceFolderLimitError",
    "add_runner_workspace_folder",
    "default_workspace_folder_id",
    "folder_exists_on_disk",
    "get_runner_workspace_folder",
    "list_runner_workspace_folders",
    "parse_workspace_folders",
    "remove_runner_workspace_folder",
    "revalidate_selected_folder",
]

_log = logging.getLogger(__name__)

RUNNER_WORKSPACE_FOLDERS_KEY = "runner_workspace_folders"
#: Hard ceiling on allowlisted folders per organisation. Bounds the management
#: response, dispatch-time resolution and mount fan-out; enforced atomically
#: under the organisation row lock on add.
MAX_RUNNER_WORKSPACE_FOLDERS = 20
_DEFAULT_FOLDER_NAME = "Default run directory"
_LEGACY_DEFAULT_FOLDER_NAME = "Default workspace"


class WorkspaceFolderAlreadyAllowedError(ValueError):
    """The canonical path is already present in the organisation allowlist."""

    def __init__(self, path: str, existing_id: uuid.UUID) -> None:
        self.path = path
        self.existing_id = existing_id
        super().__init__(f"workspace_folder_already_allowed: {path!r} is already allowlisted (folder {existing_id}).")


class WorkspaceFolderLimitError(ValueError):
    """The organisation already holds the maximum number of allowlisted folders."""

    def __init__(self, limit: int = MAX_RUNNER_WORKSPACE_FOLDERS) -> None:
        self.limit = limit
        super().__init__(f"workspace_folder_limit_reached: at most {limit} run directories may be allowlisted per organisation; remove one before adding another.")


@dataclass(frozen=True)
class RunnerWorkspaceFolder:
    """One allowlisted host folder entry."""

    id: uuid.UUID
    name: str
    path: str
    read_only: bool
    is_default: bool
    created_at: str | None = None


def default_workspace_folder_id(org_id: uuid.UUID, path: str) -> uuid.UUID:
    """Deterministic id of the auto-seeded default folder for an organisation."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"farna-control:default-workspace:{org_id}:{path}")


def folder_exists_on_disk(folder: RunnerWorkspaceFolder) -> bool:
    """Report whether an allowlisted folder currently exists as a directory.

    The capability read exposes only this path-free boolean (never the host
    path) so a selector can show and block a missing folder before save or run.
    """
    return Path(folder.path).is_dir()


def _serialise(folder: RunnerWorkspaceFolder) -> dict[str, Any]:
    return {
        "name": folder.name,
        "path": folder.path,
        "read_only": folder.read_only,
        "is_default": folder.is_default,
        "created_at": folder.created_at,
    }


def _entry_from_raw(folder_id: uuid.UUID, raw: Any) -> RunnerWorkspaceFolder | None:
    if not isinstance(raw, dict):
        return None
    path = raw.get("path")
    if not isinstance(path, str) or not path.strip():
        return None
    name = raw.get("name")
    created_at = raw.get("created_at")
    is_default = raw.get("is_default") is True
    if is_default and name == _LEGACY_DEFAULT_FOLDER_NAME:
        name = _DEFAULT_FOLDER_NAME
    return RunnerWorkspaceFolder(
        id=folder_id,
        name=name if isinstance(name, str) and name.strip() else path,
        path=path,
        read_only=raw.get("read_only") is True,
        is_default=is_default,
        created_at=created_at if isinstance(created_at, str) else None,
    )


def parse_workspace_folders(settings_json: Any) -> tuple[bool, list[RunnerWorkspaceFolder]]:
    """Return ``(block_present, folders)`` parsed from ``settings_json``.

    ``block_present`` distinguishes an absent block (eligible for default
    seeding) from a present-but-empty/malformed one (never re-seeded). Malformed
    entries are skipped fail-closed, so a corrupted value can never be treated
    as an allowed folder.
    """
    if not isinstance(settings_json, dict):
        return False, []
    if RUNNER_WORKSPACE_FOLDERS_KEY not in settings_json:
        return False, []
    block = settings_json.get(RUNNER_WORKSPACE_FOLDERS_KEY)
    if not isinstance(block, dict):
        _log.warning("runner_workspace_folders block is malformed; treating allowlist as empty (fail closed)")
        return True, []
    folders: list[RunnerWorkspaceFolder] = []
    for raw_key, raw_entry in block.items():
        try:
            folder_id = uuid.UUID(str(raw_key))
        except (ValueError, TypeError, AttributeError):
            _log.warning("runner_workspace_folders entry has an invalid id; skipping")
            continue
        entry = _entry_from_raw(folder_id, raw_entry)
        if entry is not None:
            folders.append(entry)
    folders.sort(key=lambda item: (not item.is_default, item.created_at or "", item.path, str(item.id)))
    if len(folders) > MAX_RUNNER_WORKSPACE_FOLDERS:
        _log.warning(
            "runner_workspace_folders exceeds the %d-folder bound; ignoring %d extra entries fail-closed",
            MAX_RUNNER_WORKSPACE_FOLDERS,
            len(folders) - MAX_RUNNER_WORKSPACE_FOLDERS,
        )
        folders = folders[:MAX_RUNNER_WORKSPACE_FOLDERS]
    return True, folders


async def _load_settings(session: AsyncSession, org_id: uuid.UUID) -> dict[str, Any] | None:
    org = await get_organisation(session, org_id)
    if org is None:
        return None
    settings = org.settings_json
    return dict(settings) if isinstance(settings, dict) else {}


async def _seed_default_folder(session: AsyncSession, org_id: uuid.UUID) -> dict[str, Any]:
    """Create the default folder directory and persist its allowlist entry."""
    resolved = await asyncio.to_thread(ensure_default_workspace_dir)
    path = str(resolved)
    folder = RunnerWorkspaceFolder(
        id=default_workspace_folder_id(org_id, path),
        name=_DEFAULT_FOLDER_NAME,
        path=path,
        read_only=False,
        is_default=True,
        created_at=datetime.now(UTC).isoformat(),
    )
    return await update_org_settings_patch(
        session,
        org_id,
        nested_patch={RUNNER_WORKSPACE_FOLDERS_KEY: {str(folder.id): _serialise(folder)}},
    )


async def _lock_org_settings(session: AsyncSession, org_id: uuid.UUID) -> dict[str, Any]:
    """Lock the organisation row for the transaction and return its FRESH settings.

    ``SELECT settings_json ... FOR UPDATE`` reads the column directly rather than
    loading the ORM entity: a request session has usually already loaded the
    ``Organisation`` into its identity map, and SQLAlchemy would return that
    cached instance without refreshing it — so a lock-protected read would see
    pre-lock settings and two concurrent adds could both pass the uniqueness /
    limit checks. Reading the scalar column always fetches the committed value
    after the row lock is acquired, making the check and the write atomic.
    (SQLite tests ignore the row lock, but the Postgres runtime owns production
    concurrency; the file-backed two-session test proves the fresh read.)
    """
    stmt = select(Organisation.settings_json).where(Organisation.id == org_id).where(Organisation.deleted_at.is_(None)).with_for_update()
    row = (await session.execute(stmt)).first()
    if row is None:
        raise LookupError(f"organisation not found: {org_id}")
    settings = row[0]
    return dict(settings) if isinstance(settings, dict) else {}


async def list_runner_workspace_folders(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    seed_default: bool = True,
) -> list[RunnerWorkspaceFolder]:
    """List the organisation's allowlisted folders, auto-seeding the default.

    Raises :class:`LookupError` when the organisation does not exist (or is
    soft-deleted). The caller owns the transaction and MUST have set the org RLS
    context (``set_rls_org``) — required by the settings patch helper.
    """
    settings = await _load_settings(session, org_id)
    if settings is None:
        raise LookupError(f"organisation not found: {org_id}")
    present, folders = parse_workspace_folders(settings)
    if present or not seed_default:
        return folders
    # Serialise the first-read seed: re-check under the row lock so two
    # concurrent first reads cannot seed over an allowlist one of them wrote.
    locked_settings = await _lock_org_settings(session, org_id)
    present_after_lock, folders_after_lock = parse_workspace_folders(locked_settings)
    if present_after_lock:
        return folders_after_lock
    updated = await _seed_default_folder(session, org_id)
    _, seeded = parse_workspace_folders(updated)
    return seeded


async def get_runner_workspace_folder(
    session: AsyncSession,
    org_id: uuid.UUID,
    folder_id: uuid.UUID,
    *,
    seed_default: bool = True,
) -> RunnerWorkspaceFolder | None:
    """Return one allowlisted folder by id, or ``None`` when not allowlisted."""
    folders = await list_runner_workspace_folders(session, org_id, seed_default=seed_default)
    for folder in folders:
        if folder.id == folder_id:
            return folder
    return None


async def add_runner_workspace_folder(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    path: str,
    name: str | None = None,
    read_only: bool = False,
) -> RunnerWorkspaceFolder:
    """Validate *path* and add it to the organisation allowlist.

    Raises :class:`WorkspacePathValidationError` for a refused path,
    :class:`WorkspaceFolderAlreadyAllowedError` when the canonical path is
    already allowlisted and :class:`WorkspaceFolderLimitError` at the
    organisation's allowlist size cap. The uniqueness and cap checks run under
    the organisation row lock in the same transaction as the write, so two
    concurrent adds of one canonical path cannot both succeed. Caller owns the
    transaction and RLS org context.
    """
    canonical = await asyncio.to_thread(validate_host_workspace_path, path)
    canonical_path = str(canonical)
    settings = await _lock_org_settings(session, org_id)
    present, existing = parse_workspace_folders(settings)
    if not present:
        # Seed the default allowlist entry for an organisation that never had
        # one (idempotent, deterministic id) while still holding the row lock.
        updated = await _seed_default_folder(session, org_id)
        _, existing = parse_workspace_folders(updated)
    for folder in existing:
        if folder.path == canonical_path:
            raise WorkspaceFolderAlreadyAllowedError(canonical_path, folder.id)
    if len(existing) >= MAX_RUNNER_WORKSPACE_FOLDERS:
        raise WorkspaceFolderLimitError
    folder = RunnerWorkspaceFolder(
        id=uuid.uuid4(),
        name=(name or "").strip() or canonical.name or canonical_path,
        path=canonical_path,
        read_only=bool(read_only),
        is_default=False,
        created_at=datetime.now(UTC).isoformat(),
    )
    await update_org_settings_patch(
        session,
        org_id,
        nested_patch={RUNNER_WORKSPACE_FOLDERS_KEY: {str(folder.id): _serialise(folder)}},
    )
    return folder


async def remove_runner_workspace_folder(
    session: AsyncSession,
    org_id: uuid.UUID,
    folder_id: uuid.UUID,
) -> RunnerWorkspaceFolder | None:
    """Remove one allowlisted folder; ``None`` when it was not allowlisted.

    Takes the organisation row lock before reading and writes the sub-key
    delete in the same transaction, so a concurrent add/remove cannot observe a
    stale allowlist or resurrect a removed entry.
    """
    settings = await _lock_org_settings(session, org_id)
    _, folders = parse_workspace_folders(settings)
    removed = next((folder for folder in folders if folder.id == folder_id), None)
    if removed is None:
        return None
    await update_org_settings_patch(
        session,
        org_id,
        nested_delete={RUNNER_WORKSPACE_FOLDERS_KEY: [str(folder_id)]},
    )
    return removed


def revalidate_selected_folder(folder: RunnerWorkspaceFolder) -> RunnerWorkspaceFolder:
    """Re-validate a stored allowlist entry at dispatch time.

    Translates path validation errors into ``WorkspacePathValidationError``
    (the dispatch layer wraps them in its typed refusal). Returns a copy whose
    path is the current canonical resolved path — a folder whose stored path
    changed (symlink retargeted to a different directory) is refused rather than
    silently remounted.
    """
    canonical = validate_host_workspace_path(folder.path)
    if str(canonical) != folder.path:
        raise WorkspacePathValidationError(
            "workspace_path_changed",
            f"Allowlisted folder {folder.id} no longer resolves to its stored path {folder.path!r} (now {str(canonical)!r}); re-add it after reviewing the change.",
        )
    return folder
