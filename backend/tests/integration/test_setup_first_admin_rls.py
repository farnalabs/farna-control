"""First-admin setup runs under the real non-BYPASSRLS app role (FAR-3038).

The unit suite uses SQLite, where RLS is a no-op. This test drives the public
``POST /api/v1/setup/admin`` endpoint against Postgres as a NOBYPASSRLS role, so
the ``org_memberships`` insert really executes the RLS policy from migration
0367 (the fail-open NULL context arm was removed). Without the handler's
``set_rls_org(session, org.id)`` before ``seed_modulo_user`` the membership
INSERT fails ``WITH CHECK`` and the endpoint returns 500 instead of 201, which
is exactly the production failure this test guards against.

The fixture builds an isolated, fully migrated database and SET ROLEs to the
same non-superuser role the other RLS integration tests use on every
connection checkout.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.integration

_VALID_PASSWORD = "C0rr3ct-Horse-Battery"


@pytest_asyncio.fixture
async def setup_admin_client(
    isolated_lifecycle_db_url: str,
    non_superuser_role: str,
) -> AsyncIterator[AsyncClient]:
    from farna.api.dependencies import _get_engine, get_db_session
    from farna.api.main import app
    from farna.core.audit_coverage import audit_session
    from farna.settings import Settings, get_settings

    engine = create_async_engine(isolated_lifecycle_db_url, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_role_on_checkout(
        dbapi_connection: Any,
        _connection_record: Any,
        _connection_proxy: Any,
    ) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f'SET ROLE "{non_superuser_role}"')
        finally:
            cursor.close()

    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        database_url=isolated_lifecycle_db_url,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
        # FAR-3080: the browser first-run setup route is opt-in. This fixture
        # presents a loopback ASGITransport client and exercises the successful
        # bootstrap, so it opts in exactly as an operator enabling the screen
        # would; the RLS guard under test is independent of this flag.
        first_run_setup=True,
    )

    async def _session() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    async def _audit_session() -> AsyncIterator[AsyncSession]:
        # The audited_system teardown uses its own session; keep it on the same
        # RLS-enforcing engine so the write is exercised as the app role too.
        async with maker() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: engine
    app.dependency_overrides[get_db_session] = _session
    app.dependency_overrides[audit_session] = _audit_session

    transport = ASGITransport(app=app, client=("127.0.0.1", 40000))
    try:
        async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def _superuser_engine(isolated_lifecycle_db_url: str) -> AsyncEngine:
    return create_async_engine(isolated_lifecycle_db_url, poolclass=NullPool)


async def test_first_admin_creation_commits_membership_under_rls(
    setup_admin_client: AsyncClient,
    isolated_lifecycle_db_url: str,
) -> None:
    status = await setup_admin_client.get("/api/v1/setup/status")
    assert status.status_code == 200
    assert status.json() == {"requires_setup": True, "setup_allowed": True}

    response = await setup_admin_client.post(
        "/api/v1/setup/admin",
        json={"email": "first-admin@example.com", "password": _VALID_PASSWORD, "display_name": "First Admin"},
    )
    assert response.status_code == 201, response.text
    body = response.json()

    engine = _superuser_engine(isolated_lifecycle_db_url)
    try:
        async with engine.connect() as connection:
            membership = (
                await connection.execute(
                    text("SELECT role FROM org_memberships WHERE account_id = :account_id AND organisation_id = :organisation_id"),
                    {"account_id": uuid.UUID(body["account_id"]), "organisation_id": uuid.UUID(body["organisation_id"])},
                )
            ).one_or_none()
            first_human = (
                await connection.execute(
                    text("SELECT is_system_admin FROM accounts WHERE id = :account_id"),
                    {"account_id": uuid.UUID(body["account_id"])},
                )
            ).one_or_none()
            human_accounts = (await connection.execute(text("SELECT count(*) FROM accounts WHERE kind = 'human'"))).scalar_one()
    finally:
        await engine.dispose()

    assert membership is not None, "the RLS-guarded membership INSERT did not commit a row"
    assert membership[0] == "admin"
    # FAR-348: the first human committed as the system admin.
    assert first_human is not None
    assert first_human[0] is True
    assert human_accounts == 1
