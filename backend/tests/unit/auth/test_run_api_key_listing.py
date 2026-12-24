"""FAR-3498: internal run-scoped API keys and their user-facing listing treatment.

``mint_run_api_key`` creates a short-TTL, ``runner``-role, org-scoped key named
``run:<run_id>:node:<node_id>`` linked to the run via ``org_api_keys.run_id``.
Every sandbox dispatch issues one through ``core.credential_issuer``; the key is
revoked at run finalization (and by the compensating sweep) and rejected on
validation once expired.

These keys are internal lifecycle credentials, not user-managed API keys, so the
shared listing read ``list_api_keys`` must not surface them (active, expired,
revoked or orphaned by a deleted run whose ``run_id`` was nulled). The hiding
predicate is SQL, so the listing tests run against a real in-memory SQLite
database; a mocked session would return rows without applying the filter.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import get_db_session
from farna.api.main import app
from farna.auth import api_key as api_key_module
from farna.auth.api_key import (
    ApiKeyInvalidError,
    create_api_key,
    generate_api_key,
    list_api_keys,
    mint_run_api_key,
    revoke_run_api_key,
    validate_api_key,
)
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.db.models.account import Account
from farna.db.models.api_key import OrgApiKey
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation

_TABLES = [Organisation.__table__, Account.__table__, OrgApiKey.__table__]


@pytest.fixture
async def maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed_org_and_account(
    maker: async_sessionmaker[AsyncSession],
    *,
    slug_suffix: str = "",
) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(
            Organisation(
                id=org_id,
                name=f"Run key org {slug_suffix}",
                slug=f"run-key-org-{org_id.hex[:12]}",
            )
        )
        session.add(
            Account(
                id=account_id,
                email=f"run-key-{account_id.hex[:12]}@example.com",
                display_name="Run Key Owner",
            )
        )
    return org_id, account_id


def _plain_key_serializer(key: Any) -> dict[str, Any]:
    """Date-free serializer for real-SQLite tests (SQLite returns naive datetimes)."""
    return {
        "id": str(key.id),
        "name": key.name,
        "role": key.role,
        "scope": "org",
        "team_id": None,
        "lookup_prefix": f"mk_{key.lookup_prefix}****",
        "last_used_at": None,
        "created_at": "2025-01-01T00:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "revoked_at": None,
        "is_active": True,
    }


def _mock_run_key_row(*, expires_at: datetime) -> tuple[MagicMock, str]:
    full_key, prefix, hashed = generate_api_key()
    row = MagicMock()
    row.id = uuid.uuid4()
    row.name = f"run:{uuid.uuid4()}:node:node-a"
    row.lookup_prefix = prefix
    row.hashed_secret = hashed
    row.role = "runner"
    row.scope = "org"
    row.expires_at = expires_at
    row.revoked_at = None
    row.last_used_at = None
    return row, full_key


def _mock_validate_session(row: MagicMock) -> AsyncMock:
    result = MagicMock()
    result.scalars.return_value = [row]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)
    session.flush = AsyncMock()
    return session


@pytest.mark.asyncio
async def test_mint_run_api_key_persists_runner_org_scoped_run_linked_key(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, account_id = await _seed_org_and_account(maker)
    run_id = uuid.uuid4()

    async with maker() as session, session.begin():
        minted = await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=run_id,
            node_id="node-a",
            account_id=account_id,
            ttl_seconds=900,
        )
    assert minted is not None
    key, full_key = minted

    async with maker() as session:
        stored = (await session.execute(select(OrgApiKey).where(OrgApiKey.id == key.id))).scalar_one()

    assert stored.role == "runner"
    assert stored.scope == "org"
    assert stored.run_id == run_id
    assert stored.organisation_id == org_id
    assert stored.account_id == account_id
    assert stored.name == f"run:{run_id}:node:node-a"
    assert stored.team_id is None
    assert stored.expires_at is not None
    assert full_key.startswith("mk_")


@pytest.mark.asyncio
async def test_unexpired_run_scoped_key_validates() -> None:
    row, full_key = _mock_run_key_row(expires_at=datetime.now(UTC) + timedelta(minutes=10))
    session = _mock_validate_session(row)
    org_id = uuid.uuid4()

    validated = await validate_api_key(session, full_key, org_id)

    assert validated is row
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_run_scoped_key_is_rejected() -> None:
    row, full_key = _mock_run_key_row(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    session = _mock_validate_session(row)
    org_id = uuid.uuid4()

    with pytest.raises(ApiKeyInvalidError):
        await validate_api_key(session, full_key, org_id)


@pytest.mark.asyncio
async def test_revoke_run_api_key_revokes_only_the_org_run_linkage(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_a, account_a = await _seed_org_and_account(maker, slug_suffix="a")
    org_b, account_b = await _seed_org_and_account(maker, slug_suffix="b")
    run_a = uuid.uuid4()
    run_b = uuid.uuid4()

    async with maker() as session, session.begin():
        target, _target_secret = await mint_run_api_key(
            session,
            org_id=org_a,
            run_id=run_a,
            node_id="node-a",
            account_id=account_a,
            ttl_seconds=600,
        )
        same_org_other_run, _ = await mint_run_api_key(
            session,
            org_id=org_a,
            run_id=run_b,
            node_id="node-a",
            account_id=account_a,
            ttl_seconds=600,
        )
        other_org_same_run, _ = await mint_run_api_key(
            session,
            org_id=org_b,
            run_id=run_a,
            node_id="node-a",
            account_id=account_b,
            ttl_seconds=600,
        )
    assert target is not None
    assert same_org_other_run is not None
    assert other_org_same_run is not None

    async with maker() as session, session.begin():
        revoked_count = await revoke_run_api_key(session, run_id=run_a, org_id=org_a)

    async with maker() as session:
        rows = {row.id: row for row in (await session.execute(select(OrgApiKey))).scalars()}
        repeat_count = await revoke_run_api_key(session, run_id=run_a, org_id=org_a)

    assert revoked_count == 1
    assert repeat_count == 0
    assert rows[target.id].revoked_at is not None
    assert rows[same_org_other_run.id].revoked_at is None
    assert rows[other_org_same_run.id].revoked_at is None


@pytest.mark.asyncio
async def test_list_api_keys_hides_internal_run_scoped_keys(
    monkeypatch: pytest.MonkeyPatch,
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, account_id = await _seed_org_and_account(maker)
    run_id = uuid.uuid4()
    orphan_name = f"run:{uuid.uuid4()}:node:node-b"

    async with maker() as session, session.begin():
        await create_api_key(session, org_id=org_id, name="Release key", role="operator", account_id=account_id)
        await create_api_key(session, org_id=org_id, name="CI runner key", role="runner", account_id=account_id)
        run_key, _run_secret = await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=run_id,
            node_id="node-a",
            account_id=account_id,
            ttl_seconds=600,
        )
        await create_api_key(session, org_id=org_id, name=orphan_name, role="runner", account_id=account_id)
    assert run_key is not None

    monkeypatch.setattr(api_key_module, "_serialize_key", _plain_key_serializer)
    async with maker() as session:
        listed = await list_api_keys(session, org_id)

    names = {entry["name"] for entry in listed}
    assert names == {"Release key", "CI runner key"}
    assert run_key.name not in names
    assert orphan_name not in names


@pytest.mark.asyncio
async def test_list_api_keys_hides_internal_keys_even_with_revoked_included(
    monkeypatch: pytest.MonkeyPatch,
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, account_id = await _seed_org_and_account(maker)
    active_run_id = uuid.uuid4()
    revoked_run_id = uuid.uuid4()

    async with maker() as session, session.begin():
        await create_api_key(session, org_id=org_id, name="Visible key", role="operator", account_id=account_id)
        revoked_user_key, _ = await create_api_key(session, org_id=org_id, name="Revoked user key", role="runner", account_id=account_id)
        revoked_user_key.revoked_at = datetime.now(UTC)
        await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=active_run_id,
            node_id="node-a",
            account_id=account_id,
            ttl_seconds=600,
        )
        await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=revoked_run_id,
            node_id="node-b",
            account_id=account_id,
            ttl_seconds=600,
        )
        await session.flush()
        await revoke_run_api_key(session, run_id=revoked_run_id, org_id=org_id)

    monkeypatch.setattr(api_key_module, "_serialize_key", _plain_key_serializer)
    async with maker() as session:
        active_only = await list_api_keys(session, org_id)
        with_revoked = await list_api_keys(session, org_id, include_revoked=True)

    assert {entry["name"] for entry in active_only} == {"Visible key"}
    assert {entry["name"] for entry in with_revoked} == {"Visible key", "Revoked user key"}


@pytest.mark.asyncio
async def test_get_api_keys_route_hides_internal_run_keys(
    monkeypatch: pytest.MonkeyPatch,
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, account_id = await _seed_org_and_account(maker)
    run_id = uuid.uuid4()
    orphan_name = f"run:{uuid.uuid4()}:node:node-b"

    async with maker() as session, session.begin():
        await create_api_key(session, org_id=org_id, name="Operator key", role="operator", account_id=account_id)
        await mint_run_api_key(
            session,
            org_id=org_id,
            run_id=run_id,
            node_id="node-a",
            account_id=account_id,
            ttl_seconds=600,
        )
        await create_api_key(session, org_id=org_id, name=orphan_name, role="runner", account_id=account_id)

    principal = TenantPrincipal(
        username="run-key-admin@example.com",
        organisation_id=org_id,
        account_id=account_id,
        org_role="admin",
    )
    monkeypatch.setattr(api_key_module, "_serialize_key", _plain_key_serializer)

    async with maker() as session:
        app.dependency_overrides[get_current_tenant_user] = lambda: principal
        app.dependency_overrides[get_db_session] = lambda: session
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/v1/api-keys")
        finally:
            app.dependency_overrides.pop(get_current_tenant_user, None)
            app.dependency_overrides.pop(get_db_session, None)

    assert response.status_code == 200
    assert [entry["name"] for entry in response.json()] == ["Operator key"]
