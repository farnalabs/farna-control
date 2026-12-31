"""FAR-1175 (ADR 043 S1): unit tests for the autonomy CRUD seams (no DB).

The manual promote/demote surfaces (REST + MCP) mock these seams, so without
these tests the write path that actually persists ``earned_autonomy_level`` and
the owner-team lookup that arms the RBAC gate would never be exercised.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.pipeline import get_pipeline_for_update, set_earned_autonomy_level
from farna.db.crud.pipeline_owner import is_account_in_team
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Organisation.__table__, Pipeline.__table__],
            )
        )
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


class TestGetPipelineForUpdate:
    async def test_without_organisation_id_returns_pipeline(self, session: AsyncSession) -> None:
        session.add(Organisation(id=_ORG_ID, name="org", slug="org"))
        await session.flush()
        session.add(
            Pipeline(
                id=_PIPELINE_ID,
                organisation_id=_ORG_ID,
                account_id=_ORG_ID,
                name="pipeline",
                visibility="org",
            )
        )
        await session.flush()

        found = await get_pipeline_for_update(session, _PIPELINE_ID)

        assert found is not None
        assert found.id == _PIPELINE_ID


class TestSetEarnedAutonomyLevel:
    async def test_writes_level_and_stamps_timestamp(self) -> None:
        pipeline = MagicMock()
        pipeline.earned_autonomy_level = None
        pipeline.earned_autonomy_updated_at = None
        session = AsyncMock()

        with patch("farna.db.crud.pipeline.get_pipeline", new=AsyncMock(return_value=pipeline)):
            result = await set_earned_autonomy_level(
                session,
                org_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                level="notify_on_complete",
            )

        assert result is pipeline
        assert pipeline.earned_autonomy_level == "notify_on_complete"
        assert isinstance(pipeline.earned_autonomy_updated_at, datetime)
        session.flush.assert_awaited_once()

    async def test_missing_pipeline_returns_none(self) -> None:
        session = AsyncMock()

        with patch("farna.db.crud.pipeline.get_pipeline", new=AsyncMock(return_value=None)):
            result = await set_earned_autonomy_level(
                session,
                org_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                level=None,
            )

        assert result is None
        session.flush.assert_not_awaited()


class TestIsAccountInTeam:
    async def test_true_when_membership_row_present(self) -> None:
        result_obj = MagicMock()
        result_obj.first.return_value = (uuid.uuid4(),)
        session = MagicMock()
        session.execute = AsyncMock(return_value=result_obj)

        assert await is_account_in_team(session, account_id=uuid.uuid4(), team_id=uuid.uuid4()) is True

    async def test_false_when_no_membership_row(self) -> None:
        result_obj = MagicMock()
        result_obj.first.return_value = None
        session = MagicMock()
        session.execute = AsyncMock(return_value=result_obj)

        assert await is_account_in_team(session, account_id=uuid.uuid4(), team_id=uuid.uuid4()) is False
