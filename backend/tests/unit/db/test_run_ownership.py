"""Tests for the shared parent-run ownership resolution helpers (ADR 070 Phase 1B)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.models.base import Base
from farna.db.models.run import Run
from farna.db.run_ownership import resolve_run_ownership


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'run_ownership.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Run.__table__]))
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_maker
    finally:
        await engine.dispose()


def _run(run_id: uuid.UUID, *, owner_team_id: uuid.UUID | None, owner_unresolved: bool | None) -> Run:
    return Run(
        id=run_id,
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        run_number=1,
        input_hash="a" * 64,
        langgraph_thread_id=f"thread-{run_id}",
        status="running",
        owner_team_id=owner_team_id,
        owner_unresolved=owner_unresolved,
    )


async def test_resolve_run_ownership_returns_both_parent_facts(maker: async_sessionmaker[AsyncSession]) -> None:
    run_id = uuid.uuid4()
    team_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(_run(run_id, owner_team_id=team_id, owner_unresolved=None))
    async with maker() as session:
        owner_team_id, owner_unresolved = await resolve_run_ownership(session, run_id)
    assert owner_team_id == team_id
    assert owner_unresolved is None


async def test_resolve_run_ownership_returns_legacy_marker(maker: async_sessionmaker[AsyncSession]) -> None:
    run_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(_run(run_id, owner_team_id=None, owner_unresolved=True))
    async with maker() as session:
        owner_team_id, owner_unresolved = await resolve_run_ownership(session, run_id)
    assert owner_team_id is None
    assert owner_unresolved is True


async def test_resolve_run_ownership_missing_run_returns_none_pair(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session:
        assert await resolve_run_ownership(session, uuid.uuid4()) == (None, None)
