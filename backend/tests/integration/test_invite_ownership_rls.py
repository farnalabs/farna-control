"""Ownership lookups see across organisations under real RLS (FAR-3688).

The unit tests mock these reads, or run on the test-only generic backend. Only a
NOBYPASSRLS role on real Postgres can show that the scoped bootstrap grant
really does expose the other organisation's membership.

Requires a real Postgres (Testcontainers) — see conftest.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.db.crud.org_membership import has_membership_outside_org, list_account_org_ids
from farna.db.crud.token_family import is_family_live
from farna.db.rls import bootstrap_read, set_rls_org

pytestmark = pytest.mark.integration


async def _create_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, 'Other org', :slug, '{}'::json)"),
            {"id": str(org_id), "slug": f"other-{org_id.hex[:8]}"},
        )
    return org_id


async def _create_account(db_engine: AsyncEngine, org_ids: list[uuid.UUID]) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active) VALUES (:id, :email, 'Shared user', 'local', true)"),
            {"id": str(account_id), "email": f"own-{account_id.hex[:8]}@example.com"},
        )
        for org_id in org_ids:
            await conn.execute(
                text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'runner')"),
                {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
            )
    return account_id


@pytest.mark.parametrize("scoped_first", [False, True], ids=["before-org-scope", "inside-org-scope"])
async def test_membership_lookup_sees_other_organisations(
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    scoped_first: bool,
) -> None:
    other_org = await _create_org(db_engine)
    account_id = await _create_account(db_engine, [test_org, other_org])
    factory = async_sessionmaker(app_engine, expire_on_commit=False, class_=AsyncSession)

    async with factory() as session, session.begin():
        if scoped_first:
            await set_rls_org(session, test_org)
        assert await list_account_org_ids(session, account_id) == {test_org, other_org}
        assert await has_membership_outside_org(session, account_id, test_org) is True


@pytest.mark.parametrize("revoked", [False, True], ids=["live", "revoked"])
async def test_refresh_family_liveness_is_readable_before_org_scope(
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
    revoked: bool,
) -> None:
    account_id = await _create_account(db_engine, [test_org])
    family_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO token_families (family_id, account_id, organisation_id, max_sequence, is_blacklisted) VALUES (:fid, :aid, :oid, 0, :revoked)"),
            {"fid": str(family_id), "aid": str(account_id), "oid": str(test_org), "revoked": revoked},
        )
    factory = async_sessionmaker(app_engine, expire_on_commit=False, class_=AsyncSession)

    async with factory() as session, session.begin(), bootstrap_read(session):
        assert await is_family_live(session, family_id, account_id) is (not revoked)
