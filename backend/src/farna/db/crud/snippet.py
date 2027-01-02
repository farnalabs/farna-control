"""Org-scoped CRUD for snippets and their immutable versions."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError
from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.agent_version import AgentVersionSnippet
from farna.db.models.snippet import Snippet, SnippetTag, SnippetVersion, Tag

_MAX_SEARCH_LENGTH = 100


def _validate_identity_fields(name: Any, slug: Any, kind: Any) -> tuple[str, str, str]:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise AgentValidationError("Snippet name must be 1..255 characters")
    if not isinstance(slug, str) or not slug or len(slug) > 255:
        raise AgentValidationError("Snippet slug must be 1..255 characters")
    if kind not in ("role", "guidance"):
        raise AgentValidationError("Snippet kind must be role or guidance")
    return name.strip(), slug, kind


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def get_snippet(session: AsyncSession, snippet_id: uuid.UUID, *, org_id: uuid.UUID) -> Snippet | None:
    """Return a live snippet owned by the organisation."""
    result = await session.execute(
        select(Snippet).where(
            Snippet.id == snippet_id,
            Snippet.organisation_id == org_id,
            Snippet.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


def _snippet_list_query(
    org_id: uuid.UUID,
    *,
    workspace_id: uuid.UUID | None = None,
    folder_id: uuid.UUID | None,
    tag_name: str | None,
    search: str | None,
) -> Any:
    stmt = select(Snippet).where(Snippet.organisation_id == org_id, Snippet.deleted_at.is_(None))
    if workspace_id is not None:
        stmt = stmt.where(Snippet.workspace_id == workspace_id)
    if folder_id is not None:
        stmt = stmt.where(Snippet.folder_id == folder_id)
    if tag_name is not None:
        tag_filter = tag_name.strip()
        if not tag_filter or len(tag_filter) > 255:
            raise AgentValidationError("Tag filter must be 1..255 characters")
        stmt = (
            stmt.join(
                SnippetTag,
                (SnippetTag.snippet_id == Snippet.id) & (SnippetTag.organisation_id == org_id),
            )
            .join(
                Tag,
                (Tag.id == SnippetTag.tag_id) & (Tag.organisation_id == org_id),
            )
            .where(func.lower(Tag.name) == tag_filter.lower())
        )
    if search is not None:
        term = search.strip()
        if not term or len(term) > _MAX_SEARCH_LENGTH:
            raise AgentValidationError(f"Search must be 1..{_MAX_SEARCH_LENGTH} characters")
        escaped = _escape_like(term)
        stmt = stmt.where(Snippet.name.ilike(f"%{escaped}%", escape="\\") | Snippet.slug.ilike(f"%{escaped}%", escape="\\"))
    return stmt


async def list_snippets(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    folder_id: uuid.UUID | None = None,
    tag_name: str | None = None,
    search: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
    workspace_id: uuid.UUID | None = None,
) -> PageResult[Snippet]:
    """List live snippets with folder, tag and bounded text filters and cursor pagination."""
    stmt = _snippet_list_query(org_id, workspace_id=workspace_id, folder_id=folder_id, tag_name=tag_name, search=search)
    paginator = CursorPaginator(sort_field="updated_at", sort_dir="desc")
    page = await paginator.paginate(
        session,
        stmt,
        cursor=cursor,
        limit=limit,
        model=Snippet,
        compute_total=True,
    )
    return PageResult(
        items=list(page.items),
        total=page.total or 0,
        page=1,
        page_size=limit,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


async def create_snippet(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    slug: str,
    kind: str,
    folder_id: uuid.UUID | None = None,
) -> Snippet:
    """Create a live snippet identity."""
    validated_name, validated_slug, validated_kind = _validate_identity_fields(name, slug, kind)
    snippet = Snippet(
        organisation_id=org_id,
        workspace_id=workspace_id,
        visibility="org",
        name=validated_name,
        slug=validated_slug,
        kind=validated_kind,
        folder_id=folder_id,
    )
    session.add(snippet)
    await session.flush()
    return snippet


async def update_snippet(
    session: AsyncSession,
    snippet_id: uuid.UUID,
    updates: dict[str, Any],
    *,
    org_id: uuid.UUID,
) -> Snippet | None:
    """Update a live snippet's metadata without changing its immutable slug or kind."""
    snippet = await get_snippet(session, snippet_id, org_id=org_id)
    if snippet is None:
        return None
    cleaned = dict(updates)
    if "name" in cleaned:
        name = cleaned["name"]
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
            raise AgentValidationError("Snippet name must be 1..255 characters")
        cleaned["name"] = name.strip()
    cleaned.pop("slug", None)
    cleaned.pop("kind", None)
    apply_updates(snippet, cleaned)
    await session.flush()
    return snippet


async def snippet_is_referenced(session: AsyncSession, snippet_id: uuid.UUID, *, org_id: uuid.UUID) -> bool:
    """Return whether any agent version references a version of this snippet."""
    result = await session.execute(
        select(AgentVersionSnippet.id)
        .join(SnippetVersion, SnippetVersion.id == AgentVersionSnippet.snippet_version_id)
        .where(
            SnippetVersion.snippet_id == snippet_id,
            SnippetVersion.organisation_id == org_id,
            AgentVersionSnippet.organisation_id == org_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def delete_snippet(session: AsyncSession, snippet_id: uuid.UUID, *, org_id: uuid.UUID) -> bool:
    """Soft-delete a snippet when no agent version references its versions."""
    snippet = await get_snippet(session, snippet_id, org_id=org_id)
    if snippet is None:
        return False
    if await snippet_is_referenced(session, snippet_id, org_id=org_id):
        raise AgentConflictError("Snippet is referenced by an agent version and cannot be deleted")
    await session.execute(delete(SnippetTag).where(SnippetTag.organisation_id == org_id, SnippetTag.snippet_id == snippet_id))
    snippet.deleted_at = datetime.now(UTC)
    await session.flush()
    return True


async def get_snippet_version(
    session: AsyncSession,
    snippet_id: uuid.UUID,
    version_no: int,
    *,
    org_id: uuid.UUID,
) -> SnippetVersion | None:
    """Return one snippet version by its owning snippet and monotonic version number."""
    result = await session.execute(
        select(SnippetVersion).where(
            SnippetVersion.snippet_id == snippet_id,
            SnippetVersion.version_no == version_no,
            SnippetVersion.organisation_id == org_id,
        )
    )
    return result.scalar_one_or_none()


async def get_snippet_version_by_id(
    session: AsyncSession,
    snippet_version_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> SnippetVersion | None:
    """Return one snippet version by id."""
    result = await session.execute(
        select(SnippetVersion).where(
            SnippetVersion.id == snippet_version_id,
            SnippetVersion.organisation_id == org_id,
        )
    )
    return result.scalar_one_or_none()


async def list_snippet_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    snippet_id: uuid.UUID,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[SnippetVersion]:
    """List a snippet's versions newest first with cursor pagination."""
    stmt = select(SnippetVersion).where(
        SnippetVersion.snippet_id == snippet_id,
        SnippetVersion.organisation_id == org_id,
    )
    paginator = CursorPaginator(sort_field="created_at", sort_dir="desc")
    page = await paginator.paginate(
        session,
        stmt,
        cursor=cursor,
        limit=limit,
        model=SnippetVersion,
        compute_total=True,
    )
    return PageResult(
        items=list(page.items),
        total=page.total or 0,
        page=1,
        page_size=limit,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


async def create_snippet_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    snippet_id: uuid.UUID,
    body: str,
    body_sha256: str,
    config_json: dict[str, Any],
    created_by: uuid.UUID | None,
) -> SnippetVersion:
    """Append the next immutable snippet version under a snippet row lock."""
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    snippet_row = (await session.execute(select(Snippet).where(Snippet.id == snippet_id, Snippet.organisation_id == org_id).with_for_update())).scalar_one_or_none()
    if snippet_row is None:
        raise AgentNotFoundError("Snippet not found")
    latest = (
        await session.execute(
            select(func.max(SnippetVersion.version_no)).where(
                SnippetVersion.snippet_id == snippet_id,
                SnippetVersion.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    version = SnippetVersion(
        organisation_id=org_id,
        snippet_id=snippet_id,
        version_no=(latest or 0) + 1,
        body=body,
        body_sha256=body_sha256,
        config_json=config_json,
        created_by=created_by,
    )
    session.add(version)
    snippet_row.updated_at = datetime.now(UTC)
    await session.flush()
    return version


async def latest_versions_for_snippets(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    snippet_ids: list[uuid.UUID],
) -> dict[uuid.UUID, SnippetVersion]:
    """Return the highest-numbered version for each requested snippet."""
    if not snippet_ids:
        return {}
    ranked = (
        select(
            SnippetVersion.id.label("version_id"),
            func.row_number().over(partition_by=SnippetVersion.snippet_id, order_by=SnippetVersion.version_no.desc()).label("rank_no"),
        )
        .where(
            SnippetVersion.organisation_id == org_id,
            SnippetVersion.snippet_id.in_(snippet_ids),
        )
        .subquery()
    )
    result = await session.execute(select(SnippetVersion).join(ranked, ranked.c.version_id == SnippetVersion.id).where(ranked.c.rank_no == 1))
    return {version.snippet_id: version for version in result.scalars().all()}
