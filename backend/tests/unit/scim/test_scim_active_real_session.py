"""Real-session coverage for the SCIM ``active`` revive and echo (FAR-3229).

The SCIM ``active`` value is the conjunction of the operator-only global
``accounts.active`` flag and a live membership (``org_memberships.deactivated_at``
clear and ``scim_deleted_at`` clear); the global flag is never emitted on its
own. Deactivation (``active=false``) stays visible; only DELETE hides. Two
defects hid behind mocked tests:

1. PUT/PATCH ``active=true`` on a tombstoned membership was a no-op — the
   request was accepted, the tombstone stayed, and the response echoed
   ``active=false``.
2. A deactivation runs the ``deactivate_break_glass`` SECURITY DEFINER as raw
   ``text()`` SQL, which does not notify the ORM identity map, so the mutation
   echo (and a following GET) read the stale ``deactivated_at=None`` and
   reported ``active=true``.

These tests run the REAL SCIM routes against a REAL SQLite session. The only
replaced seam is the Postgres-only ``scim_deactivate_user`` SECURITY DEFINER: the
fake performs the SAME raw UPDATE, so the identity-map path is exercised for
real instead of being stubbed at ``session.execute``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.settings import get_settings
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    ORG_ID,
    PATCH_USER_ACTIVATE_BODY,
    PATCH_USER_BODY,
    USER_CREATE_BODY,
    make_settings,
)

_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000004")
_SUSPENDED_ID = uuid.UUID("00000000-0000-0000-0000-000000000005")
_LIVE_ID = uuid.UUID("00000000-0000-0000-0000-000000000006")
_BANNED_ID = uuid.UUID("00000000-0000-0000-0000-000000000007")
_BREAK_GLASS_ID = uuid.UUID("00000000-0000-0000-0000-000000000008")

_TABLES = [Organisation.__table__, Account.__table__, OrgMembership.__table__, Team.__table__, TeamMembership.__table__]


def _account(account_id: uuid.UUID, email: str, display_name: str, *, active: bool = True, is_break_glass: bool = False) -> Account:
    return Account(
        id=account_id,
        email=email,
        display_name=display_name,
        kind="human",
        auth_provider="local",
        active=active,
        is_break_glass=is_break_glass,
        preferences={},
    )


def _membership(
    account_id: uuid.UUID,
    *,
    role: str = "runner",
    deactivated_at: datetime | None = None,
    scim_deleted_at: datetime | None = None,
) -> OrgMembership:
    return OrgMembership(
        organisation_id=ORG_ID,
        account_id=account_id,
        role=role,
        deactivated_at=deactivated_at,
        scim_deleted_at=scim_deleted_at,
    )


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="SCIM Real Org", slug="scim-real-org"))
        session.add(_account(_ADMIN_ID, "admin@example.com", "Admin"))
        session.add(_account(_SUSPENDED_ID, "suspended@example.com", "Suspended"))
        session.add(_account(_LIVE_ID, "live@example.com", "Live"))
        session.add(_account(_BANNED_ID, "banned@example.com", "Banned", active=False))
        # A break-glass row needs an expiry/deactivation marker (CHECK).
        break_glass = _account(_BREAK_GLASS_ID, "bg@example.com", "Break Glass", is_break_glass=True)
        break_glass.break_glass_expires_at = datetime(2030, 1, 1, tzinfo=UTC)
        session.add(break_glass)
        session.add(_membership(_ADMIN_ID, role="admin"))
        session.add(_membership(_SUSPENDED_ID, role="operator", deactivated_at=datetime(2025, 1, 1, tzinfo=UTC)))
        session.add(_membership(_LIVE_ID))
        # Global ban on a LIVE membership: visible, effective active=false.
        session.add(_membership(_BANNED_ID))
        session.add(_membership(_BREAK_GLASS_ID, role="admin"))


async def _fake_deactivate(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, *, caller_account_id: uuid.UUID) -> Account | None:
    """Mirror the SECURITY DEFINER's identity-map-blind membership tombstone."""
    from farna.db.crud.account import get_account_by_id

    account = await get_account_by_id(session, user_id)
    if account is None:
        return None
    await session.execute(
        text("UPDATE org_memberships SET deactivated_at = CURRENT_TIMESTAMP WHERE account_id = :account_id AND organisation_id = :org_id"),
        {"account_id": user_id.hex, "org_id": org_id.hex},
    )
    await session.refresh(account)
    return account


def _read_account_active(engine: AsyncEngine, account_id: uuid.UUID) -> bool:
    async def _read() -> bool:
        async with engine.connect() as conn:
            row = await conn.execute(text("SELECT active FROM accounts WHERE id = :account_id"), {"account_id": account_id.hex})
            return bool(row.scalar_one())

    return asyncio.run(_read())


def _read_membership(engine: AsyncEngine, account_id: uuid.UUID) -> tuple[str, bool]:
    async def _read() -> tuple[str, bool]:
        async with engine.connect() as conn:
            row = await conn.execute(
                text("SELECT role, deactivated_at FROM org_memberships WHERE account_id = :account_id AND organisation_id = :org_id"),
                {"account_id": account_id.hex, "org_id": ORG_ID.hex},
            )
            role, deactivated_at = row.one()
            return role, deactivated_at is None

    return asyncio.run(_read())


@pytest.fixture
def real_client(tmp_path: Path) -> Generator[tuple[TestClient, AsyncEngine], None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-active.db'}", echo=False)
    seeded = False

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        nonlocal seeded
        if not seeded:
            await _seed(engine)
            seeded = True
        # Mirror the real ``_get_session_factory`` shape: no expire-on-commit,
        # autobegin disabled (the routes open their own transaction).
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with maker() as session:
            yield session

    overrides = {
        get_settings: lambda: make_settings(),
        get_db_session: override_session,
        _get_engine: lambda: None,
        get_scim_principal: lambda: ScimPrincipal(organisation_id=ORG_ID),
        get_scim_plan_context: lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team")),
    }
    for dependency, provider in overrides.items():
        app.dependency_overrides[dependency] = provider
    try:
        with (
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
        ):
            yield TestClient(app), engine
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)
        asyncio.run(engine.dispose())


def test_put_active_true_revives_a_tombstoned_membership(real_client: tuple[TestClient, AsyncEngine]) -> None:
    client, engine = real_client
    body = {**USER_CREATE_BODY, "userName": "suspended@example.com", "active": True}

    resp = client.put(f"/scim/v2/Users/{_SUSPENDED_ID}", json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    assert resp.json()["active"] is True
    role, live = _read_membership(engine, _SUSPENDED_ID)
    assert live is True
    # A revive re-enables; it does not re-role the membership.
    assert role == "operator"


def test_patch_active_true_revives_a_tombstoned_membership(real_client: tuple[TestClient, AsyncEngine]) -> None:
    client, engine = real_client

    resp = client.patch(f"/scim/v2/Users/{_SUSPENDED_ID}", json=PATCH_USER_ACTIVATE_BODY, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    assert resp.json()["active"] is True
    _role, live = _read_membership(engine, _SUSPENDED_ID)
    assert live is True
    get_resp = client.get(f"/scim/v2/Users/{_SUSPENDED_ID}", headers=AUTH_HEADERS)
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["active"] is True


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PUT", {**USER_CREATE_BODY, "userName": "live@example.com", "active": False}),
        ("PATCH", PATCH_USER_BODY),
    ],
)
def test_deactivation_echo_reports_inactive_and_following_get_is_200_inactive(
    real_client: tuple[TestClient, AsyncEngine],
    method: str,
    body: dict[str, object],
) -> None:
    """FAR-3549: deactivation stays visible (200 active=false), not 404.

    ``scim_deactivate_user`` is replaced by a seam that performs the SAME raw
    UPDATE the SECURITY DEFINER does; ``scim_user_active`` is REAL. The echo
    must report ``active=false`` and the following GET must still return the
    resource with ``active=false`` (deactivation is not SCIM deletion).
    """
    client, engine = real_client

    with patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(side_effect=_fake_deactivate)):
        resp = client.request(method, f"/scim/v2/Users/{_LIVE_ID}", json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    assert resp.json()["active"] is False
    get_resp = client.get(f"/scim/v2/Users/{_LIVE_ID}", headers=AUTH_HEADERS)
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["active"] is False
    _role, live = _read_membership(engine, _LIVE_ID)
    assert live is False


def test_revive_does_not_lift_an_operator_ban(real_client: tuple[TestClient, AsyncEngine]) -> None:
    """A membership revive must never write the global ``accounts.active`` ban."""
    client, engine = real_client
    body = {**USER_CREATE_BODY, "userName": "banned@example.com", "active": True}

    resp = client.put(f"/scim/v2/Users/{_BANNED_ID}", json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 200, resp.text
    # The membership is live, but the operator ban keeps effective active false.
    assert resp.json()["active"] is False
    assert _read_account_active(engine, _BANNED_ID) is False
    _role, live = _read_membership(engine, _BANNED_ID)
    assert live is True


def test_break_glass_user_is_still_404(real_client: tuple[TestClient, AsyncEngine]) -> None:
    client, _engine = real_client
    body = {**USER_CREATE_BODY, "userName": "bg@example.com", "active": True}

    resp = client.put(f"/scim/v2/Users/{_BREAK_GLASS_ID}", json=body, headers=AUTH_HEADERS)

    assert resp.status_code == 404
