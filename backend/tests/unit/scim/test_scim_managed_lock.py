"""SCIM-managed users and teams cannot be changed by hand (FAR-3646).

Real SCIM routes, real admin and team routes and a real SQLite session.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Select, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import admin as admin_routes
from farna.api.routes import admin_orgs
from farna.api.routes.auth import _ensure_invite_membership
from farna.auth import sso
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.audit_coverage import audit_session
from farna.core.feature_flags import CommunityTier, DbPlanContext, FeatureFlagRegistry
from farna.core.scim_managed import (
    SCIM_MANAGED_TEAM_DETAIL,
    SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL,
    SCIM_MANAGED_USER_DETAIL,
    account_is_scim_managed_anywhere,
    scim_enforced_for_org,
)
from farna.db.crud.scim import scim_delete_group_by_id, scim_mark_group_managed, scim_update_group
from farna.db.crud.team import get_team_for_update
from farna.db.models.account import Account
from farna.db.models.api_key import OrgApiKey
from farna.db.models.base import Base
from farna.db.models.invitation import Invitation
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.models.token_family import TokenFamily
from farna.settings import get_settings
from tests.unit.scim.helpers import AUTH_HEADERS, ORG_ID, make_settings

_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a3")
_MEMBERSHIP_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a4")
_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_SERVICE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a5")
_OTHER_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a6")
_KEY_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a7")
_STRONG_PASSWORD = "Correct-Horse-Battery-Staple-42!"
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
_USER_URL = f"/api/v1/admin/users/{_MEMBER_ID}"
_TEAM_URL = f"/api/v1/teams/{_TEAM_ID}"
_ADMIN_TEAM_URL = f"/api/v1/admin/teams/{_TEAM_ID}"

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
    Invitation.__table__,
    OrgApiKey.__table__,
    TokenFamily.__table__,
]


def _settings(**overrides: object) -> Any:
    values: dict[str, object] = {"scim_enabled": True, "scim_default_org_id": str(ORG_ID)}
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
        for account_id, email in ((_ADMIN_ID, "admin@example.com"), (_MEMBER_ID, "member@example.com")):
            session.add(Account(id=account_id, email=email, display_name=email, kind="human", auth_provider="local", preferences={}, active=True, must_change_password=False, is_system_admin=False, is_break_glass=False))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(Team(id=_TEAM_ID, organisation_id=ORG_ID, name="Platform", account_id=_ADMIN_ID))
        session.add(TeamMembership(id=_MEMBERSHIP_ID, organisation_id=ORG_ID, team_id=_TEAM_ID, account_id=_MEMBER_ID, role="viewer"))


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

    def scalar(self, statement: Any) -> Any:
        return self.run(lambda session: session.scalar(statement))

    def manage(self) -> None:
        """Mark the member and the team as SCIM-written."""
        self.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID).values(scim_managed=True))
        self.execute(update(Team).values(scim_managed=True))

    def mark_team_managed(self) -> None:
        """Mark only the team as SCIM-written (the member is hand-made)."""
        self.execute(update(Team).values(scim_managed=True))

    def account(self, account_id: uuid.UUID) -> Account | None:
        return self.scalar(select(Account).where(Account.id == account_id))

    def deactivate_member(self) -> None:
        self.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID).values(deactivated_at=datetime.now(UTC)))

    def member(self) -> OrgMembership:
        return self.scalar(select(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID))

    def team(self) -> Team:
        return self.scalar(select(Team).where(Team.id == _TEAM_ID))


@pytest.fixture
def database(tmp_path: Path) -> Generator[_Database, None, None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-managed.db'}")
    asyncio.run(_seed(engine))
    yield _Database(engine)
    asyncio.run(engine.dispose())


@pytest.fixture
def config() -> dict[str, Any]:
    """The live settings and organisation plan; a test mutates them."""
    return {"settings": _settings(), "plan": _team_plan()}


@pytest.fixture
def client(database: _Database, config: dict[str, Any]) -> Generator[TestClient, None, None]:
    principal = TenantPrincipal(username="admin@example.com", organisation_id=ORG_ID, account_id=_ADMIN_ID, org_role="admin")

    async def _plan(*_args: Any, **_kwargs: Any) -> Any:
        return config["plan"]

    overrides: dict[Any, Any] = {
        get_settings: lambda: config["settings"],
        get_db_session: database.session,
        audit_session: database.session,
        _get_engine: lambda: None,
        get_plan_context: _team_plan,
        get_scim_plan_context: _team_plan,
        get_current_tenant_user: lambda: principal,
        get_current_tenant_user_or_api_key: lambda: principal,
    }
    previous = {key: app.dependency_overrides.get(key) for key in overrides}
    app.dependency_overrides.update(overrides)
    try:
        with (
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()),
            patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
            patch("farna.core.scim_managed.resolve_plan_context", new=_plan),
            patch("farna.api.routes.teams.get_settings", new=lambda: config["settings"]),
            patch("farna.api.routes.admin.count_owned_resources", new=AsyncMock(return_value={})),
            patch("farna.auth.scim_auth.override_or", new=lambda _name, value: value),
        ):
            yield TestClient(app)
    finally:
        for key, value in previous.items():
            if value is None:
                app.dependency_overrides.pop(key, None)
            else:
                app.dependency_overrides[key] = value


def _refused(response: Any, detail: str) -> None:
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == detail


# ── Users ─────────────────────────────────────────────────────────────


def test_a_managed_user_cannot_be_deactivated_by_hand(client: TestClient, database: _Database) -> None:
    database.manage()

    _refused(client.put(_USER_URL, json={"is_active": False}), SCIM_MANAGED_USER_DETAIL)
    _refused(client.post(f"{_USER_URL}/deactivate"), SCIM_MANAGED_USER_DETAIL)

    assert database.member().deactivated_at is None


def test_a_managed_user_the_provider_deactivated_cannot_be_reactivated_by_hand(client: TestClient, database: _Database) -> None:
    database.manage()
    database.deactivate_member()

    _refused(client.put(_USER_URL, json={"is_active": True}), SCIM_MANAGED_USER_DETAIL)
    _refused(client.post(f"{_USER_URL}/reactivate"), SCIM_MANAGED_USER_DETAIL)
    _refused(client.post("/api/v1/admin/users/invite", json={"email": "member@example.com", "display_name": "M", "org_role": "runner"}), SCIM_MANAGED_USER_DETAIL)

    assert database.member().deactivated_at is not None


def test_the_org_role_of_a_managed_user_stays_editable(client: TestClient, database: _Database) -> None:
    database.manage()

    response = client.put(_USER_URL, json={"org_role": "operator", "is_active": True})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is True
    assert database.member().role == "operator"


def test_the_user_list_flags_managed_users(client: TestClient, database: _Database) -> None:
    database.manage()

    response = client.get("/api/v1/admin/users")

    assert response.status_code == 200, response.text
    assert {item["id"]: item["scim_managed"] for item in response.json()["items"]} == {str(_ADMIN_ID): False, str(_MEMBER_ID): True}


@pytest.mark.parametrize(
    ("settings_overrides", "plan"),
    [
        ({"scim_enabled": False}, None),
        ({"scim_token": ""}, None),
        ({"scim_default_org_id": str(_OTHER_ORG_ID)}, None),
        ({"scim_default_org_id": "not-a-uuid"}, None),
        ({}, CommunityTier()),
    ],
    ids=["disabled", "token-removed", "another-org", "bad-org-id", "plan-without-scim"],
)
def test_the_lock_lifts_when_scim_is_not_operating(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
    settings_overrides: dict[str, object],
    plan: Any,
) -> None:
    database.manage()
    database.deactivate_member()
    config["settings"] = _settings(**settings_overrides)
    if plan is not None:
        config["plan"] = plan

    listed = client.get("/api/v1/admin/users", params={"include_deactivated": True})
    response = client.post(f"{_USER_URL}/reactivate")

    assert [item["scim_managed"] for item in listed.json()["items"]] == [False, False]
    assert response.status_code == 200, response.text
    assert database.member().deactivated_at is None
    assert database.member().scim_managed is True


def test_a_system_admin_is_never_locked(client: TestClient, database: _Database) -> None:
    database.manage()
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(is_system_admin=True))

    response = client.get("/api/v1/admin/users")

    assert not any(item["scim_managed"] for item in response.json()["items"])


def _system_admin() -> Any:
    return MagicMock(account_id=_ADMIN_ID, organisation_id=ORG_ID)


@pytest.mark.parametrize("route", [admin_orgs.admin_delete_org_member, admin_orgs.admin_restore_org_member], ids=["remove", "restore"])
def test_the_system_admin_member_routes_refuse_a_managed_member(database: _Database, config: dict[str, Any], route: Any) -> None:
    database.manage()
    if route is admin_orgs.admin_restore_org_member:
        database.deactivate_member()
    before = database.member().deactivated_at
    other_admin = MagicMock(account_id=uuid.uuid4())

    async def _call() -> None:
        async with database.maker() as session:
            await route(ORG_ID, _MEMBER_ID, other_admin, session=session, settings=config["settings"])

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_call())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_USER_DETAIL
    assert database.member().deactivated_at == before


def test_the_system_admin_member_list_and_role_change_flag_a_managed_member(database: _Database, config: dict[str, Any]) -> None:
    database.manage()

    async def _call() -> tuple[Any, Any]:
        async with database.maker() as session:
            listed = await admin_orgs.admin_list_org_members(ORG_ID, _system_admin(), session=session, page=1, page_size=20, settings=config["settings"])
        async with database.maker() as session:
            request = admin_orgs.UpdateOrgMemberRoleRequest(role="operator")
            changed = await admin_orgs.admin_update_org_member(ORG_ID, _MEMBER_ID, request, _system_admin(), session=session, settings=config["settings"])
        return listed, changed

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        listed, changed = asyncio.run(_call())

    assert sorted(item.scim_managed for item in listed.items) == [False, True]
    assert changed.scim_managed is True
    assert changed.role == "operator"


# ── Teams ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("PATCH", _TEAM_URL, {"name": "Renamed"}),
        ("DELETE", _TEAM_URL, None),
        ("POST", f"{_TEAM_URL}/members", {"user_id": str(_ADMIN_ID), "role": "viewer"}),
        ("DELETE", f"{_TEAM_URL}/members/{_MEMBERSHIP_ID}", None),
        ("PUT", _ADMIN_TEAM_URL, {"name": "Renamed"}),
        ("DELETE", _ADMIN_TEAM_URL, None),
    ],
    ids=["rename", "delete", "add-member", "remove-member", "admin-rename", "admin-delete"],
)
def test_a_managed_team_cannot_be_changed_by_hand(
    client: TestClient,
    database: _Database,
    method: str,
    url: str,
    body: dict[str, str] | None,
) -> None:
    database.manage()

    _refused(client.request(method, url, json=body), SCIM_MANAGED_TEAM_DETAIL)

    team = database.team()
    assert team.name == "Platform"
    assert team.deleted_at is None
    assert database.scalar(select(func.count()).select_from(TeamMembership)) == 1


def test_a_managed_team_description_stays_editable(client: TestClient, database: _Database) -> None:
    database.manage()

    response = client.patch(_TEAM_URL, json={"name": "Platform", "description": "Owns CI"})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is True
    assert database.team().description == "Owns CI"


def test_a_managed_team_description_stays_editable_via_the_admin_route(client: TestClient, database: _Database) -> None:
    database.manage()

    response = client.put(_ADMIN_TEAM_URL, json={"description": "Owns CI"})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is True
    assert database.team().description == "Owns CI"


def test_a_failed_admin_team_audit_append_still_returns_the_updated_team(
    client: TestClient,
    database: _Database,
) -> None:
    database.manage()

    with patch("farna.api.routes.admin.append_audit_event", new=AsyncMock(side_effect=SQLAlchemyError("audit down"))):
        response = client.put(_ADMIN_TEAM_URL, json={"description": "Owns CI"})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is True
    assert database.team().description == "Owns CI"


def test_a_failed_team_audit_append_still_returns_the_updated_team(
    client: TestClient,
    database: _Database,
) -> None:
    database.manage()

    with patch("farna.core.audit_logger.append_audit_event", new=AsyncMock(side_effect=SQLAlchemyError("audit down"))):
        response = client.patch(_TEAM_URL, json={"description": "Owns CI"})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is True
    assert database.team().description == "Owns CI"


def test_team_reads_flag_managed_teams(client: TestClient, database: _Database) -> None:
    database.manage()

    one = client.get(_TEAM_URL)
    listed = client.get("/api/v1/teams")
    admin_listed = client.get("/api/v1/admin/teams")

    assert one.json()["scim_managed"] is True
    assert [item["scim_managed"] for item in listed.json()["items"]] == [True]
    assert [item["scim_managed"] for item in admin_listed.json()["items"]] == [True]


def test_an_unmanaged_team_is_editable(client: TestClient, database: _Database) -> None:
    response = client.patch(_TEAM_URL, json={"name": "Renamed"})

    assert response.status_code == 200, response.text
    assert response.json()["scim_managed"] is False


# ── SCIM writes set the marker ───────────────────────────────────────


def _patch_body(path: str, value: object, op: str = "replace") -> dict[str, object]:
    return {"schemas": [_PATCH_SCHEMA], "Operations": [{"op": op, "path": path, "value": value}]}


def test_a_scim_rename_of_a_hand_made_user_marks_it(client: TestClient, database: _Database) -> None:
    response = client.patch(f"/scim/v2/Users/{_MEMBER_ID}", json=_patch_body("userName", "renamed@example.com"), headers=AUTH_HEADERS)

    assert response.status_code == 200, response.text
    assert database.member().scim_managed is True


def test_a_scim_members_patch_of_a_hand_made_team_marks_it(client: TestClient, database: _Database) -> None:
    body = _patch_body("members", [{"value": str(_ADMIN_ID)}], op="add")

    response = client.patch(f"/scim/v2/Groups/{_TEAM_ID}", json=body, headers=AUTH_HEADERS)

    assert response.status_code == 200, response.text
    assert database.team().scim_managed is True


def test_scim_created_users_and_groups_are_marked(client: TestClient, database: _Database) -> None:
    user = client.post(
        "/scim/v2/Users",
        json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "new@example.com"},
        headers=AUTH_HEADERS,
    )
    group = client.post(
        "/scim/v2/Groups",
        json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"], "displayName": "Pushed"},
        headers=AUTH_HEADERS,
    )

    assert user.status_code == 201, user.text
    assert group.status_code == 201, group.text
    assert database.scalar(select(OrgMembership.scim_managed).where(OrgMembership.account_id == uuid.UUID(user.json()["id"]))) is True
    assert database.scalar(select(Team.scim_managed).where(Team.id == uuid.UUID(group.json()["id"]))) is True


# ── Sign-in and invitation paths ─────────────────────────────────────


def _locked_environment(config: dict[str, Any]) -> Any:
    return patch.multiple("farna.core.scim_managed", resolve_plan_context=AsyncMock(return_value=config["plan"]))


def test_sso_sign_in_does_not_reactivate_a_deactivated_managed_user(database: _Database, config: dict[str, Any]) -> None:
    database.manage()
    database.deactivate_member()

    async def _sign_in(session: AsyncSession) -> None:
        account = await session.get(Account, _MEMBER_ID)
        with patch.object(sso, "_upsert_sso_identity", new=AsyncMock(return_value=account)):
            await sso._provision_membership(session, config["settings"], "member@example.com", "M", MagicMock(), ORG_ID)

    with _locked_environment(config), pytest.raises(sso.SsoScimManagedDeniedError):
        database.run(_sign_in)

    assert database.member().deactivated_at is not None


def test_an_invitation_does_not_reactivate_a_deactivated_managed_user(database: _Database, config: dict[str, Any]) -> None:
    database.manage()
    database.deactivate_member()
    invitation = MagicMock(organisation_id=ORG_ID, org_role="admin")

    async def _accept(session: AsyncSession) -> None:
        account = await session.get(Account, _MEMBER_ID)
        await _ensure_invite_membership(session, account, invitation, None, "127.0.0.1")

    with (
        _locked_environment(config),
        patch("farna.api.routes.auth.get_settings", new=lambda: config["settings"]),
        pytest.raises(HTTPException) as refused,
    ):
        database.run(_accept)

    assert refused.value.status_code == 400
    assert database.member().deactivated_at is not None


@pytest.mark.parametrize(("enabled", "expected"), [(True, 1), (False, 2)], ids=["scim-on", "scim-off"])
def test_sso_group_mappings_do_not_add_members_to_a_managed_team(
    database: _Database,
    config: dict[str, Any],
    enabled: bool,
    expected: int,
) -> None:
    database.manage()
    config["settings"] = _settings(scim_enabled=enabled)

    async def _map(session: AsyncSession) -> None:
        account = await session.get(Account, _ADMIN_ID)
        await sso.apply_group_mappings(session, account, ORG_ID, ["eng"], [{"idp_group": "eng", "team_id": str(_TEAM_ID)}])

    with _locked_environment(config), patch.object(sso, "get_settings", new=lambda: config["settings"]):
        database.run(_map)

    assert database.scalar(select(func.count()).select_from(TeamMembership)) == expected


def test_enforcement_requires_the_scim_target_organisation(database: _Database) -> None:
    enforced = database.run(lambda session: scim_enforced_for_org(session, _settings(), _OTHER_ORG_ID))

    assert enforced is False


# ── Membership removal of a SCIM-managed team member ──────────────────


def test_a_member_of_a_managed_team_cannot_be_deactivated_by_hand(client: TestClient, database: _Database) -> None:
    database.mark_team_managed()

    _refused(client.post(f"{_USER_URL}/deactivate"), SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL)

    assert database.member().deactivated_at is None
    assert database.scalar(select(func.count()).select_from(TeamMembership)) == 1


def test_the_system_admin_member_removal_refuses_a_managed_team_member(database: _Database, config: dict[str, Any]) -> None:
    database.mark_team_managed()
    other_admin = MagicMock(account_id=uuid.uuid4())

    async def _call() -> None:
        async with database.maker() as session:
            await admin_orgs.admin_delete_org_member(ORG_ID, _MEMBER_ID, other_admin, session=session, settings=config["settings"])

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_call())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    assert database.member().deactivated_at is None
    assert database.scalar(select(func.count()).select_from(TeamMembership)) == 1


def test_decommissioning_a_service_account_preserves_managed_team_memberships(client: TestClient, database: _Database) -> None:
    async def _seed_service() -> None:
        async with database.maker() as session, session.begin():
            session.add(Account(id=_SERVICE_ID, email=None, display_name="ci-bot", kind="service", auth_provider="local", preferences={}, active=True, is_system_admin=False, is_break_glass=False))
            session.add(OrgMembership(organisation_id=ORG_ID, account_id=_SERVICE_ID, role="runner"))
            session.add(Team(id=_OTHER_TEAM_ID, organisation_id=ORG_ID, name="Unmanaged", account_id=_ADMIN_ID))
            session.add(TeamMembership(organisation_id=ORG_ID, team_id=_TEAM_ID, account_id=_SERVICE_ID, role="viewer"))
            session.add(TeamMembership(organisation_id=ORG_ID, team_id=_OTHER_TEAM_ID, account_id=_SERVICE_ID, role="viewer"))
            session.add(
                OrgApiKey(
                    id=_KEY_ID,
                    organisation_id=ORG_ID,
                    account_id=_SERVICE_ID,
                    name="ci-key",
                    lookup_prefix="abc12345",
                    hashed_secret="h" * 64,
                    role="runner",
                    scope="org",
                    expires_at=datetime(2027, 1, 1, tzinfo=UTC),
                )
            )

    asyncio.run(_seed_service())
    database.execute(update(Team).where(Team.id == _TEAM_ID).values(scim_managed=True))
    audit = AsyncMock()

    with patch("farna.api.routes.service_accounts.append_audit_event_isolated", new=audit):
        response = client.post(f"/api/v1/service-accounts/{_SERVICE_ID}/decommission")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revoked_keys"] == 1
    assert body["team_memberships_removed"] == 1
    service = database.account(_SERVICE_ID)
    assert service is not None
    assert service.decommissioned_at is not None
    remaining = database.scalar(select(TeamMembership.team_id).where(TeamMembership.account_id == _SERVICE_ID))
    assert remaining == _TEAM_ID
    key = database.scalar(select(OrgApiKey).where(OrgApiKey.id == _KEY_ID))
    assert key.revoked_at is not None
    payload = audit.await_args.kwargs["payload"]
    assert payload["team_memberships_removed"] == 1
    assert payload["team_memberships_preserved_scim_managed"] == 1


# ── Password reset and account adoption ──────────────────────────────


def test_password_reset_refuses_a_scim_managed_user(client: TestClient, database: _Database) -> None:
    database.manage()
    old_hash = "$2b$12$existing"
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(password_hash=old_hash))

    _refused(client.post(f"{_USER_URL}/reset-password"), SCIM_MANAGED_USER_DETAIL)

    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash == old_hash
    assert account.must_change_password is False


def test_password_reset_still_works_for_an_unmanaged_user(client: TestClient, database: _Database) -> None:
    with patch("farna.api.routes.admin.append_audit_event", new=AsyncMock()):
        response = client.post(f"{_USER_URL}/reset-password")

    assert response.status_code == 200, response.text
    assert response.json()["temporary_password"]
    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash
    assert account.must_change_password is True


def _system_admin_principal() -> TenantPrincipal:
    return TenantPrincipal(
        username="root@example.com",
        organisation_id=_OTHER_ORG_ID,
        account_id=uuid.uuid4(),
        org_role="admin",
        is_system_admin=True,
    )


def test_adopting_a_scim_managed_user_from_another_org_is_refused(database: _Database, config: dict[str, Any]) -> None:
    database.manage()

    async def _create() -> Any:
        async with database.maker() as session:
            request = admin_routes.CreateUserRequest(email="member@example.com", display_name="Member", password=_STRONG_PASSWORD, org_role="viewer")
            return await admin_routes.admin_create_user(request, _system_admin_principal(), session, config["settings"])

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.api.routes.admin.append_audit_event", new=AsyncMock()),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_create())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_USER_DETAIL
    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash is None
    assert database.scalar(select(func.count()).select_from(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID)) == 1


def test_adopting_a_passwordless_unmanaged_account_still_works(database: _Database, config: dict[str, Any]) -> None:
    async def _create() -> Any:
        async with database.maker() as session:
            request = admin_routes.CreateUserRequest(email="admin@example.com", display_name="Admin", password=_STRONG_PASSWORD, org_role="viewer")
            return await admin_routes.admin_create_user(request, _system_admin_principal(), session, config["settings"])

    with patch("farna.api.routes.admin.append_audit_event", new=AsyncMock()):
        created = asyncio.run(_create())

    assert created.email == "admin@example.com"
    account = database.account(_ADMIN_ID)
    assert account is not None
    assert account.password_hash is not None
    membership = database.scalar(select(OrgMembership).where(OrgMembership.account_id == _ADMIN_ID, OrgMembership.organisation_id == _OTHER_ORG_ID))
    assert membership is not None


def test_org_user_adoption_refuses_a_scim_managed_user(database: _Database, config: dict[str, Any]) -> None:
    database.manage()

    async def _create() -> Any:
        async with database.maker() as session:
            request = admin_orgs.CreateOrgUserRequest(email="member@example.com", display_name="Member", password=_STRONG_PASSWORD, org_role="viewer")
            return await admin_orgs.admin_create_org_user(_OTHER_ORG_ID, request, MagicMock(), session=session, settings=config["settings"])

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_create())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_USER_DETAIL
    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash is None
    assert database.scalar(select(func.count()).select_from(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID)) == 1


def test_org_user_creation_and_adoption_still_work(database: _Database, config: dict[str, Any]) -> None:
    async def _create(request: Any) -> Any:
        async with database.maker() as session:
            return await admin_orgs.admin_create_org_user(_OTHER_ORG_ID, request, MagicMock(), session=session, settings=config["settings"])

    fresh = asyncio.run(_create(admin_orgs.CreateOrgUserRequest(email="fresh@example.com", display_name="Fresh", password=_STRONG_PASSWORD, org_role="viewer")))
    adopted = asyncio.run(_create(admin_orgs.CreateOrgUserRequest(email="admin@example.com", display_name="Admin", password=_STRONG_PASSWORD, org_role="viewer")))

    assert fresh.email == "fresh@example.com"
    assert adopted.email == "admin@example.com"
    account = database.account(_ADMIN_ID)
    assert account is not None
    assert account.password_hash is not None
    membership = database.scalar(select(OrgMembership).where(OrgMembership.account_id == _ADMIN_ID, OrgMembership.organisation_id == _OTHER_ORG_ID))
    assert membership is not None


def test_a_scim_managed_account_is_locked_only_where_scim_is_enforced(database: _Database) -> None:
    database.manage()
    account = database.account(_MEMBER_ID)

    with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
        locked = database.run(lambda session: account_is_scim_managed_anywhere(session, _settings(), account))
        unlocked = database.run(lambda session: account_is_scim_managed_anywhere(session, _settings(scim_enabled=False), account))

    assert locked is True
    assert unlocked is False


# ── Row locks for team mutations ─────────────────────────────────────


class _RecordingSession:
    def __init__(self, team: Any) -> None:
        self._team = team
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._team
        return result


def test_get_team_for_update_locks_and_refreshes_the_row() -> None:
    team = MagicMock()
    session = _RecordingSession(team)

    found = asyncio.run(get_team_for_update(session, _TEAM_ID))  # type: ignore[arg-type]
    missing_session = _RecordingSession(None)
    missing = asyncio.run(get_team_for_update(missing_session, _TEAM_ID))  # type: ignore[arg-type]

    assert found is team
    assert missing is None
    statement = session.statements[0]
    assert isinstance(statement, Select)
    assert statement._for_update_arg is not None
    assert statement.get_execution_options().get("populate_existing") is True


def test_a_scim_group_rename_takes_the_team_lock_before_updating() -> None:
    team = MagicMock(id=_TEAM_ID)
    session = AsyncMock()
    calls: list[str] = []

    async def _lock(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("lock")
        return team

    async def _update(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("update")
        return team

    with (
        patch("farna.db.crud.scim.get_team_for_update", new=_lock),
        patch("farna.db.crud.scim.update_team", new=_update),
    ):
        result = asyncio.run(scim_update_group(session, team, name="Renamed"))

    assert result is team
    assert calls == ["lock", "update"]


def test_scim_group_writes_return_missing_for_an_absent_team(database: _Database) -> None:
    ghost = uuid.uuid4()
    missing_team = Team(id=ghost, organisation_id=ORG_ID, name="Ghost", account_id=_ADMIN_ID)

    async def _try(session: AsyncSession) -> tuple[Any, Any, Any]:
        updated = await scim_update_group(session, missing_team, name="Renamed")
        marked = await scim_mark_group_managed(session, missing_team)
        deleted = await scim_delete_group_by_id(session, ghost)
        return updated, marked, deleted

    updated, marked, deleted = database.run(_try)

    assert updated is None
    assert marked is None
    assert deleted is False
