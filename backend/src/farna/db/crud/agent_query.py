"""Org-scoped filtered agent listing."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent import list_agents
from farna.db.crud.base import PageResult
from farna.db.models.agent import Agent


async def list_agents_by_kind(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: str | None,
    page: int = 1,
    page_size: int = 20,
    cursor: str | None = None,
    catalogue_only: bool = False,
    workspace_id: uuid.UUID | None = None,
) -> PageResult[Agent]:
    """List organisation agents with optional kind/catalogue filters and cursor pagination."""
    return await list_agents(
        session,
        org_id=org_id,
        kind=kind,
        page=page,
        page_size=page_size,
        cursor=cursor,
        catalogue_only=catalogue_only,
        workspace_id=workspace_id,
    )
