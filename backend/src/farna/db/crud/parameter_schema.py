"""Org-scoped CRUD for ParameterSchema.

Deletion protection: delete_schema refuses if any Agent or ParameterSet
references this schema.
"""

import uuid
from typing import Any, TypeGuard

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.parameter_set import ParameterSet
from farna.db.soft_delete import include_soft_deleted


async def create_schema(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    description: str | None,
    parameters: list[dict[str, Any]],
    account_id: uuid.UUID,
) -> ParameterSchema:
    schema = ParameterSchema(
        organisation_id=org_id,
        workspace_id=workspace_id,
        visibility="org",
        name=name,
        description=description,
        parameters=parameters,
        account_id=account_id,
    )
    session.add(schema)
    await session.flush()
    return schema


async def get_schema(
    session: AsyncSession,
    schema_id: uuid.UUID,
) -> ParameterSchema | None:
    result = await session.execute(select(ParameterSchema).where(ParameterSchema.id == schema_id))
    return result.scalar_one_or_none()


def schema_is_owned_by(schema: ParameterSchema | None, org_id: uuid.UUID) -> TypeGuard[ParameterSchema]:
    """True when ``schema`` exists and belongs to ``org_id``.

    The single org-ownership predicate. ``get_owned_schema`` builds on it for the
    agent-binding paths; the parameter-schema endpoints
    (``_assert_owns_parameter_schema``) apply it to a schema they already loaded,
    so all three surfaces agree on which schema the caller owns.
    """
    return schema is not None and schema.organisation_id == org_id


async def get_owned_schema(
    session: AsyncSession,
    schema_id: uuid.UUID,
    org_id: uuid.UUID,
) -> ParameterSchema | None:
    """Return the schema iff it exists and belongs to ``org_id``.

    Single source of the org-ownership predicate (``schema_is_owned_by``) shared
    by the REST agent binding validator (``_resolve_parameter_schema_ref``), the
    MCP ``create_agent`` binding check (``_parameter_schema_binding_error``) and
    the parameter-schema endpoints (``_assert_owns_parameter_schema``), so the
    three surfaces (422 / ``validation_failed`` / 404 shapes) cannot drift on
    which schema they treat as owned by the caller. Returns ``None`` for a
    missing id or a schema owned by another organisation. Liveness
    (``deleted_at``) is a separate concern the caller applies: the binding paths
    reject a soft-deleted schema, while the parameter-schema endpoints
    (including restore) still resolve one.
    """
    schema = await get_schema(session, schema_id)
    return schema if schema_is_owned_by(schema, org_id) else None


async def list_schemas(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    cursor: str | None = None,
    page: int = 1,
    limit: int = 20,
) -> PageResult[ParameterSchema]:
    q = select(ParameterSchema).where(ParameterSchema.organisation_id == org_id).where(ParameterSchema.deleted_at.is_(None))
    if workspace_id is not None:
        q = q.where(ParameterSchema.workspace_id == workspace_id)
    count_stmt = select(func.count()).select_from(ParameterSchema).where(ParameterSchema.organisation_id == org_id).where(ParameterSchema.deleted_at.is_(None))
    if workspace_id is not None:
        count_stmt = count_stmt.where(ParameterSchema.workspace_id == workspace_id)
    total_result = await session.execute(count_stmt)
    total = total_result.scalar_one()

    if cursor is not None:
        paginator = CursorPaginator()
        cp = await paginator.paginate(
            session,
            q,
            cursor=cursor,
            limit=limit,
            model=ParameterSchema,
            compute_total=False,
        )
        return PageResult(
            items=cp.items,
            total=total,
            page=1,
            page_size=limit,
            next_cursor=cp.next_cursor,
            has_more=cp.has_more,
        )

    current_page = max(page, 1)
    offset = (current_page - 1) * limit
    items = list((await session.execute(q.order_by(ParameterSchema.created_at.desc(), ParameterSchema.id.desc()).offset(offset).limit(limit + 1))).scalars())
    has_more = len(items) > limit
    items = items[:limit]
    return PageResult(items=items, total=total, page=current_page, page_size=limit, has_more=has_more)


async def update_schema(
    session: AsyncSession,
    schema_id: uuid.UUID,
    *,
    name: str | None = None,
    description: str | None = None,
    parameters: list[dict[str, Any]] | None = None,
    version: int,
) -> ParameterSchema | None:
    # FAR-1825: bound the request transaction's first row lock. Reached by the
    # REST PATCH / parameter-schema PUT and the MCP update tool; a contended
    # parameter-schema row must surface 55P03 (409), never an unbounded wait.
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(
        select(ParameterSchema)
        .where(
            ParameterSchema.id == schema_id,
            ParameterSchema.version == version,
        )
        .with_for_update()
    )
    schema = result.scalar_one_or_none()
    if schema is None:
        return None
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if description is not None:
        updates["description"] = description
    if parameters is not None:
        updates["parameters"] = parameters
    apply_updates(schema, updates)
    schema.version += 1
    await session.flush()
    return schema


async def soft_delete_schema(session: AsyncSession, schema_id: uuid.UUID) -> ParameterSchema | None:
    result = await session.execute(update(ParameterSchema).where(ParameterSchema.id == schema_id, ParameterSchema.deleted_at.is_(None)).values(deleted_at=func.now()).returning(ParameterSchema))
    await session.flush()
    return result.scalar_one_or_none()


async def restore_schema(session: AsyncSession, schema_id: uuid.UUID) -> ParameterSchema | None:
    result = await session.execute(update(ParameterSchema).where(ParameterSchema.id == schema_id, ParameterSchema.deleted_at.is_not(None)).values(deleted_at=None).returning(ParameterSchema))
    await session.flush()
    return result.scalar_one_or_none()


async def delete_schema(
    session: AsyncSession,
    schema_id: uuid.UUID,
) -> bool:
    agent_count = (await session.execute(include_soft_deleted(select(func.count()).select_from(Agent).where(Agent.parameter_schema_id == schema_id)))).scalar_one()
    if agent_count:
        return False

    version_count = (await session.execute(select(func.count()).select_from(AgentVersion).where(AgentVersion.parameter_schema_id == schema_id))).scalar_one()
    if version_count:
        return False

    set_count = (await session.execute(select(func.count()).select_from(ParameterSet).where(ParameterSet.parameter_schema_id == schema_id))).scalar_one()
    if set_count:
        return False

    result = await session.execute(select(ParameterSchema).where(ParameterSchema.id == schema_id))
    schema = result.scalar_one_or_none()
    if schema is None:
        return False
    await session.delete(schema)
    await session.flush()
    return True


async def get_schema_references(
    session: AsyncSession,
    schema_id: uuid.UUID,
) -> dict[str, list[uuid.UUID]]:
    refs: dict[str, list[uuid.UUID]] = {"agents": [], "sets": []}

    agent_results = await session.execute(include_soft_deleted(select(Agent.id).where(Agent.parameter_schema_id == schema_id)))
    agent_ids = set(agent_results.scalars().all())
    version_results = await session.execute(select(AgentVersion.agent_id).where(AgentVersion.parameter_schema_id == schema_id))
    agent_ids.update(version_results.scalars().all())
    refs["agents"] = sorted(agent_ids, key=str)

    set_results = await session.execute(select(ParameterSet.id).where(ParameterSet.parameter_schema_id == schema_id))
    refs["sets"] = list(set_results.scalars().all())

    return refs
