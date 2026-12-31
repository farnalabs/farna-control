"""Org-scoped CRUD for snippet tags and snippet-tag links."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_errors import AgentValidationError
from farna.db.models.snippet import Snippet, SnippetTag, Tag


def _validate_tag_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise AgentValidationError("Tag name must be 1..255 characters")
    return name.strip()


async def list_tags(session: AsyncSession, *, org_id: uuid.UUID) -> list[Tag]:
    """List all tags owned by an organisation ordered by lower-cased name."""
    result = await session.execute(select(Tag).where(Tag.organisation_id == org_id).order_by(func.lower(Tag.name), Tag.id))
    return list(result.scalars().all())


async def get_tag(session: AsyncSession, tag_id: uuid.UUID, *, org_id: uuid.UUID) -> Tag | None:
    """Return one tag owned by the organisation."""
    result = await session.execute(select(Tag).where(Tag.id == tag_id, Tag.organisation_id == org_id))
    return result.scalar_one_or_none()


async def create_tag(session: AsyncSession, *, org_id: uuid.UUID, name: str) -> Tag:
    """Create an org-scoped tag with a validated name."""
    tag = Tag(organisation_id=org_id, name=_validate_tag_name(name))
    session.add(tag)
    await session.flush()
    return tag


async def delete_tag(session: AsyncSession, tag_id: uuid.UUID, *, org_id: uuid.UUID) -> bool:
    """Delete a tag and detach it from every snippet."""
    tag = await get_tag(session, tag_id, org_id=org_id)
    if tag is None:
        return False
    await session.execute(delete(SnippetTag).where(SnippetTag.organisation_id == org_id, SnippetTag.tag_id == tag_id))
    await session.delete(tag)
    await session.flush()
    return True


async def tags_for_snippet(session: AsyncSession, *, org_id: uuid.UUID, snippet_id: uuid.UUID) -> list[Tag]:
    """Return tags attached to one snippet ordered by name."""
    result = await session.execute(
        select(Tag)
        .join(SnippetTag, SnippetTag.tag_id == Tag.id)
        .where(
            Tag.organisation_id == org_id,
            SnippetTag.organisation_id == org_id,
            SnippetTag.snippet_id == snippet_id,
        )
        .order_by(func.lower(Tag.name), Tag.id)
    )
    return list(result.scalars().all())


async def tags_for_snippets(session: AsyncSession, *, org_id: uuid.UUID, snippet_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    """Return tag names grouped by snippet id for a page of snippets."""
    grouped: dict[uuid.UUID, list[str]] = {sid: [] for sid in snippet_ids}
    if not snippet_ids:
        return grouped
    result = await session.execute(
        select(SnippetTag.snippet_id, Tag.name)
        .join(Tag, Tag.id == SnippetTag.tag_id)
        .where(
            SnippetTag.organisation_id == org_id,
            SnippetTag.snippet_id.in_(snippet_ids),
            Tag.organisation_id == org_id,
        )
        .order_by(func.lower(Tag.name), Tag.id)
    )
    for snippet_id, name in result.all():
        grouped.setdefault(snippet_id, []).append(name)
    return grouped


async def resolve_tag_ids(session: AsyncSession, *, org_id: uuid.UUID, names: list[str]) -> list[uuid.UUID]:
    """Resolve or create tags by name and return their ids deterministically."""
    normalised: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = _validate_tag_name(raw)
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        normalised.append(name)
    existing = await list_tags(session, org_id=org_id)
    by_lower = {tag.name.lower(): tag for tag in existing}
    result_ids: list[uuid.UUID] = []
    for name in normalised:
        tag = by_lower.get(name.lower())
        if tag is None:
            tag = await create_tag(session, org_id=org_id, name=name)
            by_lower[name.lower()] = tag
        result_ids.append(tag.id)
    return result_ids


async def set_snippet_tags(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    snippet_id: uuid.UUID,
    names: list[str],
) -> list[Tag]:
    """Atomically replace the tag set attached to one snippet."""
    snippet = (await session.execute(select(Snippet).where(Snippet.id == snippet_id, Snippet.organisation_id == org_id))).scalar_one_or_none()
    if snippet is None:
        raise AgentValidationError("Snippet does not exist in this organisation")
    tag_ids = await resolve_tag_ids(session, org_id=org_id, names=names)
    await session.execute(delete(SnippetTag).where(SnippetTag.organisation_id == org_id, SnippetTag.snippet_id == snippet_id))
    for tag_id in tag_ids:
        session.add(SnippetTag(organisation_id=org_id, snippet_id=snippet_id, tag_id=tag_id))
    await session.flush()
    return await tags_for_snippet(session, org_id=org_id, snippet_id=snippet_id)
