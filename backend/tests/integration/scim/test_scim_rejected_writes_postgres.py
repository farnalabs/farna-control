"""Rejected SCIM writes on real Postgres: durability and tenant isolation (FAR-3656).

The request transaction rolls back, the record must survive it, and row-level
security must keep it inside the organisation that SCIM provisions into.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.scim.conftest import ScimSeed

from farna.db.crud.scim_rejected_write import (
    RejectedWrite,
    acknowledge_rejected_write,
    list_rejected_writes,
    record_rejected_write,
)
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration

_TOKEN = "t" * 40
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


@pytest_asyncio.fixture
async def recording_client(
    scim_client: AsyncClient,
    scim_seed: ScimSeed,
    app_engine: AsyncEngine,
    migrated_db_url: str,
) -> AsyncGenerator[AsyncClient, None]:
    """The SCIM client with the settings and session the recorder authenticates and writes with."""
    from farna.api.main import app
    from farna.core.audit_coverage import audit_session
    from farna.settings import Settings, get_settings

    settings = Settings(
        database_url=migrated_db_url,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
        public_url="http://test",
        scim_enabled=True,
        scim_token=_TOKEN,
        scim_default_org_id=str(scim_seed.org_id),
    )

    async def override_audit_session() -> AsyncGenerator[AsyncSession, None]:
        async with async_sessionmaker(app_engine, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[audit_session] = override_audit_session
    try:
        yield scim_client
    finally:
        app.dependency_overrides.pop(audit_session, None)


async def _list(engine: AsyncEngine, org_id: uuid.UUID) -> tuple[list[uuid.UUID | None], int]:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
        await set_rls_org(session, org_id)
        rows, total, _ = await list_rejected_writes(session, org_id, include_acknowledged=True, limit=50, offset=0)
        return [row.resource_id for row in rows], total


async def test_a_rejected_write_survives_rollback_and_stays_inside_its_org(
    recording_client: AsyncClient,
    scim_seed: ScimSeed,
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
) -> None:
    group_id = uuid.uuid4()

    first = await recording_client.delete(f"/scim/v2/Groups/{group_id}", headers=_HEADERS)
    second = await recording_client.delete(f"/scim/v2/Groups/{group_id}", headers=_HEADERS)

    assert [first.status_code, second.status_code] == [404, 404], first.text
    assert await _list(app_engine, scim_seed.org_id) == ([group_id], 1)
    assert await _list(app_engine, scim_seed.foreign_org_id) == ([], 0)
    async with db_engine.connect() as conn:
        stored = await conn.execute(
            text("SELECT id, failure_count, revision FROM scim_rejected_writes WHERE organisation_id = :org"),
            {"org": str(scim_seed.org_id)},
        )
        write_id, failure_count, revision = stored.one()
    assert (failure_count, revision) == (2, 2)
    async with db_engine.connect() as conn:
        notified = await conn.execute(
            text("SELECT scope, level FROM notifications WHERE organisation_id = :org AND category = 'scim.write_rejected'"),
            {"org": str(scim_seed.org_id)},
        )
        assert [tuple(row) for row in notified] == [("admin", "warning")]

    async with async_sessionmaker(app_engine, expire_on_commit=False)() as session, session.begin():
        await set_rls_org(session, scim_seed.foreign_org_id)
        foreign = await acknowledge_rejected_write(session, scim_seed.org_id, write_id, revision=2, account_id=scim_seed.foreign_account_id)
    assert foreign is None

    async with async_sessionmaker(app_engine, expire_on_commit=False)() as session, session.begin():
        await set_rls_org(session, scim_seed.org_id)
        acknowledged = await acknowledge_rejected_write(session, scim_seed.org_id, write_id, revision=2, account_id=scim_seed.admin_id)
    assert acknowledged is not None
    assert acknowledged.acknowledged_by == scim_seed.admin_id


async def test_concurrent_first_failures_open_one_warning_and_lose_no_count(
    scim_seed: ScimSeed,
    app_engine: AsyncEngine,
) -> None:
    async def record(key: str) -> bool:
        write = RejectedWrite("User", key, None, key, None, None, "POST", 409, "uniqueness", "exists")
        async with async_sessionmaker(app_engine, expire_on_commit=False)() as session, session.begin():
            await set_rls_org(session, scim_seed.org_id)
            return await record_rejected_write(session, scim_seed.org_id, write)

    opened = await asyncio.gather(*(record(key) for key in ["a", "b", "c", "a", "a"]))

    assert sum(opened) == 1
    async with async_sessionmaker(app_engine, expire_on_commit=False)() as session, session.begin():
        await set_rls_org(session, scim_seed.org_id)
        rows, total, _ = await list_rejected_writes(session, scim_seed.org_id, include_acknowledged=False, limit=50, offset=0)
    assert total == 3
    assert {row.resource_key: row.failure_count for row in rows} == {"a": 3, "b": 1, "c": 1}
