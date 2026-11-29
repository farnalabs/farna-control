"""FAR-2872: ``list_agents_by_name`` must clamp to the caller's organisation.

The library install path resolves a workflow's sibling-agent slug to a real
agent by primitive-name -> agent-name. A name is not unique per organisation,
so the helper returns EVERY same-name match and the caller binds only when the
match is unambiguous.

Each case below runs against a plain SQLite engine that has neither Postgres
row-level security nor an active tenant-filter listener (no ``set_rls_org``
call), so it is an explicit RLS-bypass path: the ONLY thing that can narrow the
result is the ``organisation_id`` predicate the helper itself builds. The
two-org fixture seeds one same-name row per org; without the predicate both
would be returned.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.agent import list_agents_by_name
from farna.db.models.agent import Agent
from farna.db.models.base import Base

_ORG_A = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-0000000000f2")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000f9")

_CLAMPED_TABLES = [Agent.__table__]


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_CLAMPED_TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as value:
        yield value
    await engine.dispose()


@asynccontextmanager
async def _recording(session: AsyncSession) -> AsyncIterator[list[str]]:
    """Record every SELECT statement text the helper issues."""
    captured: list[str] = []
    real_execute = session.execute

    async def recording_execute(statement: object, *args: object, **kwargs: object) -> Any:
        if isinstance(statement, Select):
            captured.append(str(statement))
        return await real_execute(statement, *args, **kwargs)  # type: ignore[arg-type]

    session.execute = recording_execute  # type: ignore[method-assign]
    try:
        yield captured
    finally:
        session.execute = real_execute  # type: ignore[method-assign]


def _agent(org_id: uuid.UUID, name: str) -> Agent:
    return Agent(
        id=uuid.uuid4(),
        organisation_id=org_id,
        name=name,
        prompt_template="Do the thing.",
        account_id=_ACCOUNT,
    )


async def test_returns_only_the_callers_org(session: AsyncSession) -> None:
    own = _agent(_ORG_A, "Spec Implementer")
    session.add_all([own, _agent(_ORG_B, "Spec Implementer")])
    await session.flush()

    matches = await list_agents_by_name(session, org_id=_ORG_A, name="Spec Implementer")

    assert [item.id for item in matches] == [own.id]


async def test_binds_the_org_into_the_statement(session: AsyncSession) -> None:
    session.add_all([_agent(_ORG_A, "Spec Implementer"), _agent(_ORG_B, "Spec Implementer")])
    await session.flush()

    async with _recording(session) as captured:
        await list_agents_by_name(session, org_id=_ORG_A, name="Spec Implementer")

    assert len(captured) == 1
    # ``organisation_id`` alone is NOT a discriminator: the entity SELECT
    # projects the column, so require the WHERE-clause comparison itself.
    assert "organisation_id = :" in captured[0]


async def test_matches_case_insensitively(session: AsyncSession) -> None:
    own = _agent(_ORG_A, "Spec Implementer")
    session.add(own)
    await session.flush()

    matches = await list_agents_by_name(session, org_id=_ORG_A, name="spec implementer")

    assert [item.id for item in matches] == [own.id]


async def test_returns_every_same_name_match_so_the_caller_sees_ambiguity(session: AsyncSession) -> None:
    first = _agent(_ORG_A, "Spec Implementer")
    second = _agent(_ORG_A, "spec implementer")
    session.add_all([first, second])
    await session.flush()

    matches = await list_agents_by_name(session, org_id=_ORG_A, name="Spec Implementer")

    # The helper must not silently pick one: the caller binds only on a single
    # unambiguous match, so both rows have to come back.
    assert {item.id for item in matches} == {first.id, second.id}


async def test_returns_nothing_when_no_name_matches(session: AsyncSession) -> None:
    session.add(_agent(_ORG_A, "Spec Implementer"))
    await session.flush()

    matches = await list_agents_by_name(session, org_id=_ORG_A, name="Nonexistent Agent")

    assert not matches
