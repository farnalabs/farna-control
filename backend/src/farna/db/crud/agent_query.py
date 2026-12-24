"""Org-scoped filtered agent listing."""

from __future__ import annotations

import uuid

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult
from farna.db.crud.pagination import CursorPaginator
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
) -> PageResult[Agent]:
    """List organisation agents with optional kind/catalogue filters and cursor pagination."""
    base = select(Agent).where(Agent.organisation_id == org_id)
    if kind is not None:
        base = base.where(Agent.kind == kind)
    if catalogue_only:
        base = base.where(Agent.catalogue_source.is_not(None))
    if page <= 1:
        paginator = CursorPaginator(sort_field="created_at", sort_dir="desc")
        paginated = base
        if cursor is not None:
            cursor_value_str, cursor_id = paginator.decode_cursor(cursor)
            cursor_value = paginator._parse_cursor_value(cursor_value_str)
            paginator._validate_cursor_value_type(cursor_value, Agent.created_at)
            bind = session.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            cursor_time_expr = func.datetime(cursor_value) if dialect_name == "sqlite" else cursor_value
            paginated = paginated.where(
                or_(
                    Agent.created_at < cursor_time_expr,
                    and_(Agent.created_at == cursor_time_expr, Agent.id < cursor_id),
                )
            )
        rows = list((await session.execute(paginated.order_by(Agent.created_at.desc(), Agent.id.desc()).limit(page_size + 1))).scalars().all())
        has_more = len(rows) > page_size
        items = rows[:page_size]
        next_cursor = paginator.encode_cursor(items[-1].created_at, items[-1].id) if has_more and items else None
        total_query = select(func.count()).select_from(Agent).where(Agent.organisation_id == org_id)
        if kind is not None:
            total_query = total_query.where(Agent.kind == kind)
        if catalogue_only:
            total_query = total_query.where(Agent.catalogue_source.is_not(None))
        total = (await session.execute(total_query)).scalar_one()
        return PageResult(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            next_cursor=next_cursor,
            has_more=has_more,
        )
    total_query = select(func.count()).select_from(Agent).where(Agent.organisation_id == org_id)
    if kind is not None:
        total_query = total_query.where(Agent.kind == kind)
    if catalogue_only:
        total_query = total_query.where(Agent.catalogue_source.is_not(None))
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
