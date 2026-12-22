"""Org-scoped filtered agent listing."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult
from farna.db.models.agent import Agent


async def list_agents_by_kind(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: str | None,
    page: int = 1,
    page_size: int = 20,
) -> PageResult[Agent]:
    """List organisation agents with an optional kind filter."""
    base = select(Agent).where(Agent.organisation_id == org_id)
    if kind is not None:
        base = base.where(Agent.kind == kind)
    total_query = select(func.count()).select_from(Agent).where(Agent.organisation_id == org_id)
    if kind is not None:
        total_query = total_query.where(Agent.kind == kind)
    total = (await session.execute(total_query)).scalar_one()
    offset = (page - 1) * page_size
    items = list((await session.execute(base.order_by(Agent.created_at.desc(), Agent.id.desc()).offset(offset).limit(page_size))).scalars())
    has_more = (offset + len(items)) < total
    return PageResult(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        has_more=has_more,
    )
