"""FAR-3137 — SystemConfig-backed persistence of the update-check state.

Uses a real in-memory SQLite database (the same pattern as
``tests/unit/db/test_run_execution_origin.py``) with the REAL
``SessionUpdateCheckStore`` so the persistence path is exercised, not mocked.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.update_check.models import PersistedCheckResult, UpdateCheckConfig
from farna.core.update_check.store import SessionUpdateCheckStore
from farna.db.models.base import Base
from farna.db.models.system_config import SystemConfig

_TABLES: list[Table] = [SystemConfig.__table__]


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


def _maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def test_config_and_result_survive_a_fresh_session_and_store(engine: AsyncEngine) -> None:
    maker = _maker(engine)
    config = UpdateCheckConfig(auto_check_enabled=True, feed_url="https://mirror.internal.example/feed.json", interval_seconds=3600)
    result = PersistedCheckResult(
        fetched_at="2026-12-10T12:00:00+00:00",
        ok=True,
        source="feed",
        latest_version="0.4.7",
        channel="stable",
        minimum_upgrade_from="0.4.6",
        release_date="2026-12-10",
        notes_url="https://example.test/releases",
        advisories=[{"identifier": "CVE-2026-0001", "severity": "high", "fixed_in": "0.4.8", "summary": "Example.", "url": ""}],
    )

    # First "process": write through one session/store.
    async with maker() as first_session:
        store = SessionUpdateCheckStore(first_session)
        await store.set_config(config)
        await store.set_last_result(result)

    # Fresh "process": a new session over the same database reads it back.
    async with maker() as second_session:
        fresh_store = SessionUpdateCheckStore(second_session)
        stored_config = await fresh_store.get_config()
        stored_result = await fresh_store.get_last_result()

    assert stored_config == config
    assert stored_result is not None
    assert stored_result.latest_version == "0.4.7"
    assert stored_result.minimum_upgrade_from == "0.4.6"
    assert stored_result.advisories[0]["identifier"] == "CVE-2026-0001"


async def test_unset_config_reads_as_none(engine: AsyncEngine) -> None:
    maker = _maker(engine)
    async with maker() as session:
        store = SessionUpdateCheckStore(session)
        assert await store.get_config() is None
        assert await store.get_last_result() is None
