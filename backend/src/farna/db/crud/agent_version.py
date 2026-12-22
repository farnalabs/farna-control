"""Org-scoped CRUD for agent versions and their write-once child tables."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.agent import Agent
from farna.db.models.agent_version import (
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
)


@dataclass
class AgentVersionChildren:
    """Child rows belonging to one agent version."""

    snippets: list[AgentVersionSnippet]
    files: list[AgentVersionFile]
    mcp_servers: list[AgentVersionMcpServer]
    secret_refs: list[AgentVersionSecretRef]


async def get_agent(session: AsyncSession, agent_id: uuid.UUID, *, org_id: uuid.UUID) -> Agent | None:
    """Return an agent identity owned by the organisation."""
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.organisation_id == org_id))
    return result.scalar_one_or_none()


async def lock_agent(session: AsyncSession, agent_id: uuid.UUID, *, org_id: uuid.UUID) -> Agent | None:
    """Lock an agent identity row for version allocation and publication."""
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.organisation_id == org_id).with_for_update())
    return result.scalar_one_or_none()


async def get_agent_version(session: AsyncSession, version_id: uuid.UUID, *, org_id: uuid.UUID) -> AgentVersion | None:
    """Return an agent version owned by the organisation."""
    result = await session.execute(select(AgentVersion).where(AgentVersion.id == version_id, AgentVersion.organisation_id == org_id))
    return result.scalar_one_or_none()


async def lock_agent_version(
    session: AsyncSession,
    version_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> AgentVersion | None:
    """Lock one agent version row for a draft edit or publication."""
    result = await session.execute(select(AgentVersion).where(AgentVersion.id == version_id, AgentVersion.organisation_id == org_id).with_for_update())
    return result.scalar_one_or_none()


async def next_version_no(session: AsyncSession, *, org_id: uuid.UUID, agent_id: uuid.UUID) -> int:
    """Return the next monotonic version number for an agent."""
    latest = (
        await session.execute(
            select(func.max(AgentVersion.version_no)).where(
                AgentVersion.agent_id == agent_id,
                AgentVersion.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    return int(latest or 0) + 1


async def create_agent_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_no: int,
    fields: dict[str, Any],
) -> AgentVersion:
    """Insert a draft agent version row."""
    version = AgentVersion(
        organisation_id=org_id,
        agent_id=agent_id,
        version_no=version_no,
        status="draft",
        **fields,
    )
    session.add(version)
    await session.flush()
    return version


async def update_agent_version_fields(version: AgentVersion, updates: dict[str, Any]) -> AgentVersion:
    """Apply scalar field updates to an agent version row."""
    apply_updates(version, updates)
    return version


async def list_agent_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[AgentVersion]:
    """List one agent's versions newest first with optional status filter."""
    stmt = select(AgentVersion).where(
        AgentVersion.agent_id == agent_id,
        AgentVersion.organisation_id == org_id,
    )
    if status is not None:
        stmt = stmt.where(AgentVersion.status == status)
    paginator = CursorPaginator(sort_field="created_at", sort_dir="desc")
    page = await paginator.paginate(
        session,
        stmt,
        cursor=cursor,
        limit=limit,
        model=AgentVersion,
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


async def children_for_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_ids: list[uuid.UUID],
) -> dict[uuid.UUID, AgentVersionChildren]:
    """Load child rows for a set of agent versions grouped by version id."""
    grouped: dict[uuid.UUID, AgentVersionChildren] = {version_id: AgentVersionChildren(snippets=[], files=[], mcp_servers=[], secret_refs=[]) for version_id in version_ids}
    if not version_ids:
        return grouped
    snippet_rows = (
        await session.execute(
            select(AgentVersionSnippet)
            .where(
                AgentVersionSnippet.organisation_id == org_id,
                AgentVersionSnippet.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionSnippet.agent_version_id, AgentVersionSnippet.ordinal, AgentVersionSnippet.id)
        )
    ).scalars()
    for snippet_row in snippet_rows:
        grouped.setdefault(snippet_row.agent_version_id, AgentVersionChildren([], [], [], [])).snippets.append(snippet_row)
    file_rows = (
        await session.execute(
            select(AgentVersionFile)
            .where(
                AgentVersionFile.organisation_id == org_id,
                AgentVersionFile.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionFile.agent_version_id, AgentVersionFile.path)
        )
    ).scalars()
    for file_row in file_rows:
        grouped.setdefault(file_row.agent_version_id, AgentVersionChildren([], [], [], [])).files.append(file_row)
    mcp_rows = (
        await session.execute(
            select(AgentVersionMcpServer)
            .where(
                AgentVersionMcpServer.organisation_id == org_id,
                AgentVersionMcpServer.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionMcpServer.agent_version_id, AgentVersionMcpServer.mcp_server_id)
        )
    ).scalars()
    for mcp_row in mcp_rows:
        grouped.setdefault(mcp_row.agent_version_id, AgentVersionChildren([], [], [], [])).mcp_servers.append(mcp_row)
    secret_rows = (
        await session.execute(
            select(AgentVersionSecretRef)
            .where(
                AgentVersionSecretRef.organisation_id == org_id,
                AgentVersionSecretRef.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionSecretRef.agent_version_id, AgentVersionSecretRef.env_var)
        )
    ).scalars()
    for secret_row in secret_rows:
        grouped.setdefault(secret_row.agent_version_id, AgentVersionChildren([], [], [], [])).secret_refs.append(secret_row)
    return grouped


async def children_for_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
) -> AgentVersionChildren:
    """Load child rows for one agent version."""
    grouped = await children_for_versions(session, org_id=org_id, version_ids=[version_id])
    return grouped.get(version_id, AgentVersionChildren([], [], [], []))


async def replace_agent_version_children(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
    snippets: list[dict[str, Any]] | None = None,
    files: list[dict[str, Any]] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    secret_refs: list[dict[str, Any]] | None = None,
) -> None:
    """Replace selected child-row collections of a draft agent version."""
    if snippets is not None:
        await session.execute(
            delete(AgentVersionSnippet).where(
                AgentVersionSnippet.organisation_id == org_id,
                AgentVersionSnippet.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in snippets:
            session.add(AgentVersionSnippet(organisation_id=org_id, agent_version_id=version_id, **row))
    if files is not None:
        await session.execute(
            delete(AgentVersionFile).where(
                AgentVersionFile.organisation_id == org_id,
                AgentVersionFile.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in files:
            session.add(AgentVersionFile(organisation_id=org_id, agent_version_id=version_id, **row))
    if mcp_servers is not None:
        await session.execute(
            delete(AgentVersionMcpServer).where(
                AgentVersionMcpServer.organisation_id == org_id,
                AgentVersionMcpServer.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in mcp_servers:
            session.add(AgentVersionMcpServer(organisation_id=org_id, agent_version_id=version_id, **row))
    if secret_refs is not None:
        await session.execute(
            delete(AgentVersionSecretRef).where(
                AgentVersionSecretRef.organisation_id == org_id,
                AgentVersionSecretRef.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in secret_refs:
            session.add(AgentVersionSecretRef(organisation_id=org_id, agent_version_id=version_id, **row))
    await session.flush()


async def version_is_parent_of_another(session: AsyncSession, *, org_id: uuid.UUID, version_id: uuid.UUID) -> bool:
    """Return whether another agent version extends this version."""
    result = await session.execute(
        select(AgentVersion.id)
        .where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.parent_version_id == version_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def latest_published_version_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    exclude_id: uuid.UUID,
) -> uuid.UUID | None:
    """Return the highest-numbered published version for an agent other than one excluded version."""
    result = await session.execute(
        select(AgentVersion.id)
        .where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.agent_id == agent_id,
            AgentVersion.status == "published",
            AgentVersion.id != exclude_id,
        )
        .order_by(AgentVersion.version_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()
