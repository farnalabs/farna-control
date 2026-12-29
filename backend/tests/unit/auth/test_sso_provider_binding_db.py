"""Legacy-link adoption and provider-change revocation against a real database (FAR-3693).

Every install has two reserved organisations seeded by migration, and the boot
seed can put a provider row in one of them, so these run the real queries rather
than mocking the organisation count or the provider listing.
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.auth import sso
from farna.db.crud import sso_provider as sso_provider_crud
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.organisation import REGISTRY_ORG_ID, SYSTEM_ORG_ID, Organisation
from farna.db.models.sso_provider import REVOKED_PROVIDER_KEY, SsoProvider, db_provider_key
from farna.settings import Settings

_TENANT = uuid.UUID("00000000-0000-0000-0000-0000000000e1")
_LAST_LOGIN = datetime(2026, 1, 10, tzinfo=UTC).replace(tzinfo=None)
_BEFORE = _LAST_LOGIN - timedelta(days=1)
_SUBJECT = "saml:https://idp.example.com:admin"


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[Organisation.__table__, SsoProvider.__table__, Account.__table__])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db, db.begin():
        for org_id, slug in ((SYSTEM_ORG_ID, "orphan"), (REGISTRY_ORG_ID, "sentinel"), (_TENANT, "tenant")):
            db.add(Organisation(id=org_id, name=slug, slug=slug, settings_json={}))
        await db.flush()
        yield db
    await engine.dispose()


async def _provider(db: AsyncSession, org_id: uuid.UUID, *, name: str = "Corporate") -> SsoProvider:
    row = SsoProvider(
        organisation_id=org_id,
        provider_type="saml",
        name=name,
        provider_id=name.lower(),
        metadata_url="https://idp.example.com/metadata",
        created_at=_BEFORE,
        updated_at=_BEFORE,
    )
    db.add(row)
    await db.flush()
    return row


async def _linked_account(db: AsyncSession, *, key: str | None, admin: bool = False, break_glass: bool = False) -> Account:
    account = Account(
        email=f"{uuid.uuid4().hex}@example.com",
        display_name="Linked",
        auth_provider="saml",
        sso_subject=_SUBJECT,
        sso_provider_key=key,
        is_system_admin=admin,
        is_break_glass=break_glass,
        break_glass_expires_at=_LAST_LOGIN if break_glass else None,
        last_login=_LAST_LOGIN,
    )
    db.add(account)
    await db.flush()
    return account


async def _stored_key(db: AsyncSession, account: Account) -> str | None:
    return (await db.execute(select(Account.sso_provider_key).where(Account.id == account.id))).scalar_one()


async def _adoptable(db: AsyncSession, row: SsoProvider) -> bool:
    settings = Settings(database_url="postgresql+asyncpg://localhost/test", secret_key="a" * 32, fernet_key="a" * 32)
    account = await _linked_account(db, key=None, admin=True)
    identity = sso.SsoIdentity("saml", _SUBJECT, db_provider_key(row.id))
    return await sso._is_only_possible_issuer(db, settings, account, identity, _TENANT)


@pytest.mark.parametrize("org_id", [_TENANT, SYSTEM_ORG_ID, REGISTRY_ORG_ID], ids=["tenant", "system-org", "registry-org"])
async def test_one_tenant_organisation_with_one_provider_adopts(session: AsyncSession, org_id: uuid.UUID) -> None:
    row = await _provider(session, org_id)

    assert await _adoptable(session, row) is True


async def test_second_provider_in_a_reserved_organisation_is_seen(session: AsyncSession) -> None:
    row = await _provider(session, _TENANT)
    await _provider(session, SYSTEM_ORG_ID, name="Seeded")

    assert await _adoptable(session, row) is False


async def test_second_tenant_organisation_is_ambiguous(session: AsyncSession) -> None:
    row = await _provider(session, _TENANT)
    session.add(Organisation(id=uuid.uuid4(), name="other", slug="other", settings_json={}))
    await session.flush()

    assert await _adoptable(session, row) is False


async def _privileged_and_ordinary(db: AsyncSession, row: SsoProvider) -> tuple[list[Account], list[Account]]:
    key = db_provider_key(row.id)
    revoked = [
        await _linked_account(db, key=key, admin=True),
        await _linked_account(db, key=key, break_glass=True),
        await _linked_account(db, key=None, admin=True),
    ]
    kept = [
        await _linked_account(db, key=key),
        await _linked_account(db, key=f"db:{uuid.uuid4()}", admin=True),
        await _linked_account(db, key="env:saml", admin=True),
    ]
    return revoked, kept


async def _update(db: AsyncSession, row: SsoProvider, **updates: str | None) -> AsyncMock:
    audit = AsyncMock()
    with patch.object(sso_provider_crud, "append_audit_event", new=audit), patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new=AsyncMock()):
        await sso_provider_crud.update_provider(db, row.id, org_id=_TENANT, fernet_key="unused", **updates)
    return audit


@pytest.mark.parametrize(
    "field",
    ["client_id", "discovery_url", "metadata_url", "metadata_xml", "entity_id"],
)
async def test_changing_a_trust_field_revokes_privileged_links(session: AsyncSession, field: str) -> None:
    row = await _provider(session, _TENANT)
    revoked, kept = await _privileged_and_ordinary(session, row)
    before = [await _stored_key(session, account) for account in kept]

    audit = await _update(session, row, **{field: "https://changed.example.com"})

    assert [await _stored_key(session, account) for account in revoked] == [REVOKED_PROVIDER_KEY] * 3
    assert [await _stored_key(session, account) for account in kept] == before
    assert set(audit.await_args.kwargs["payload_json"]["revoked_sso_link_account_ids"]) == {str(account.id) for account in revoked}


async def test_resaving_unchanged_trust_fields_keeps_links(session: AsyncSession) -> None:
    row = await _provider(session, _TENANT)
    account = await _linked_account(session, key=db_provider_key(row.id), admin=True)

    audit = await _update(session, row, name="Renamed", metadata_url="https://idp.example.com/metadata", metadata_xml="")

    assert await _stored_key(session, account) == db_provider_key(row.id)
    assert "revoked_sso_link_account_ids" not in audit.await_args.kwargs["payload_json"]


async def test_deleting_a_provider_revokes_unrecorded_privileged_links(session: AsyncSession) -> None:
    row = await _provider(session, _TENANT)
    account = await _linked_account(session, key=None, admin=True)

    with patch.object(sso_provider_crud, "append_audit_event", new=AsyncMock()):
        await sso_provider_crud.delete_provider(session, row.id, org_id=_TENANT)

    assert await _stored_key(session, account) == REVOKED_PROVIDER_KEY


async def test_creating_a_provider_revokes_unrecorded_privileged_links(session: AsyncSession) -> None:
    account = await _linked_account(session, key=None, admin=True)

    with patch.object(sso_provider_crud, "append_audit_event", new=AsyncMock()), patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new=AsyncMock()):
        await sso_provider_crud.create_provider(session, provider_type="saml", name="Replacement", fernet_key="unused", org_id=_TENANT)

    assert await _stored_key(session, account) == REVOKED_PROVIDER_KEY
