"""Unit coverage for the idempotent agent-version backfill service (FAR-3516)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.core.agent_backfill import BackfillReport, backfill_existing_agents
from farna.db.crud.agent_version import create_initial_published_version
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.base import Base

_ORG_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_TABLES = [Agent.__table__, AgentVersion.__table__]


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as value:
        yield value
    await engine.dispose()


_BASE_TIME = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


async def _seed_agent(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    created_at: datetime,
    slug: str | None = None,
    deleted_at: datetime | None = None,
    **overrides: object,
) -> Agent:
    agent = Agent(
        id=overrides.pop("id", uuid.uuid4()),
        organisation_id=org_id,
        account_id=overrides.pop("account_id", uuid.uuid4()),
        name=name,
        slug=slug,
        created_at=created_at,
        updated_at=created_at,
        deleted_at=deleted_at,
        prompt_template=str(overrides.pop("prompt_template", f"prompt for {name}")),
        **overrides,
    )
    session.add(agent)
    await session.flush()
    return agent


async def test_backfill_creates_published_v1_with_collision_safe_slugs_and_is_idempotent(session: AsyncSession) -> None:
    first = await _seed_agent(session, org_id=_ORG_A, name="PR Reviewer", created_at=_BASE_TIME)
    second = await _seed_agent(session, org_id=_ORG_A, name="pr reviewer", created_at=_BASE_TIME + timedelta(seconds=1), prompt_template="second prompt")
    third = await _seed_agent(session, org_id=_ORG_A, name="PR Reviewer!", created_at=_BASE_TIME + timedelta(seconds=2))
    soft_deleted = await _seed_agent(
        session,
        org_id=_ORG_A,
        name="Retired Reviewer",
        created_at=_BASE_TIME + timedelta(seconds=3),
        deleted_at=_BASE_TIME + timedelta(days=1),
    )
    other_org = await _seed_agent(session, org_id=_ORG_B, name="PR Reviewer", created_at=_BASE_TIME)

    org_a_report = await backfill_existing_agents(session, organisation_id=_ORG_A)
    assert org_a_report == BackfillReport(agents_considered=4, versions_created=4, versions_linked=0, slugs_assigned=4)
    await session.refresh(first)
    await session.refresh(second)
    await session.refresh(third)
    await session.refresh(soft_deleted)
    await session.refresh(other_org)
    slugs = [first.slug, second.slug, third.slug]
    assert len(set(slugs)) == 3
    assert first.slug == "pr-reviewer"
    assert second.slug == "pr-reviewer-2"
    assert third.slug == "pr-reviewer-3"
    assert soft_deleted.slug == "retired-reviewer"
    assert other_org.slug is None
    assert other_org.current_version_id is None
    for agent in (first, second, third, soft_deleted):
        assert agent.current_version_id is not None
        version = (await session.execute(select(AgentVersion).where(AgentVersion.id == agent.current_version_id))).scalar_one()
        assert version.agent_id == agent.id
        assert version.version_no == 1
        assert version.status == "published"
        assert version.kind == "inline_llm"
        assert version.source == "migration"
        assert version.prompt_template == agent.prompt_template
    second_version = (await session.execute(select(AgentVersion).where(AgentVersion.id == second.current_version_id))).scalar_one()
    assert second_version.prompt_template == "second prompt"

    global_report = await backfill_existing_agents(session)
    assert global_report == BackfillReport(agents_considered=5, versions_created=1, versions_linked=0, slugs_assigned=1)
    await session.refresh(other_org)
    assert other_org.slug == "pr-reviewer"
    assert other_org.current_version_id is not None

    versions_before = (await session.execute(select(AgentVersion))).scalars().all()
    rerun = await backfill_existing_agents(session)
    assert rerun == BackfillReport(agents_considered=5, versions_created=0, versions_linked=0, slugs_assigned=0)
    versions_after = (await session.execute(select(AgentVersion))).scalars().all()
    assert len(versions_after) == len(versions_before)
    assert other_org.current_version_id is not None


async def test_backfill_preserves_existing_slug_and_links_existing_published_v1(session: AsyncSession) -> None:
    agent = await _seed_agent(session, org_id=_ORG_A, name="Named Agent", slug="custom-slug", created_at=_BASE_TIME)
    existing = await create_initial_published_version(session, agent, source="authored")
    agent.current_version_id = None
    await session.flush()
    report = await backfill_existing_agents(session, organisation_id=_ORG_A)
    assert report == BackfillReport(agents_considered=1, versions_created=0, versions_linked=1, slugs_assigned=0)
    await session.refresh(agent)
    assert agent.slug == "custom-slug"
    assert agent.current_version_id == existing.id
    versions = (await session.execute(select(AgentVersion).where(AgentVersion.agent_id == agent.id))).scalars().all()
    assert len(versions) == 1


async def test_backfill_rejects_non_published_v1_and_non_inline_kind(session: AsyncSession) -> None:
    agent = await _seed_agent(session, org_id=_ORG_A, name="Draft V1", created_at=_BASE_TIME)
    draft = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=_ORG_A,
        agent_id=agent.id,
        version_no=1,
        status="draft",
        kind="inline_llm",
        source="authored",
        required_environment_capabilities=[],
        permissions_json={},
    )
    session.add(draft)
    await session.flush()
    with pytest.raises(RuntimeError, match="non-published v1 version"):
        await backfill_existing_agents(session, organisation_id=_ORG_A)
    await session.rollback()

    harness_agent = await _seed_agent(
        session,
        org_id=_ORG_A,
        name="Harness Agent",
        created_at=_BASE_TIME,
        kind="harness",
    )
    assert harness_agent.kind == "harness"
    with pytest.raises(RuntimeError, match="only inline_llm agents can be backfilled"):
        await backfill_existing_agents(session, organisation_id=_ORG_A)


async def test_backfill_gives_existing_versions_agents_a_missing_slug(session: AsyncSession) -> None:
    agent = await _seed_agent(session, org_id=_ORG_A, name="Already Versioned", created_at=_BASE_TIME)
    version = await create_initial_published_version(session, agent, source="authored")
    report = await backfill_existing_agents(session, organisation_id=_ORG_A)
    assert report == BackfillReport(agents_considered=1, versions_created=0, versions_linked=0, slugs_assigned=1)
    await session.refresh(agent)
    assert agent.slug == "already-versioned"
    assert agent.current_version_id == version.id
