"""``scim_oauth_clients`` row level security on real Postgres.

The policy is the one migration 0412 creates. Enforcement runs through
``app_engine`` (a non-superuser role); the container's superuser bypasses RLS.
"""

import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration


async def _seed(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    """Commit two organisations and one client in the first, as superuser."""
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        for org_id in (org_a, org_b):
            await conn.execute(
                text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, 'ScimRls', :slug, '{}'::json)"),
                {"id": str(org_id), "slug": f"scim-rls-{org_id.hex[:12]}"},
            )
        await conn.execute(
            text("INSERT INTO scim_oauth_clients (organisation_id, client_id, client_secret_hash, name) VALUES (:org, :client_id, :hash, 'Entra')"),
            {"org": str(org_a), "client_id": f"scim_{org_a.hex[:24]}", "hash": "0" * 64},
        )
    return org_a, org_b


async def _cleanup(db_engine: AsyncEngine, *org_ids: uuid.UUID) -> None:
    async with db_engine.connect() as conn, conn.begin():
        for org_id in org_ids:
            await conn.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": str(org_id)})


async def _visible(session: AsyncSession) -> list[uuid.UUID]:
    return [row.organisation_id for row in (await session.execute(select(ScimOAuthClient))).scalars()]


async def _insert_client(factory: async_sessionmaker[AsyncSession], *, context: uuid.UUID, owner: uuid.UUID) -> None:
    async with factory() as session, session.begin():
        await set_rls_org(session, context)
        session.add(ScimOAuthClient(organisation_id=owner, client_id=f"scim_{uuid.uuid4().hex[:24]}", client_secret_hash="0" * 64, name="x"))


async def test_table_forces_row_level_security(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'scim_oauth_clients'"))).one()
    assert row.relrowsecurity
    assert row.relforcerowsecurity


async def test_clients_are_isolated_by_organisation_and_hidden_without_context(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_a, org_b = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            assert not await _visible(session)
        async with factory() as session, session.begin():
            await set_rls_org(session, org_b)
            assert not await _visible(session)
            result = await session.execute(update(ScimOAuthClient).where(ScimOAuthClient.organisation_id == org_a).values(generation=9))
            assert result.rowcount == 0
        async with factory() as session, session.begin():
            await set_rls_org(session, org_a)
            assert await _visible(session) == [org_a]
    finally:
        await _cleanup(db_engine, org_a, org_b)


async def test_another_organisation_cannot_insert_a_client(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    org_a, org_b = await _seed(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        with pytest.raises(ProgrammingError, match="row-level security"):
            await _insert_client(factory, context=org_b, owner=org_a)
    finally:
        await _cleanup(db_engine, org_a, org_b)
