"""FAR-3643 — upgraded-database break-glass deactivation ownership regression.

Production reproduced ``permission denied for table accounts`` from
``SELECT public.deactivate_break_glass(...)``: the SECURITY DEFINER ran as its
owner, and on an upgraded database that owner was no longer a role with access
to ``public.accounts``. Migration ``0406_break_glass_function_ownership``
converges the tables and both SECURITY DEFINER functions on
``farna_control_migrate``.

This module reproduces the production ownership break on a REAL Postgres 16:
it migrates to the revision just before 0406, re-owns
``deactivate_break_glass`` to a legacy non-privileged role (the upgraded-DB
failure state), proves the caller paths fail with ``permission denied for
table accounts``, applies 0406, and proves both the operator/break-glass path
and the SCIM deprovisioning path succeed as the real ``farna_control_app`` /
``farna_control_breakglass`` login roles.

Without 0406 the post-upgrade assertions fail (the function stays owned by the
legacy role and the calls keep raising permission denied).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.community.postgres import PostgresContainer

from farna.db.crud.scim import scim_create_user, scim_deactivate_user
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration

BACKEND_ROOT = Path(__file__).parents[2]

_APP_ROLE = "farna_control_app"
_APP_PASSWORD = "apppass"
_BREAK_GLASS_ROLE = "farna_control_breakglass"
_BREAK_GLASS_PASSWORD = "bgpass"
_MIGRATE_ROLE = "farna_control_migrate"
_SYSTEM_ROLE = "farna_control_system"
_SYSTEM_PASSWORD = "syspass"
_LEGACY_OWNER = "modulo_migrate"

_PRE_FIX_REVISION = "0405_observability_alert_trigger"


def _async_url(raw_url: str) -> str:
    return raw_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace("psycopg2", "asyncpg")


def _with_credentials(database_url: str, user: str, password: str) -> str:
    prefix, _, rest = database_url.partition("://")
    host_part, _, db = rest.partition("/")
    host = host_part.split("@")[-1]
    return f"{prefix}://{quote(user)}:{quote(password)}@{host}/{db}"


def _with_database(database_url: str, database: str) -> str:
    prefix, _, rest = database_url.partition("://")
    host_part, _, _db = rest.partition("/")
    return f"{prefix}://{host_part}/{database}"


def _alembic_config() -> Config:
    config = Config(BACKEND_ROOT / "alembic.ini")
    config.set_main_option("script_location", str(BACKEND_ROOT / "src" / "farna" / "db" / "migrations"))
    # Skip fileConfig so env.py does not disable loggers for the pytest session.
    config.config_file_name = None
    return config


def _upgrade(database_url: str, target: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", database_url)
        patch.setenv("DATABASE_ADMIN_URL", database_url)
        command.upgrade(_alembic_config(), target)


async def _create_database(admin_url: str, database: str) -> None:
    engine = create_async_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        await engine.dispose()


def _provision_roles(admin_sync_url: str) -> None:
    engine = create_async_engine(admin_sync_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    statements = [
        f'DROP ROLE IF EXISTS "{_MIGRATE_ROLE}"',
        f'DROP ROLE IF EXISTS "{_BREAK_GLASS_ROLE}"',
        f'DROP ROLE IF EXISTS "{_APP_ROLE}"',
        f'DROP ROLE IF EXISTS "{_SYSTEM_ROLE}"',
        f'DROP ROLE IF EXISTS "{_LEGACY_OWNER}"',
        f'CREATE ROLE "{_MIGRATE_ROLE}" NOSUPERUSER NOLOGIN BYPASSRLS',
        f"CREATE ROLE \"{_BREAK_GLASS_ROLE}\" LOGIN BYPASSRLS PASSWORD '{_BREAK_GLASS_PASSWORD}'",
        f"CREATE ROLE \"{_APP_ROLE}\" NOSUPERUSER NOBYPASSRLS LOGIN PASSWORD '{_APP_PASSWORD}'",
        f"CREATE ROLE \"{_SYSTEM_ROLE}\" LOGIN BYPASSRLS PASSWORD '{_SYSTEM_PASSWORD}'",
        f'CREATE ROLE "{_LEGACY_OWNER}" NOSUPERUSER NOLOGIN BYPASSRLS',
    ]

    async def _run() -> None:
        try:
            async with engine.connect() as conn:
                for statement in statements:
                    await conn.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(_run())


@pytest.fixture(scope="module")
def pg_admin_url() -> Iterator[str]:
    with PostgresContainer(
        "postgres:16-alpine",
        username="farna_control_test",
        password="farna_control_test",
        dbname="farna_control_test",
    ) as pg:
        url = _async_url(pg.get_connection_url())
        _provision_roles(url)
        yield url


@pytest.fixture
def upgraded_db(pg_admin_url: str) -> str:
    """A fresh database migrated to the revision before 0406, in the broken owner state."""
    database = f"bg_owner_{uuid.uuid4().hex[:12]}"
    asyncio.run(_create_database(pg_admin_url, database))
    db_url = _with_database(pg_admin_url, database)
    _upgrade(db_url, _PRE_FIX_REVISION)

    async def _break_function_owner() -> None:
        engine = create_async_engine(db_url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f'ALTER FUNCTION public.deactivate_break_glass(uuid, uuid, boolean) OWNER TO "{_LEGACY_OWNER}"'))
        finally:
            await engine.dispose()

    asyncio.run(_break_function_owner())
    return db_url


async def _create_org(engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"BGO {org_id.hex[:8]}", "slug": f"bgo-{org_id.hex[:8]}"},
        )
    return org_id


async def _create_account(engine: AsyncEngine, *, email: str | None = None, is_break_glass: bool = False) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active, is_break_glass, break_glass_expires_at) VALUES (:id, :email, :name, 'hash', 'local', true, :bg, CASE WHEN :bg THEN now() + interval '1 hour' ELSE NULL END)"),
            {
                "id": str(account_id),
                "email": email or f"bgo-{account_id.hex[:12]}@example.com",
                "name": f"BGO User {account_id.hex[:8]}",
                "bg": is_break_glass,
            },
        )
    return account_id


async def _create_membership(engine: AsyncEngine, *, org_id: uuid.UUID, account_id: uuid.UUID, role: str = "admin") -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:id, :aid, :oid, :role)"),
            {"id": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id), "role": role},
        )


async def _call_deactivate(engine: AsyncEngine, caller: uuid.UUID, target: uuid.UUID, *, force: bool) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT public.deactivate_break_glass(:caller, :target, :force)"),
            {"caller": str(caller), "target": str(target), "force": force},
        )


async def _function_owners(engine: AsyncEngine) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner) FROM pg_proc p WHERE p.oid IN ('public.lookup_api_key_org(text)'::regprocedure, 'public.deactivate_break_glass(uuid, uuid, boolean)'::regprocedure)"))).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _assert_permission_denied(exc_info: pytest.ExceptionInfo[DBAPIError]) -> None:
    message = str(exc_info.value).lower()
    assert "permission denied" in message
    assert "accounts" in message


async def test_operator_deactivate_works_after_0406_upgrade(upgraded_db: str) -> None:
    """FAR-3643: the break-glass CLI's SECURITY DEFINER path works after 0406."""
    admin_engine = create_async_engine(upgraded_db, poolclass=NullPool)
    breakglass_url = _with_credentials(upgraded_db, _BREAK_GLASS_ROLE, _BREAK_GLASS_PASSWORD)

    org_id = await _create_org(admin_engine)
    target = await _create_account(admin_engine, is_break_glass=True)
    await _create_membership(admin_engine, org_id=org_id, account_id=target, role="admin")
    caller = uuid.UUID(int=0)

    breakglass_engine = create_async_engine(breakglass_url, poolclass=NullPool)
    try:
        with pytest.raises(DBAPIError) as exc_info:
            await _call_deactivate(breakglass_engine, caller, target, force=True)
        _assert_permission_denied(exc_info)

        _upgrade(upgraded_db, "heads")
        assert set((await _function_owners(admin_engine)).values()) == {_MIGRATE_ROLE}

        await _call_deactivate(breakglass_engine, caller, target, force=True)

        async with admin_engine.connect() as conn:
            active = (await conn.execute(text("SELECT active FROM accounts WHERE id = :id"), {"id": str(target)})).scalar_one()
            membership_deactivated = (
                await conn.execute(
                    text("SELECT deactivated_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid"),
                    {"aid": str(target), "oid": str(org_id)},
                )
            ).scalar_one()
        assert active is False
        assert membership_deactivated is True
    finally:
        await breakglass_engine.dispose()
        await admin_engine.dispose()


async def test_scim_deactivate_works_after_0406_upgrade(upgraded_db: str) -> None:
    """FAR-3643: SCIM deprovisioning calls the same definer and heals on 0406."""
    admin_engine = create_async_engine(upgraded_db, poolclass=NullPool)
    app_url = _with_credentials(upgraded_db, _APP_ROLE, _APP_PASSWORD)
    app_engine = create_async_engine(app_url, poolclass=NullPool)
    app_factory = async_sessionmaker(app_engine, expire_on_commit=False)

    org_id = await _create_org(admin_engine)
    caller = await _create_account(admin_engine)
    await _create_membership(admin_engine, org_id=org_id, account_id=caller, role="admin")
    admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)
    async with admin_factory() as session, session.begin():
        scim_user = await scim_create_user(
            session,
            org_id=org_id,
            email=f"scim-{uuid.uuid4().hex[:8]}@example.com",
            display_name="SCIM Target",
            active=True,
        )
        scim_id = scim_user.id

    async def _attempt_scim_deactivate() -> None:
        async with app_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await scim_deactivate_user(session, org_id, scim_id, caller_account_id=caller)

    try:
        with pytest.raises(DBAPIError) as exc_info:
            await _attempt_scim_deactivate()
        _assert_permission_denied(exc_info)

        _upgrade(upgraded_db, "heads")

        async with app_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            deactivated = await scim_deactivate_user(session, org_id, scim_id, caller_account_id=caller)
            assert deactivated is not None
            await session.commit()

        async with admin_engine.connect() as conn:
            membership_deactivated = (
                await conn.execute(
                    text("SELECT deactivated_at IS NOT NULL FROM org_memberships WHERE account_id = :aid AND organisation_id = :oid"),
                    {"aid": str(scim_id), "oid": str(org_id)},
                )
            ).scalar_one()
        assert membership_deactivated is True
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()
