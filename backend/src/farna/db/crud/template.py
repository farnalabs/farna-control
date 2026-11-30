"""CRUD for pipeline templates (library_primitives with type='pipeline_template')."""

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult
from farna.db.models.library_primitive import LibraryPrimitive

TEMPLATE_TYPE = "pipeline_template"


async def list_templates(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    page: int = 1,
    page_size: int = 20,
    category: str | None = None,
    search: str | None = None,
) -> PageResult[LibraryPrimitive]:
    # FAR-2684: carry an explicit organisation predicate so the template list is
    # never scoped by row-level security alone. ``organisation_id`` is NOT NULL
    # on ``library_primitives`` and there are no null-org shared rows (the native
    # built-ins live in the library-registry sentinel organisation and are merged
    # in memory by the library listing, not read here), so clamping to the
    # caller's org hides nothing it should show and closes the BYPASSRLS /
    # misconfigured-RLS hole.
    # ``org_id`` is REQUIRED (no ``None`` default) so a future caller cannot
    # silently fall back to the RLS-only shape.
    conditions = [
        LibraryPrimitive.primitive_type == TEMPLATE_TYPE,
        LibraryPrimitive.organisation_id == org_id,
    ]
    if category is not None:
        conditions.append(LibraryPrimitive.category == category)
    if search is not None and search.strip():
        term = f"%{search.strip()}%"
        conditions.append(LibraryPrimitive.name.ilike(term))

    count_stmt = select(func.count()).select_from(LibraryPrimitive)
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    try:
        total = (await session.execute(count_stmt)).scalar_one()
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)

    offset = (page - 1) * page_size
    items_stmt = select(LibraryPrimitive).where(*conditions).order_by(LibraryPrimitive.created_at.desc()).offset(offset).limit(page_size)
    items = list((await session.execute(items_stmt)).scalars())

    has_more = (offset + len(items)) < total
    return PageResult(items=items, total=total, page=page, page_size=page_size, has_more=has_more)


async def get_template(
    session: AsyncSession,
    template_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> LibraryPrimitive | None:
    # FAR-2928: carry an explicit organisation predicate before any
    # credential-bearing template content is materialised. Without it a lookup
    # was scoped by row-level security alone, so a BYPASSRLS / misconfigured-RLS
    # session could return another organisation's template (and the
    # from-template route would clone its secrets into the caller's org).
    # Mirrors ``list_templates`` (FAR-2684). ``org_id`` is keyword-only and
    # REQUIRED (no ``None`` default) so a future caller cannot silently fall
    # back to the RLS-only shape.
    result = await session.execute(
        select(LibraryPrimitive).where(
            LibraryPrimitive.id == template_id,
            LibraryPrimitive.primitive_type == TEMPLATE_TYPE,
            LibraryPrimitive.organisation_id == org_id,
        )
    )
    return result.scalar_one_or_none()


def _agent_count_from_content(content: dict[str, Any]) -> int:
    agents = content.get("agents", [])
    return len(agents)


def _preview_data_from_content(content: dict[str, Any]) -> dict[str, Any]:
    nodes = content.get("graph_nodes", [])
    edges = content.get("edges", [])
    return {
        "nodes": [
            {
                "id": n.get("id", ""),
                "label": n.get("label", ""),
                "node_type": n.get("node_type", "agent"),
            }
            for n in nodes
        ],
        "edges": [
            {
                "source": e.get("source_node_id", ""),
                "target": e.get("target_node_id", ""),
                "edge_type": e.get("edge_type", "normal"),
            }
            for e in edges
        ],
    }
