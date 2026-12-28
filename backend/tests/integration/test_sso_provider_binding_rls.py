"""The legacy-link ambiguity check holds under real RLS (FAR-3693).

A pre-0409 link is adopted only with one tenant organisation. Runs on a freshly
migrated database, which also holds the two reserved organisations, as the
RLS-bound role: the organisation count must include every organisation, and the
provider listing must reach rows in a reserved one.

Requires a real Postgres (Testcontainers) — see conftest.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.auth import sso
from farna.db.models.organisation import SYSTEM_ORG_ID
from farna.db.models.sso_provider import db_provider_key
from farna.db.rls import set_rls_org
from farna.settings import Settings
from tests.integration.conftest import _create_database, _drop_database, _grant_role_on_database, _with_database

pytestmark = pytest.mark.integration

_BACKEND_ROOT = Path(__file__).parents[2]


@pytest_asyncio.fixture
async def fresh_db_url(migrated_db_url: str, non_superuser_role: str) -> AsyncGenerator[str, None]:
    database = f"far3693_{uuid.uuid4().hex[:12]}"
    await _create_database(migrated_db_url, database)
    url = _with_database(migrated_db_url, database)
    config = Config(_BACKEND_ROOT / "alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    config.set_main_option("script_location", str(_BACKEND_ROOT / "src" / "farna" / "db" / "migrations"))
    config.config_file_name = None

    def _upgrade() -> None:
        with patch.dict(os.environ, {"DATABASE_URL": url, "DATABASE_ADMIN_URL": url}):
            command.upgrade(config, "heads")

    try:
        await asyncio.to_thread(_upgrade)
        await _grant_role_on_database(url, non_superuser_role)
        yield url
    finally:
        await _drop_database(migrated_db_url, database)


def _rls_engine(url: str, role: str) -> AsyncEngine:
    engine = create_async_engine(url, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "checkout")
    def _set_role(dbapi_connection: object, _record: object, _proxy: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute(f'SET ROLE "{role}"')
        finally:
            cursor.close()

    return engine


@pytest.mark.parametrize("provider_in_reserved_org", [False, True], ids=["tenant-row", "system-org-row"])
async def test_one_tenant_organisation_adopts_and_a_second_refuses(
    fresh_db_url: str,
    non_superuser_role: str,
    provider_in_reserved_org: bool,
) -> None:
    tenant, provider_row = uuid.uuid4(), uuid.uuid4()
    provider_org = SYSTEM_ORG_ID if provider_in_reserved_org else tenant
    admin_engine = create_async_engine(fresh_db_url, poolclass=NullPool)
    insert_org = text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :name, '{}'::json)")
    async with admin_engine.begin() as conn:
        await conn.execute(insert_org, {"id": str(tenant), "name": "tenant"})
        await conn.execute(
            text("INSERT INTO sso_providers (id, organisation_id, provider_type, name, provider_id, enabled, auto_provision, allowed_domains, default_role, group_mappings, preset) VALUES (:id, :oid, 'saml', 'Binding', 'binding', false, false, '[]'::json, 'runner', '[]'::json, 'custom')"),
            {"id": str(provider_row), "oid": str(provider_org)},
        )
    settings = Settings(database_url="postgresql+asyncpg://localhost/test", secret_key="a" * 32, fernet_key="a" * 32)
    identity = sso.SsoIdentity("saml", "saml:https://idp.example.com:linked", db_provider_key(provider_row))
    account = SimpleNamespace(last_login=datetime.now(UTC) + timedelta(minutes=5))
    app_engine = _rls_engine(fresh_db_url, non_superuser_role)
    factory = async_sessionmaker(app_engine, expire_on_commit=False, class_=AsyncSession)

    async def _adoptable() -> bool:
        async with factory() as session, session.begin():
            await set_rls_org(session, tenant)
            return await sso._is_only_possible_issuer(session, settings, account, identity, tenant)  # type: ignore[arg-type]

    try:
        assert await _adoptable() is True
        async with admin_engine.begin() as conn:
            await conn.execute(insert_org, {"id": str(uuid.uuid4()), "name": "second"})
        assert await _adoptable() is False
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()
