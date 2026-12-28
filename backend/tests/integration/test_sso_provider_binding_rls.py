"""The legacy-link ambiguity check holds under real RLS (FAR-3693).

A pre-0409 link is adopted only on a single-organisation install. The app role is
scoped to one organisation there, so this proves it still counts every
organisation (and therefore refuses) rather than only the one it is bound to,
and that it may write the new column.

Requires a real Postgres (Testcontainers) — see conftest.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.auth import sso
from farna.db.rls import set_rls_org
from farna.settings import Settings

pytestmark = pytest.mark.integration


async def test_app_role_counts_every_organisation_and_binds_the_provider(
    app_engine: AsyncEngine,
    db_engine: AsyncEngine,
    test_org: uuid.UUID,
) -> None:
    other_org = uuid.uuid4()
    provider_row = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, 'Other org', :slug, '{}'::json)"),
            {"id": str(other_org), "slug": f"other-{other_org.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO sso_providers (id, organisation_id, provider_type, name, provider_id, enabled, auto_provision, allowed_domains, default_role, group_mappings, preset) VALUES (:id, :oid, 'saml', 'Binding', :pid, false, false, '[]'::json, 'runner', '[]'::json, 'custom')"),
            {"id": str(provider_row), "oid": str(test_org), "pid": f"bind-{provider_row.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active) VALUES (:id, :email, 'Linked', 'saml', true)"),
            {"id": str(account_id), "email": f"bind-{account_id.hex[:8]}@example.com"},
        )
    settings = Settings(database_url="postgresql+asyncpg://localhost/test", secret_key="a" * 32, fernet_key="a" * 32)
    identity = sso.SsoIdentity("saml", "saml:https://idp.example.com:linked", f"db:{provider_row}")
    factory = async_sessionmaker(app_engine, expire_on_commit=False, class_=AsyncSession)

    async with factory() as session, session.begin():
        await set_rls_org(session, test_org)
        assert identity.provider_key in await sso._configured_provider_keys(session, settings, "saml")
        assert await sso._is_only_possible_issuer(session, settings, identity) is False
        await session.execute(
            text("UPDATE accounts SET sso_provider_key = :key WHERE id = :id"),
            {"key": identity.provider_key, "id": str(account_id)},
        )

    async with db_engine.connect() as conn:
        stored = (await conn.execute(text("SELECT sso_provider_key FROM accounts WHERE id = :id"), {"id": str(account_id)})).scalar_one()
    assert stored == identity.provider_key
