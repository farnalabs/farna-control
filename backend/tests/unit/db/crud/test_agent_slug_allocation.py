"""Unit coverage for collision-safe agent slug retry on the unique index."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.agent import _is_agent_slug_conflict, create_agent
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.base import Base

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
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


async def _seed_existing(session: AsyncSession, slug: str) -> Agent:
    agent = Agent(
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        name="Existing Agent",
        slug=slug,
        prompt_template="existing",
    )
    session.add(agent)
    await session.flush()
    return agent


def test_is_agent_slug_conflict_detects_postgres_constraint_and_sqlite_message() -> None:
    postgres_orig = SimpleNamespace(diag=SimpleNamespace(constraint_name="uq_agents_org_slug_live"))
    assert _is_agent_slug_conflict(IntegrityError("stmt", {}, postgres_orig)) is True
    sqlite_orig = Exception("UNIQUE constraint failed: agents.organisation_id, agents.slug")
    assert _is_agent_slug_conflict(IntegrityError("stmt", {}, sqlite_orig)) is True
    unrelated = Exception("UNIQUE constraint failed: agent_versions.organisation_id, agent_versions.agent_id, agent_versions.version_no")
    assert _is_agent_slug_conflict(IntegrityError("stmt", {}, unrelated)) is False


async def test_create_agent_retries_slug_collision_and_appends_next_suffix(session: AsyncSession) -> None:
    await _seed_existing(session, "race")
    with patch(
        "farna.db.crud.agent.generate_unique_agent_slug",
        AsyncMock(side_effect=["race", "race-2"]),
    ) as generate:
        agent = await create_agent(
            session,
            org_id=_ORG_ID,
            workspace_id=_WORKSPACE_ID,
            name="Race",
            account_id=_ACCOUNT_ID,
            prompt_template="prompt",
        )
    assert agent.slug == "race-2"
    assert generate.await_count == 2
    assert agent.current_version_id is not None
    version_count = (await session.execute(select(func.count()).select_from(AgentVersion).where(AgentVersion.agent_id == agent.id))).scalar_one()
    assert version_count == 1


async def test_create_agent_exhausts_slug_retries_and_reraises(session: AsyncSession) -> None:
    await _seed_existing(session, "dup")
    with (
        patch("farna.db.crud.agent.generate_unique_agent_slug", AsyncMock(return_value="dup")) as generate,
        pytest.raises(IntegrityError),
    ):
        await create_agent(
            session,
            org_id=_ORG_ID,
            workspace_id=_WORKSPACE_ID,
            name="Dup",
            account_id=_ACCOUNT_ID,
            prompt_template="prompt",
        )
    assert generate.await_count == 5
    agent_count = (await session.execute(select(func.count()).select_from(Agent).where(Agent.slug == "dup"))).scalar_one()
    assert agent_count == 1


async def test_create_agent_does_not_retry_non_slug_integrity_error(session: AsyncSession) -> None:
    await _seed_existing(session, "blocked")
    with (
        patch("farna.db.crud.agent.generate_unique_agent_slug", AsyncMock(return_value="blocked")) as generate,
        patch("farna.db.crud.agent._is_agent_slug_conflict", return_value=False),
        pytest.raises(IntegrityError),
    ):
        await create_agent(
            session,
            org_id=_ORG_ID,
            workspace_id=_WORKSPACE_ID,
            name="Blocked",
            account_id=_ACCOUNT_ID,
            prompt_template="prompt",
        )
    assert generate.await_count == 1
