"""Idempotent backfill of existing Agents into published inline agent versions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_version import (
    INLINE_AGENT_KIND,
    collision_safe_slug,
    create_initial_published_version,
    slugify_agent_name,
)
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.soft_delete import include_soft_deleted

FARNA_AGENTS_FLAG = "farna_agents"


@dataclass(frozen=True)
class BackfillReport:
    """Counts from one idempotent backfill pass."""

    agents_considered: int
    versions_created: int
    versions_linked: int
    slugs_assigned: int


def _check_inline_kind(agent: Agent) -> None:
    if agent.kind not in (None, INLINE_AGENT_KIND):
        raise RuntimeError(f"agent {agent.id} has kind {agent.kind!r}; only inline_llm agents can be backfilled")


async def _existing_v1_versions(session: AsyncSession, agent_ids: list[uuid.UUID]) -> dict[uuid.UUID, AgentVersion]:
    if not agent_ids:
        return {}
    result = await session.execute(
        select(AgentVersion).where(
            AgentVersion.agent_id.in_(agent_ids),
            AgentVersion.version_no == 1,
        )
    )
    return {version.agent_id: version for version in result.scalars().all()}


async def backfill_existing_agents(session: AsyncSession, *, organisation_id: uuid.UUID | None = None) -> BackfillReport:
    """Backfill every Agent without a current published version and assign missing slugs.

    Idempotent: a second pass creates nothing, links nothing and assigns no slug.
    The caller owns the transaction and the RLS organisation context.
    """
    statement = select(Agent).order_by(Agent.organisation_id, Agent.created_at, Agent.id)
    if organisation_id is not None:
        statement = statement.where(Agent.organisation_id == organisation_id)
    agents = list((await session.execute(include_soft_deleted(statement))).scalars().all())

    taken_by_org: dict[uuid.UUID, set[str]] = {}
    pending: list[Agent] = []
    for agent in agents:
        taken_by_org.setdefault(agent.organisation_id, set())
        if agent.slug is not None:
            taken_by_org[agent.organisation_id].add(agent.slug)
        if agent.current_version_id is None:
            pending.append(agent)

    existing_v1 = await _existing_v1_versions(session, [agent.id for agent in pending])
    versions_created = 0
    versions_linked = 0
    slugs_assigned = 0
    for agent in agents:
        _check_inline_kind(agent)
        taken = taken_by_org[agent.organisation_id]
        if agent.slug is None:
            slug = collision_safe_slug(slugify_agent_name(agent.name), taken)
            taken.add(slug)
            agent.slug = slug
            slugs_assigned += 1
        if agent.current_version_id is not None:
            continue
        version = existing_v1.get(agent.id)
        if version is not None:
            if version.status != "published":
                raise RuntimeError(f"agent {agent.id} already has a non-published v1 version {version.id}")
            agent.current_version_id = version.id
            versions_linked += 1
            continue
        await create_initial_published_version(session, agent, source="migration")
        versions_created += 1
    await session.flush()
    return BackfillReport(
        agents_considered=len(agents),
        versions_created=versions_created,
        versions_linked=versions_linked,
        slugs_assigned=slugs_assigned,
    )
