"""Integration tests for error tracking CRUD against real Postgres.

Regression coverage for the FOR UPDATE / lazy="joined" outer-join bug:
upsert_error_group issues SELECT ... FOR UPDATE on ErrorGroup, whose
``sample_event`` relationship is lazy="joined", so the emitted SQL is a
LEFT OUTER JOIN to error_events. An unqualified FOR UPDATE then tries to lock
the nullable (right) side of the outer join, which Postgres rejects with
asyncpg.exceptions.FeatureNotSupportedError — silently breaking error ingestion
in production.
"""

import os
import uuid

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.db.crud.error_tracking import get_unattributed_error, record_unattributed_error, upsert_error_group
from farna.db.models.error_event import ErrorEvent, UnattributedErrorAggregate

pytestmark = pytest.mark.integration


async def test_upsert_error_group_creates_group(rls_session: AsyncSession, test_org: uuid.UUID) -> None:
    group = await upsert_error_group(
        rls_session,
        org_id=test_org,
        fingerprint="deadbeef" * 8,
        level="error",
    )
    assert group.id is not None
    assert group.count == 1
    assert group.level_peak == "error"


async def test_upsert_error_group_increments_existing_group(rls_session: AsyncSession, test_org: uuid.UUID) -> None:
    fingerprint = "deadbeef" * 8
    first = await upsert_error_group(
        rls_session,
        org_id=test_org,
        fingerprint=fingerprint,
        level="error",
    )
    second = await upsert_error_group(
        rls_session,
        org_id=test_org,
        fingerprint=fingerprint,
        level="critical",
    )
    assert second.id == first.id
    assert second.count == 2
    assert second.level_peak == "critical"


async def test_unattributed_record_is_hidden_from_tenant_rls_and_readable_by_system(
    db_session: AsyncSession,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
) -> None:
    route = f"/api/v1/auth/login/{uuid.uuid4().hex}"
    async with db_session.begin():
        aggregate = await record_unattributed_error(
            db_session,
            route=route,
            status_code=500,
            error_class="RuntimeError",
            message="pre-auth integration failure",
        )
    assert aggregate is not None

    async with db_session.begin():
        found = await get_unattributed_error(db_session, aggregate_id=aggregate.id)
    assert found is not None
    assert found[0].id == aggregate.id
    assert found[1].organisation_id is None

    from farna.db.rls import set_rls_org

    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
    async with app_factory() as app_session, app_session.begin():
        await set_rls_org(app_session, test_org)
        tenant_visible = await app_session.scalar(select(func.count(ErrorEvent.id)).where(ErrorEvent.id == aggregate.event_id))
        tenant_aggregates = await app_session.scalar(select(func.count(UnattributedErrorAggregate.id)).where(UnattributedErrorAggregate.id == aggregate.id))
    assert tenant_visible == 0
    assert tenant_aggregates == 0

    system_engine = create_async_engine(os.environ["FARNA_CONTROL_SYSTEM_DATABASE_URL"], poolclass=NullPool)
    try:
        system_factory = async_sessionmaker(system_engine, expire_on_commit=False)
        async with system_factory() as system_session, system_session.begin():
            system_found = await get_unattributed_error(system_session, aggregate_id=aggregate.id)
        assert system_found is not None
        assert system_found[0].id == aggregate.id
    finally:
        await system_engine.dispose()
        async with db_session.begin():
            await db_session.execute(text("ALTER TABLE error_events DISABLE TRIGGER error_events_no_delete"))
            await db_session.execute(delete(UnattributedErrorAggregate).where(UnattributedErrorAggregate.id == aggregate.id))
            await db_session.execute(delete(ErrorEvent).where(ErrorEvent.id == aggregate.event_id))
            await db_session.execute(text("ALTER TABLE error_events ENABLE TRIGGER error_events_no_delete"))
