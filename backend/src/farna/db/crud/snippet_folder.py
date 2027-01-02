"""Org-scoped CRUD for snippet folders."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_errors import AgentConflictError, AgentValidationError
from farna.db.crud.base import apply_updates
from farna.db.models.snippet import Snippet, SnippetFolder


def _validate_folder_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise AgentValidationError("Snippet folder name must be 1..255 characters")
    return name.strip()


async def get_snippet_folder(
    session: AsyncSession,
    folder_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> SnippetFolder | None:
    """Return one live snippet folder owned by the organisation."""
    result = await session.execute(
        select(SnippetFolder).where(
            SnippetFolder.id == folder_id,
            SnippetFolder.organisation_id == org_id,
            SnippetFolder.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def list_snippet_folders(session: AsyncSession, *, org_id: uuid.UUID, workspace_id: uuid.UUID | None = None) -> list[SnippetFolder]:
    """List live snippet folders for an organisation, optionally filtered to one workspace."""
    stmt = select(SnippetFolder).where(SnippetFolder.organisation_id == org_id)
    if workspace_id is not None:
        stmt = stmt.where(SnippetFolder.workspace_id == workspace_id)
    result = await session.execute(stmt.order_by(SnippetFolder.name, SnippetFolder.id))
    return list(result.scalars().all())


async def _require_live_folder(session: AsyncSession, folder_id: uuid.UUID, *, org_id: uuid.UUID, field: str) -> SnippetFolder:
    parent = await get_snippet_folder(session, folder_id, org_id=org_id)
    if parent is None:
        raise AgentValidationError(f"{field} references a snippet folder that does not exist in this organisation")
    return parent


async def _assert_no_cycle(
    session: AsyncSession,
    folder_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
) -> None:
    cursor = parent_id
    seen: set[uuid.UUID] = {folder_id}
    while cursor is not None:
        if cursor in seen:
            raise AgentValidationError("Snippet folder parent would create a cycle")
        seen.add(cursor)
        current = await get_snippet_folder(session, cursor, org_id=org_id)
        if current is None:
            raise AgentValidationError("Snippet folder parent that does not exist in this organisation")
        if current.workspace_id != workspace_id:
            raise AgentValidationError("Snippet folder parent belongs to a different workspace")
        cursor = current.parent_id


async def create_snippet_folder(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    parent_id: uuid.UUID | None = None,
) -> SnippetFolder:
    """Create a snippet folder after validating its name and parent."""
    validated_name = _validate_folder_name(name)
    if parent_id is not None:
        parent = await _require_live_folder(session, parent_id, org_id=org_id, field="parent_id")
        if parent.workspace_id != workspace_id:
            raise AgentValidationError("Snippet folder parent belongs to a different workspace")
    folder = SnippetFolder(organisation_id=org_id, workspace_id=workspace_id, name=validated_name, parent_id=parent_id)
    session.add(folder)
    await session.flush()
    return folder


async def update_snippet_folder(
    session: AsyncSession,
    folder_id: uuid.UUID,
    updates: dict[str, Any],
    *,
    org_id: uuid.UUID,
) -> SnippetFolder | None:
    """Update a live snippet folder, rejecting parent cycles."""
    folder = await get_snippet_folder(session, folder_id, org_id=org_id)
    if folder is None:
        return None
    cleaned: dict[str, Any] = dict(updates)
    if "name" in cleaned:
        cleaned["name"] = _validate_folder_name(cleaned["name"])
    if "parent_id" in cleaned:
        parent_id = cleaned["parent_id"]
        if parent_id == folder_id:
            raise AgentValidationError("A snippet folder cannot be its own parent")
        await _assert_no_cycle(session, folder_id, parent_id, org_id=org_id, workspace_id=folder.workspace_id)
    apply_updates(folder, cleaned)
    await session.flush()
    return folder


async def delete_snippet_folder(
    session: AsyncSession,
    folder_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> bool:
    """Soft-delete a snippet folder when no child folder or snippet references it."""
    folder = await get_snippet_folder(session, folder_id, org_id=org_id)
    if folder is None:
        return False
    child = (
        await session.execute(
            select(SnippetFolder.id)
            .where(
                SnippetFolder.organisation_id == org_id,
                SnippetFolder.parent_id == folder_id,
                SnippetFolder.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if child is not None:
        raise AgentConflictError("Snippet folder is referenced by child folders")
    snippet = (
        await session.execute(
            select(Snippet.id)
            .where(
                Snippet.organisation_id == org_id,
                Snippet.folder_id == folder_id,
                Snippet.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if snippet is not None:
        raise AgentConflictError("Snippet folder is referenced by snippets")
    folder.deleted_at = datetime.now(UTC)
    await session.flush()
    return True
