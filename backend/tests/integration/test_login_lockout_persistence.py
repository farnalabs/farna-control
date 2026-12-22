"""Integration test for durable per-account lockout persistence (FAR-3496).

Runs against real PostgreSQL (testcontainers): the lockout written through the
app-role engine survives an engine restart, proving the state is in the
database rather than process memory or Redis. PostgreSQL only; SQLite is
test-only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.auth.login_lockout import LockoutPolicy, check_account_lockout, record_account_failure
from farna.db.models.login_lockout import LoginLockout

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_POLICY = LockoutPolicy(max_attempts=3, window_seconds=60, lockout_seconds=60, max_lockout_seconds=180)


def _app_role_engine(migrated_db_url: str) -> AsyncEngine:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_role_on_checkout(
        dbapi_connection: object,
        _connection_record: object,
        _connection_proxy: object,
    ) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute('SET ROLE "farna_control_app"')
        finally:
            cursor.close()

    return engine


@pytest.mark.asyncio
async def test_per_account_lockout_persists_across_engine_restart(migrated_db_url: str) -> None:
    email = f"lockout-restart-{uuid.uuid4().hex}@example.com"

    engine_one = _app_role_engine(migrated_db_url)
    maker_one = async_sessionmaker(engine_one, expire_on_commit=False)
    try:
        async with maker_one() as session, session.begin():
            for _ in range(3):
                await record_account_failure(session, email, now=_NOW, policy=_POLICY)
    finally:
        await engine_one.dispose()

    engine_two = _app_role_engine(migrated_db_url)
    maker_two = async_sessionmaker(engine_two, expire_on_commit=False)
    try:
        async with maker_two() as session, session.begin():
            verdict = await check_account_lockout(session, email, now=_NOW, policy=_POLICY)
        assert verdict.locked is True
        assert verdict.retry_after_seconds == 60

        async with maker_two() as session, session.begin():
            row = await session.get(LoginLockout, verdict.email_hash)
            assert row is not None
            await session.delete(row)
    finally:
        await engine_two.dispose()
