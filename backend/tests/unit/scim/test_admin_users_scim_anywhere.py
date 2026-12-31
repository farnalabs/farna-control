"""Admin user list and row actions report SCIM management in another org (FAR-3790).

A user SCIM-managed in another organisation where SCIM is enforced is refused a
password reset (409). The list exposes the same fact as ``scim_managed_anywhere``
without taking the locking membership rows, and every single-row user response
keeps the flag so a row replacement does not drop it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_current_user, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import admin as admin_routes
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.audit_coverage import audit_session
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.core.scim_managed import account_ids_scim_managed_anywhere
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import set_rls_org
from farna.settings import get_settings
from tests.unit.scim.helpers import ORG_ID, make_settings

_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_MEMBER_TWO_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a4")
_NORMAL_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a5")
_MEMBER_URL = f"/api/v1/admin/users/{_MEMBER_ID}"

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
    ScimOAuthClient.__table__,
]


def _settings(**overrides: object) -> Any:
    values: dict[str, object] = {"scim_enabled": True, "scim_default_org_id": str(_OTHER_ORG_ID)}
    values.update(overrides)
    return make_settings(**values)


def _team_plan() -> DbPlanContext:
    return DbPlanContext(FeatureFlagRegistry(current_tier="team"))


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    async with async_sessionmaker(engine)() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="Org", slug="org"))
        session.add(Organisation(id=_OTHER_ORG_ID, name="Other Org", slug="other-org"))
        people = (
            (_ADMIN_ID, "admin@example.com", True),
            (_MEMBER_ID, "member@example.com", False),
            (_MEMBER_TWO_ID, "member-two@example.com", False),
            (_NORMAL_ID, "normal@example.com", False),
        )
        for account_id, email, is_system_admin in people:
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
                    is_system_admin=is_system_admin,
                    is_break_glass=False,
                )
            )
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_ADMIN_ID, role="admin"))
        # Marked in the caller's organisation too, which is NOT the SCIM target:
        # the caller-org marker is not enforced (scim_managed false) while the
        # OTHER-organisation marker is (scim_managed_anywhere true).
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_MEMBER_ID, role="runner", scim_managed=True))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_MEMBER_TWO_ID, role="runner"))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_NORMAL_ID, role="viewer"))
        session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_MEMBER_ID, role="runner", scim_managed=True))
        session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_MEMBER_TWO_ID, role="runner", scim_managed=True))
        # A marked row on an exempt system-admin account never reports as managed.
        session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_ADMIN_ID, role="viewer", scim_managed=True))


class _Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.maker() as session:
            yield session

    def run(self, work: Callable[[AsyncSession], Coroutine[Any, Any, Any]]) -> Any:
        async def _go() -> Any:
            async with self.maker() as session, session.begin():
                return await work(session)

        return asyncio.run(_go())

    def execute(self, statement: Any) -> None:
        self.run(lambda session: session.execute(statement))

    def account(self, account_id: uuid.UUID) -> Account | None:
        return self.run(lambda session: session.scalar(select(Account).where(Account.id == account_id)))

    def member(self, org_id: uuid.UUID = _OTHER_ORG_ID) -> OrgMembership:
        return self.run(
            lambda session: session.scalar(
                select(OrgMembership).where(
                    OrgMembership.account_id == _MEMBER_ID,
                    OrgMembership.organisation_id == org_id,
                )
            )
        )


@pytest.fixture
def database(tmp_path: Path) -> Generator[_Database, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-anywhere.db'}")
    asyncio.run(_seed(engine))
    yield _Database(engine)
    asyncio.run(engine.dispose())


@pytest.fixture
def config() -> dict[str, Any]:
    return {"settings": _settings(), "plan": _team_plan()}


@pytest.fixture
def client(database: _Database, config: dict[str, Any]) -> Generator[TestClient, None, None]:
    tenant = TenantPrincipal(username="admin@example.com", organisation_id=ORG_ID, account_id=_ADMIN_ID, org_role="admin")
    system = AuthenticatedPrincipal(
        username="admin@example.com",
        organisation_id=ORG_ID,
        account_id=_ADMIN_ID,
        org_role="admin",
        is_system_admin=True,
    )

    async def _plan(*_args: Any, **_kwargs: Any) -> Any:
        return config["plan"]

    overrides: dict[Any, Any] = {
        get_settings: lambda: config["settings"],
        get_db_session: database.session,
        audit_session: database.session,
        _get_engine: lambda: None,
        get_plan_context: _team_plan,
        get_scim_plan_context: _team_plan,
        get_current_tenant_user: lambda: tenant,
        get_current_tenant_user_or_api_key: lambda: tenant,
        get_current_user: lambda: system,
    }
    previous = {key: app.dependency_overrides.get(key) for key in overrides}
    app.dependency_overrides.update(overrides)
    try:
        with (
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()),
            patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
            patch("farna.api.routes.admin.append_audit_event", new=AsyncMock()),
            patch("farna.core.scim_managed.resolve_plan_context", new=_plan),
        ):
            yield TestClient(app)
    finally:
        for key, value in previous.items():
            if value is None:
                app.dependency_overrides.pop(key, None)
            else:
                app.dependency_overrides[key] = value


def _items_by_id(response: Any) -> dict[str, dict[str, Any]]:
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["items"]}


def test_admin_list_reports_managed_anywhere_for_another_org_member(client: TestClient) -> None:
    items = _items_by_id(client.get("/api/v1/admin/users"))

    member = items[str(_MEMBER_ID)]
    assert member["scim_managed"] is False
    assert member["scim_managed_anywhere"] is True


def test_admin_list_reports_false_anywhere_for_a_normal_and_exempt_user(client: TestClient) -> None:
    items = _items_by_id(client.get("/api/v1/admin/users"))

    normal = items[str(_NORMAL_ID)]
    assert normal["scim_managed"] is False
    assert normal["scim_managed_anywhere"] is False
    admin = items[str(_ADMIN_ID)]
    assert admin["scim_managed_anywhere"] is False


def test_admin_list_does_not_call_the_locking_membership_helper(client: TestClient) -> None:
    with (
        patch("farna.core.scim_managed.lock_memberships_for_account", new=AsyncMock(return_value=[])) as scim_lock,
        patch.object(admin_routes, "lock_memberships_for_account", new=AsyncMock(return_value=[])) as route_lock,
        patch("farna.core.scim_managed.account_is_scim_managed_anywhere", new=AsyncMock(return_value=False)) as locking_check,
    ):
        response = client.get("/api/v1/admin/users")

    assert response.status_code == 200, response.text
    scim_lock.assert_not_awaited()
    route_lock.assert_not_awaited()
    locking_check.assert_not_awaited()


def test_admin_update_user_response_keeps_managed_anywhere(client: TestClient) -> None:
    response = client.put(_MEMBER_URL, json={"org_role": "operator"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scim_managed"] is False
    assert body["scim_managed_anywhere"] is True


def test_admin_deactivate_and_reactivate_responses_keep_managed_anywhere(client: TestClient) -> None:
    # The deactivation definer is Postgres-only; the route's response flag is
    # what this pins, so the tombstone step is stubbed.
    with patch.object(admin_routes, "_deactivate_target_membership", new=AsyncMock(return_value="runner")):
        deactivated = client.post(f"{_MEMBER_URL}/deactivate")
    assert deactivated.status_code == 200, deactivated.text
    assert deactivated.json()["scim_managed"] is False
    assert deactivated.json()["scim_managed_anywhere"] is True

    reactivated = client.post(f"{_MEMBER_URL}/reactivate")
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()["scim_managed"] is False
    assert reactivated.json()["scim_managed_anywhere"] is True


def test_admin_update_system_admin_response_keeps_managed_anywhere_accurate(client: TestClient) -> None:
    granted = client.put(f"{_MEMBER_URL}/system-admin", json={"is_system_admin": True})
    assert granted.status_code == 200, granted.text
    assert granted.json()["is_system_admin"] is True
    assert granted.json()["scim_managed_anywhere"] is False

    revoked = client.put(f"{_MEMBER_URL}/system-admin", json={"is_system_admin": False})
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["is_system_admin"] is False
    assert revoked.json()["scim_managed_anywhere"] is True


@pytest.mark.parametrize(
    "settings_overrides",
    [
        {"scim_enabled": False},
        {"scim_token": ""},
        {"scim_default_org_id": "not-a-uuid"},
    ],
    ids=["disabled", "token-removed", "bad-target"],
)
def test_bulk_helper_short_circuits_when_scim_is_not_operating(database: _Database, settings_overrides: dict[str, object]) -> None:
    accounts = [database.account(_MEMBER_ID)]

    result = database.run(lambda session: account_ids_scim_managed_anywhere(session, _settings(**settings_overrides), accounts))

    assert result == set()


def test_bulk_helper_enforces_an_oauth_client_without_static_token(database: _Database) -> None:
    settings = _settings(scim_token="")
    account = database.account(_MEMBER_ID)

    def _add_client(session: AsyncSession) -> None:
        session.add(
            ScimOAuthClient(
                organisation_id=_OTHER_ORG_ID,
                client_id=f"client-{uuid.uuid4().hex}",
                client_secret_hash="0" * 64,
                name="idp",
                generation=1,
                account_id=_ADMIN_ID,
            )
        )

    async def _run(session: AsyncSession) -> set[uuid.UUID]:
        await set_rls_org(session, _OTHER_ORG_ID)
        return await account_ids_scim_managed_anywhere(session, settings, [account])

    async def _go() -> Any:
        async with database.maker() as session, session.begin():
            _add_client(session)
        async with database.maker() as session, session.begin():
            with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
                return await _run(session)

    results = asyncio.run(_go())

    assert results == {_MEMBER_ID}


def test_bulk_helper_handles_no_candidates_and_no_marks(database: _Database) -> None:
    settings = _settings()
    normal_account = database.account(_NORMAL_ID)
    with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
        empty = database.run(lambda session: account_ids_scim_managed_anywhere(session, settings, []))
        only_idless = database.run(lambda session: account_ids_scim_managed_anywhere(session, settings, [SimpleNamespace()]))
        normal = database.run(lambda session: account_ids_scim_managed_anywhere(session, settings, [normal_account]))

    assert empty == set()
    assert only_idless == set()
    assert normal == set()


def test_bulk_helper_reports_only_non_exempt_enforced_marks_without_locking(database: _Database) -> None:
    settings = _settings()
    accounts = [
        database.account(_ADMIN_ID),
        database.account(_MEMBER_ID),
        database.account(_MEMBER_TWO_ID),
        database.account(_NORMAL_ID),
    ]

    async def _run(session: AsyncSession) -> set[uuid.UUID]:
        with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
            return await account_ids_scim_managed_anywhere(session, settings, accounts)

    with patch("farna.core.scim_managed.lock_memberships_for_account", new=AsyncMock(return_value=[])) as lock:
        result = database.run(_run)

    assert result == {_MEMBER_ID, _MEMBER_TWO_ID}
    lock.assert_not_awaited()
