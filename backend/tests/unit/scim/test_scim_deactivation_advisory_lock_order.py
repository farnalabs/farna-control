"""Last-admin advisory-lock ordering for cross-org deactivation.

These tests pin the ordering contract the deactivation paths share: the
last-admin advisory xact locks are acquired for every active target-membership
organisation (plus the caller's or SCIM organisation) in ascending org-id order
before the last-admin guard and the ``deactivate_break_glass`` SECURITY DEFINER,
which locks the same set in the same order.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes import admin as admin_routes
from farna.api.routes import scim as scim_routes
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import ScimPrincipal
from farna.db.crud import last_admin_guard
from farna.db.crud.last_admin_guard import LastAdminLockoutError, acquire_last_admin_org_locks
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from tests.unit.scim.helpers import make_settings

_CALLER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000009")
_ACTIVE_LOW_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_ACTIVE_MID_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000005")
_DEACTIVATED_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000007")
_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")

_EXPECTED_ORG_ORDER = [_ACTIVE_LOW_ORG_ID, _ACTIVE_MID_ORG_ID, _CALLER_ORG_ID]

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
]


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    async with async_sessionmaker(engine)() as session, session.begin():
        for org_id, slug in (
            (_CALLER_ORG_ID, "caller"),
            (_ACTIVE_LOW_ORG_ID, "active-low"),
            (_ACTIVE_MID_ORG_ID, "active-mid"),
            (_DEACTIVATED_ORG_ID, "deactivated"),
        ):
            session.add(Organisation(id=org_id, name=slug, slug=slug))
        for account_id, email in ((_ADMIN_ID, "admin@example.com"), (_MEMBER_ID, "member@example.com")):
            session.add(
                Account(
                    id=account_id,
                    email=email,
                    display_name=email,
                    kind="human",
                    auth_provider="local",
                    preferences={},
                    active=True,
                    must_change_password=False,
                    is_system_admin=False,
                    is_break_glass=False,
                )
            )
        session.add(OrgMembership(organisation_id=_CALLER_ORG_ID, account_id=_ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=_CALLER_ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(OrgMembership(organisation_id=_ACTIVE_LOW_ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(OrgMembership(organisation_id=_ACTIVE_MID_ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(
            OrgMembership(
                organisation_id=_DEACTIVATED_ORG_ID,
                account_id=_MEMBER_ID,
                role="runner",
                deactivated_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
        )


class _Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.maker() as session:
            yield session


@pytest.fixture
def database(tmp_path: Path) -> Generator[_Database, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'advisory-lock-order.db'}")
    asyncio.run(_seed(engine))
    yield _Database(engine)
    asyncio.run(engine.dispose())


def _caller_principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="admin@example.com",
        organisation_id=_CALLER_ORG_ID,
        account_id=_ADMIN_ID,
        org_role="admin",
    )


class _SqliteSession:
    def __init__(self) -> None:
        self.executed = 0

    def get_bind(self) -> Any:
        return type("Bind", (), {"dialect": type("Dialect", (), {"name": "sqlite"})()})()

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        self.executed += 1
        return MagicMock()


def test_acquire_last_admin_org_locks_orders_unique_org_ids() -> None:
    recorded: list[uuid.UUID] = []

    async def _acquire(_session: Any, org_id: uuid.UUID) -> None:
        recorded.append(org_id)

    async def _run() -> None:
        with (
            patch.object(last_admin_guard, "_dialect_name", new=AsyncMock(return_value="postgresql")),
            patch.object(last_admin_guard, "_acquire_org_lock", new=_acquire),
        ):
            await acquire_last_admin_org_locks(
                MagicMock(),
                [_CALLER_ORG_ID, _ACTIVE_LOW_ORG_ID, _ACTIVE_MID_ORG_ID, _ACTIVE_LOW_ORG_ID],
            )

    asyncio.run(_run())

    assert recorded == _EXPECTED_ORG_ORDER


def test_acquire_last_admin_org_locks_is_a_noop_on_sqlite() -> None:
    session = _SqliteSession()

    asyncio.run(acquire_last_admin_org_locks(session, _EXPECTED_ORG_ORDER))

    assert session.executed == 0


def test_admin_deactivate_acquires_active_org_advisory_locks_before_guard(database: _Database) -> None:
    calls: list[tuple[str, Any]] = []

    async def _acquire(_session: Any, org_ids: Any) -> None:
        calls.append(("advisory", list(org_ids)))

    async def _guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append(("guard", None))
        raise LastAdminLockoutError(org_id=_CALLER_ORG_ID, reason="stop after guard")

    async def _run() -> None:
        async with database.maker() as session:
            with (
                patch.object(admin_routes, "acquire_last_admin_org_locks", new=_acquire),
                patch.object(admin_routes, "assert_not_last_admin", new=_guard),
                pytest.raises(HTTPException) as refused,
            ):
                await admin_routes.admin_deactivate_user(
                    _MEMBER_ID,
                    _caller_principal(),
                    session=session,
                    settings=make_settings(),
                )
        assert refused.value.status_code == 422

    asyncio.run(_run())

    assert calls == [("advisory", _EXPECTED_ORG_ORDER), ("guard", None)]


def test_scim_deactivate_acquires_active_org_advisory_locks_before_guard(database: _Database) -> None:
    calls: list[tuple[str, Any]] = []

    async def _acquire(_session: Any, org_ids: Any) -> None:
        calls.append(("advisory", list(org_ids)))

    async def _guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append(("guard", None))
        raise LastAdminLockoutError(org_id=_CALLER_ORG_ID, reason="stop after guard")

    async def _run() -> None:
        async with database.maker() as session, session.begin():
            with (
                patch.object(scim_routes, "_resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
                patch.object(scim_routes, "acquire_last_admin_org_locks", new=_acquire),
                patch.object(scim_routes, "assert_not_last_admin", new=_guard),
                pytest.raises(LastAdminLockoutError),
            ):
                await scim_routes._deactivate_scim_user(session, _CALLER_ORG_ID, _MEMBER_ID)

    asyncio.run(_run())

    assert calls == [("advisory", _EXPECTED_ORG_ORDER), ("guard", None)]


def test_scim_delete_acquires_active_org_advisory_locks_before_guard(database: _Database) -> None:
    calls: list[tuple[str, Any]] = []

    async def _acquire(_session: Any, org_ids: Any) -> None:
        calls.append(("advisory", list(org_ids)))

    async def _guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append(("guard", None))
        raise LastAdminLockoutError(org_id=_CALLER_ORG_ID, reason="stop after guard")

    request = MagicMock()

    async def _run() -> None:
        async with database.maker() as session:
            with (
                patch.object(scim_routes, "_resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
                patch.object(scim_routes, "acquire_last_admin_org_locks", new=_acquire),
                patch.object(scim_routes, "assert_not_last_admin", new=_guard),
                pytest.raises(HTTPException) as refused,
            ):
                await scim_routes.delete_user(
                    _MEMBER_ID,
                    request,
                    ScimPrincipal(organisation_id=_CALLER_ORG_ID),
                    session,
                    make_settings(),
                )
        assert refused.value.status_code == 409

    asyncio.run(_run())

    assert calls == [("advisory", _EXPECTED_ORG_ORDER), ("guard", None)]
