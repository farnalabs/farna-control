"""Unit test: the FARNA_CONTROL_USERS boot wrapper makes the first human admin.

FAR-348. A self-contained, real-database (in-memory SQLite) test that drives the
boot seeding wrapper end to end, proving the first human gets BOTH the
system-admin flag and the org ``admin`` role from "first human", not from a
literal admin email.
"""

import pytest

from farna.db.models.base import Base

#: Tables the promoted user seeder writes (account, membership, the default org,
#: the audit chain its grant is recorded on, and the bundled runner profile).
_BOOT_SEED_TABLES = {
    "accounts",
    "audit_chain_heads",
    "audit_events",
    "environment_profiles",
    "org_memberships",
    "organisations",
    "workspaces",
}


def _boot_seed_tables() -> list:
    return [t for t in Base.metadata.sorted_tables if t.name in _BOOT_SEED_TABLES]


async def test_boot_seed_first_human_is_system_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-348: on an empty database the boot wrapper makes the first human a
    system admin AND the org admin, whatever its email.

    Exercises the REAL seeder and audit append against an in-memory SQLite
    database (no mocks) so the grant is proven end to end through
    ``farna.api.main._seed_modulo_users``, not just at the seeder seam.
    ``operator@example.com`` is deliberately not a literal admin address, so
    both grants can only come from "first human".
    """
    for key, value in (
        ("DATABASE_URL", "postgresql+asyncpg://localhost/test"),
        ("SECRET_KEY", "a" * 32),
        ("FERNET_KEY", "a" * 32),
    ):
        monkeypatch.setenv(key, value)

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import farna.api.main as main
    from farna.api import dependencies
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership
    from farna.settings import Settings

    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_boot_seed_tables()))
            await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        maker = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(dependencies, "get_or_create_engine", lambda _settings: engine)
        monkeypatch.setattr(dependencies, "get_or_create_session_factory", lambda _engine: maker)

        settings = Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key="a" * 32,
            fernet_key="a" * 32,
            fernet_key_old="",
            admin_password="testpass",
            redis_url="redis://localhost:6379/0",
            public_url="http://localhost:8000",
            watchdog_enabled=False,
            users="operator@example.com:supersecret",
        )

        await main._seed_modulo_users(settings)

        async with maker() as session:
            account = (await session.execute(select(Account).where(Account.email == "operator@example.com"))).scalar_one()
            membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == account.id))).scalar_one()

        assert account.is_system_admin is True
        assert membership.role == "admin"
    finally:
        await engine.dispose()
