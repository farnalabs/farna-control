"""SCIM-managed users and teams cannot be changed by hand (FAR-3646).

Real SCIM routes, real admin and team routes and a real SQLite session.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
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
from farna.api.routes import auth as auth_routes
from farna.api.routes import scim as scim_routes
from farna.api.routes.auth import _ensure_invite_membership
from farna.auth import sso
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.audit_coverage import audit_session
from farna.core.feature_flags import CommunityTier, DbPlanContext, FeatureFlagRegistry
from farna.core.runtime_config.store import get_runtime_config_store
from farna.core.scim_managed import (
    SCIM_MANAGED_TEAM_DETAIL,
    SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL,
    SCIM_MANAGED_USER_DETAIL,
    _rls_org_scope,
    account_has_scim_locked_team_membership,
    account_is_scim_exempt,
    account_is_scim_managed_anywhere,
    accounts_scim_managed_anywhere,
    scim_enforced_for_org,
    scim_locked_team_ids_for_account,
)
from farna.db.crud.org_membership import get_membership_for_update, get_org_member, lock_memberships_for_account
from farna.db.crud.scim import scim_delete_group_by_id, scim_mark_group_managed, scim_update_group
from farna.db.crud.team import get_team_for_update
from farna.db.models.account import Account
from farna.db.models.api_key import OrgApiKey
from farna.db.models.base import Base
from farna.db.models.invitation import Invitation
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.models.system_config import SystemConfig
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
_CROSS_ORG_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a0")
_KEY_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a7")
_OAUTH_MINTER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a8")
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
    ScimOAuthClient.__table__,
    SystemConfig.__table__,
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


async def _add_oauth_client(database: _Database) -> None:
    async with database.maker() as session, session.begin():
        session.add(
            Account(
                id=_OAUTH_MINTER_ID,
                email="oauth-minter@example.com",
                display_name="OAuth Minter",
                kind="human",
                auth_provider="local",
                preferences={},
                active=True,
                must_change_password=False,
                is_system_admin=True,
                is_break_glass=False,
            )
        )
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_OAUTH_MINTER_ID, role="admin"))
        session.add(
            ScimOAuthClient(
                id=uuid.uuid4(),
                organisation_id=ORG_ID,
                client_id="oauth-client-1",
                client_secret_hash="0" * 64,
                name="IdP",
                generation=1,
                account_id=_OAUTH_MINTER_ID,
            )
        )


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
        self.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID, OrgMembership.organisation_id == ORG_ID).values(scim_managed=True))
        self.execute(update(Team).values(scim_managed=True))

    def mark_team_managed(self) -> None:
        """Mark only the team as SCIM-written (the member is hand-made)."""
        self.execute(update(Team).values(scim_managed=True))

    def account(self, account_id: uuid.UUID) -> Account | None:
        return self.scalar(select(Account).where(Account.id == account_id))

    def deactivate_member(self) -> None:
        self.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID).values(deactivated_at=datetime.now(UTC)))

    def member(self, org_id: uuid.UUID = ORG_ID) -> OrgMembership:
        return self.scalar(select(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID, OrgMembership.organisation_id == org_id))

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
    assert response.json()["scim_managed_anywhere"] is True
    assert database.member().role == "operator"


def test_update_user_response_carries_scim_flags(client: TestClient, database: _Database) -> None:
    database.manage()

    unmarked = client.put(f"/api/v1/admin/users/{_ADMIN_ID}", json={"org_role": "admin"})

    assert unmarked.status_code == 200, unmarked.text
    assert unmarked.json()["scim_managed"] is False
    assert unmarked.json()["scim_managed_anywhere"] is False


def test_system_admin_response_carries_scim_flags(database: _Database, config: dict[str, Any]) -> None:
    database.manage()
    request = SimpleNamespace(state=SimpleNamespace())

    async def _call(user_id: uuid.UUID) -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_update_system_admin(
                user_id,
                admin_routes.SystemAdminUpdateRequest(is_system_admin=False),
                request,
                MagicMock(account_id=_ADMIN_ID),
                _org_admin(),
                session,
                config["settings"],
            )

    with (
        patch.object(admin_routes, "is_demo_account", new=AsyncMock(return_value=False)),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        managed = asyncio.run(_call(_MEMBER_ID))
        unmarked = asyncio.run(_call(_ADMIN_ID))

    assert managed.scim_managed is True
    assert managed.scim_managed_anywhere is True
    assert unmarked.scim_managed is False
    assert unmarked.scim_managed_anywhere is False


def test_deactivate_and_reactivate_responses_carry_scim_flags(database: _Database, config: dict[str, Any]) -> None:
    async def _deactivate() -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # test double implements the subset used
                settings=config["settings"],
            )

    async def _reactivate() -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_reactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=session,
                settings=config["settings"],
            )

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
    ):
        deactivated = asyncio.run(_deactivate())
        reactivated = asyncio.run(_reactivate())

    assert deactivated.scim_managed is False
    assert deactivated.scim_managed_anywhere is False
    assert reactivated.scim_managed is False
    assert reactivated.scim_managed_anywhere is False


def test_deactivate_and_reactivate_report_other_org_scim_management(database: _Database, config: dict[str, Any]) -> None:
    async def _add_other_org_membership() -> None:
        async with database.maker() as session, session.begin():
            session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_MEMBER_ID, role="runner", scim_managed=True))

    asyncio.run(_add_other_org_membership())
    config["settings"] = _settings(scim_default_org_id=str(_OTHER_ORG_ID))

    async def _deactivate() -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # test double implements the subset used
                settings=config["settings"],
            )

    async def _reactivate() -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_reactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=session,
                settings=config["settings"],
            )

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
    ):
        deactivated = asyncio.run(_deactivate())
        reactivated = asyncio.run(_reactivate())

    assert deactivated.scim_managed is False
    assert deactivated.scim_managed_anywhere is True
    assert reactivated.scim_managed is False
    assert reactivated.scim_managed_anywhere is True


def test_the_user_list_flags_managed_users(client: TestClient, database: _Database) -> None:
    database.manage()

    response = client.get("/api/v1/admin/users")

    assert response.status_code == 200, response.text
    assert {item["id"]: item["scim_managed"] for item in response.json()["items"]} == {str(_ADMIN_ID): False, str(_MEMBER_ID): True}
    assert {item["id"]: item["scim_managed_anywhere"] for item in response.json()["items"]} == {str(_ADMIN_ID): False, str(_MEMBER_ID): True}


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


def test_runtime_override_token_alone_enforces_scim_locks_and_flags(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
) -> None:
    database.manage()
    config["settings"] = _settings(scim_token="")
    store = get_runtime_config_store()
    store.set_override("FARNA_CONTROL_SCIM_TOKEN", "runtime-scim-token")
    try:
        _refused(client.put(_USER_URL, json={"is_active": False}), SCIM_MANAGED_USER_DETAIL)
        listed = client.get("/api/v1/admin/users")
    finally:
        store.clear_override("FARNA_CONTROL_SCIM_TOKEN")

    member_item = next(item for item in listed.json()["items"] if item["id"] == str(_MEMBER_ID))
    assert member_item["scim_managed"] is True
    assert member_item["scim_managed_anywhere"] is True
    assert database.member().deactivated_at is None


def test_empty_runtime_override_lifts_a_boot_token_lock(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
) -> None:
    database.manage()
    database.deactivate_member()
    config["settings"] = _settings(scim_token="boot-token")
    store = get_runtime_config_store()
    store.set_override("FARNA_CONTROL_SCIM_TOKEN", "")
    try:
        listed = client.get("/api/v1/admin/users", params={"include_deactivated": True})
        response = client.post(f"{_USER_URL}/reactivate")
    finally:
        store.clear_override("FARNA_CONTROL_SCIM_TOKEN")

    assert [item["scim_managed"] for item in listed.json()["items"]] == [False, False]
    assert response.status_code == 200, response.text
    assert database.member().deactivated_at is None


def test_oauth_only_install_enforces_scim_locks_and_flags(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_oauth_client(database))
    database.manage()
    config["settings"] = _settings(scim_token="")

    _refused(client.put(_USER_URL, json={"is_active": False}), SCIM_MANAGED_USER_DETAIL)
    listed = client.get("/api/v1/admin/users")
    by_id = {item["id"]: item for item in listed.json()["items"]}

    assert by_id[str(_MEMBER_ID)]["scim_managed"] is True
    assert by_id[str(_MEMBER_ID)]["scim_managed_anywhere"] is True
    assert database.member().deactivated_at is None


@pytest.mark.parametrize("change", ["revoked", "demoted"], ids=["revoked-client", "minter-unauthorised"])
def test_oauth_only_lock_lifts_when_client_revoked_or_minter_unauthorised(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
    change: str,
) -> None:
    asyncio.run(_add_oauth_client(database))
    database.manage()
    config["settings"] = _settings(scim_token="")
    if change == "revoked":
        database.execute(update(ScimOAuthClient).values(revoked_at=datetime.now(UTC)))
    else:
        database.execute(update(Account).where(Account.id == _OAUTH_MINTER_ID).values(is_system_admin=False))
    database.deactivate_member()

    listed = client.get("/api/v1/admin/users", params={"include_deactivated": True})
    response = client.post(f"{_USER_URL}/reactivate")
    member_item = next(item for item in listed.json()["items"] if item["id"] == str(_MEMBER_ID))

    assert member_item["scim_managed"] is False
    assert member_item["scim_managed_anywhere"] is False
    assert response.status_code == 200, response.text
    assert database.member().deactivated_at is None
    assert database.member().scim_managed is True


def test_accounts_scim_managed_anywhere_batches_target_org_and_restores_rls(database: _Database) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID, OrgMembership.organisation_id == _OTHER_ORG_ID).values(scim_managed=True))

    async def _check(session: AsyncSession) -> tuple[set[uuid.UUID], Any]:
        result = await accounts_scim_managed_anywhere(
            session,
            _settings(scim_default_org_id=str(_OTHER_ORG_ID)),
            {_ADMIN_ID, _MEMBER_ID},
        )
        return result, session.info.get("org_id")

    with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
        result, rls_org_after = database.run(_check)

    assert result == {_MEMBER_ID}
    assert rls_org_after is None


def test_accounts_scim_managed_anywhere_returns_empty_when_scim_disabled(database: _Database) -> None:
    async def _check(session: AsyncSession) -> set[uuid.UUID]:
        return await accounts_scim_managed_anywhere(session, _settings(scim_enabled=False), {_MEMBER_ID})

    assert not database.run(_check)


def test_accounts_scim_managed_anywhere_returns_empty_for_empty_input() -> None:
    session = MagicMock()
    session.execute = AsyncMock()

    result = asyncio.run(accounts_scim_managed_anywhere(session, _settings(), set()))

    assert not result
    session.execute.assert_not_called()


def test_rls_org_scope_clears_through_the_rls_helper_when_no_prior_scope() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            pass

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=None)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
    ):
        asyncio.run(_scope())

    set_org.assert_awaited_once_with(session, ORG_ID)
    clear_org.assert_awaited_once_with(session)


def test_rls_org_scope_restores_prior_org_without_clearing() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            pass

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=_OTHER_ORG_ID)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
    ):
        asyncio.run(_scope())

    assert [call.args for call in set_org.await_args_list] == [(session, ORG_ID), (session, _OTHER_ORG_ID)]
    clear_org.assert_not_awaited()


def test_rls_org_scope_is_a_noop_when_the_scope_already_matches() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            pass

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=ORG_ID)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
    ):
        asyncio.run(_scope())

    set_org.assert_not_awaited()
    clear_org.assert_not_awaited()


def test_rls_org_scope_keeps_the_primary_error_when_restore_also_fails() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock(side_effect=RuntimeError("restore failed"))

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            raise ValueError("primary failure")

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=None)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
        pytest.raises(ValueError, match="primary failure"),
    ):
        asyncio.run(_scope())

    clear_org.assert_awaited_once_with(session)


def test_rls_org_scope_propagates_a_restore_failure_when_the_block_succeeds() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock(side_effect=RuntimeError("restore failed"))

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            pass

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=None)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
        pytest.raises(RuntimeError, match="restore failed"),
    ):
        asyncio.run(_scope())

    clear_org.assert_awaited_once_with(session)


def test_rls_org_scope_clears_and_reraises_when_the_block_fails_without_a_prior_scope() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            raise ValueError("primary failure")

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=None)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
        pytest.raises(ValueError, match="primary failure"),
    ):
        asyncio.run(_scope())

    assert [call.args for call in set_org.await_args_list] == [(session, ORG_ID)]
    clear_org.assert_awaited_once_with(session)


def test_rls_org_scope_restores_prior_org_and_reraises_when_the_block_fails() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock()
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            raise ValueError("primary failure")

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=_OTHER_ORG_ID)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
        pytest.raises(ValueError, match="primary failure"),
    ):
        asyncio.run(_scope())

    assert [call.args for call in set_org.await_args_list] == [(session, ORG_ID), (session, _OTHER_ORG_ID)]
    clear_org.assert_not_awaited()


def test_rls_org_scope_keeps_the_primary_error_when_restoring_a_prior_org_fails() -> None:
    session = SimpleNamespace(info={})
    set_org = AsyncMock(side_effect=[None, RuntimeError("restore failed")])
    clear_org = AsyncMock()

    async def _scope() -> None:
        async with _rls_org_scope(session, ORG_ID):  # type: ignore[arg-type]  # test double implements the subset used
            raise ValueError("primary failure")

    with (
        patch("farna.core.scim_managed.read_rls_org", new=AsyncMock(return_value=_OTHER_ORG_ID)),
        patch("farna.core.scim_managed.set_rls_org", new=set_org),
        patch("farna.core.scim_managed.clear_rls_org", new=clear_org),
        pytest.raises(ValueError, match="primary failure"),
    ):
        asyncio.run(_scope())

    assert [call.args for call in set_org.await_args_list] == [(session, ORG_ID), (session, _OTHER_ORG_ID)]
    clear_org.assert_not_awaited()


def test_user_list_reports_other_org_managed_account(
    client: TestClient,
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.execute(update(OrgMembership).where(OrgMembership.account_id == _MEMBER_ID, OrgMembership.organisation_id == _OTHER_ORG_ID).values(scim_managed=True))
    config["settings"] = _settings(scim_default_org_id=str(_OTHER_ORG_ID))

    listed = client.get("/api/v1/admin/users")
    member_item = next(item for item in listed.json()["items"] if item["id"] == str(_MEMBER_ID))

    assert member_item["scim_managed"] is False
    assert member_item["scim_managed_anywhere"] is True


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
        await sso.apply_group_mappings(
            session,
            account,
            ORG_ID,
            ["eng"],
            [{"idp_group": "eng", "team_id": str(_TEAM_ID)}],
            settings=config["settings"],
        )

    with _locked_environment(config):
        database.run(_map)

    assert database.scalar(select(func.count()).select_from(TeamMembership)) == expected


def test_enforcement_requires_the_scim_target_organisation(database: _Database) -> None:
    enforced = database.run(lambda session: scim_enforced_for_org(session, _settings(), _OTHER_ORG_ID))

    assert enforced is False


# ── Membership removal of a SCIM-managed team member ──────────────────


async def _add_unmanaged_team_membership(database: _Database) -> None:
    async with database.maker() as session, session.begin():
        session.add(Team(id=_OTHER_TEAM_ID, organisation_id=ORG_ID, name="Unmanaged", account_id=_ADMIN_ID))
        session.add(TeamMembership(id=uuid.uuid4(), organisation_id=ORG_ID, team_id=_OTHER_TEAM_ID, account_id=_MEMBER_ID, role="viewer"))


class _SQLiteDefinerSession:
    """Forward to a real SQLite session, replacing only the Postgres definer."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if str(statement) == "SELECT public.deactivate_break_glass(:caller, :target, false)" and params is not None:
            return await self._session.execute(update(OrgMembership).where(OrgMembership.account_id == params["target"]).values(deactivated_at=datetime.now(UTC)))
        if params is None:
            return await self._session.execute(statement)
        return await self._session.execute(statement, params)


def test_system_admin_deactivation_preserves_managed_team_memberships(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_unmanaged_team_membership(database))
    database.execute(update(Team).where(Team.id == _TEAM_ID).values(scim_managed=True))
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(is_system_admin=True))
    principal = TenantPrincipal(
        username="admin@example.com",
        organisation_id=ORG_ID,
        account_id=_ADMIN_ID,
        org_role="admin",
        is_system_admin=True,
    )

    async def _deactivate() -> Any:
        async with database.maker() as session:
            return await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                principal,
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # test double implements the subset used
                settings=config["settings"],
            )

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
    ):
        result = asyncio.run(_deactivate())

    assert result.id == str(_MEMBER_ID)
    assert database.member().deactivated_at is not None
    assert database.scalar(select(func.count()).select_from(TeamMembership).where(TeamMembership.account_id == _MEMBER_ID)) == 1
    assert database.scalar(select(TeamMembership.team_id).where(TeamMembership.account_id == _MEMBER_ID)) == _TEAM_ID


def test_system_admin_member_removal_preserves_managed_team_memberships(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_unmanaged_team_membership(database))
    database.execute(update(Team).where(Team.id == _TEAM_ID).values(scim_managed=True))
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(is_system_admin=True))

    async def _remove() -> None:
        async with database.maker() as session:
            await admin_orgs.admin_delete_org_member(
                ORG_ID,
                _MEMBER_ID,
                MagicMock(account_id=_ADMIN_ID),
                session=session,
                settings=config["settings"],
            )

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_remove())

    assert database.member().deactivated_at is not None
    assert database.scalar(select(func.count()).select_from(TeamMembership).where(TeamMembership.account_id == _MEMBER_ID)) == 1
    assert database.scalar(select(TeamMembership.team_id).where(TeamMembership.account_id == _MEMBER_ID)) == _TEAM_ID


def test_a_member_of_a_managed_team_cannot_be_deactivated_by_hand(client: TestClient, database: _Database) -> None:
    database.mark_team_managed()

    _refused(client.post(f"{_USER_URL}/deactivate"), SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL)
    _refused(client.put(_USER_URL, json={"is_active": False}), SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL)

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


def test_reset_password_foreign_account_404_before_any_membership_lock(
    database: _Database,
    config: dict[str, Any],
) -> None:
    foreign_id = uuid.UUID("00000000-0000-0000-0000-0000000000c9")

    async def _seed_foreign() -> None:
        async with database.maker() as session, session.begin():
            session.add(
                Account(
                    id=foreign_id,
                    email="foreign@example.com",
                    display_name="Foreign",
                    kind="human",
                    auth_provider="local",
                    preferences={},
                    active=True,
                    must_change_password=False,
                    is_system_admin=False,
                    is_break_glass=False,
                )
            )
            session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=foreign_id, role="admin"))

    asyncio.run(_seed_foreign())
    anywhere = AsyncMock(return_value=True)
    lock = AsyncMock(return_value=[])

    async def _reset() -> None:
        async with database.maker() as session:
            await admin_routes.admin_reset_password(foreign_id, _org_admin(), session=session, settings=config["settings"])

    with (
        patch.object(admin_routes, "account_is_scim_managed_anywhere", new=anywhere),
        patch.object(admin_routes, "lock_memberships_for_account", new=lock),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_reset())

    assert refused.value.status_code == 404
    assert refused.value.detail == admin_routes._MSG_USER_NOT_FOUND_IN_ORGANISATION
    anywhere.assert_not_awaited()
    lock.assert_not_awaited()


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


# ── Cross-organisation locks on hand mutations ───────────────────────


def _org_admin(org_id: uuid.UUID = ORG_ID) -> TenantPrincipal:
    return TenantPrincipal(username="admin@example.com", organisation_id=org_id, account_id=_ADMIN_ID, org_role="admin")


def _other_org_admin() -> TenantPrincipal:
    return _org_admin(_OTHER_ORG_ID)


async def _add_other_org_memberships(database: _Database) -> None:
    async with database.maker() as session, session.begin():
        session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=_OTHER_ORG_ID, account_id=_MEMBER_ID, role="runner"))


async def _add_cross_org_team_membership(database: _Database) -> None:
    async with database.maker() as session, session.begin():
        session.add(Team(id=_CROSS_ORG_TEAM_ID, organisation_id=_OTHER_ORG_ID, name="Other Team", account_id=_ADMIN_ID))
        session.add(
            TeamMembership(
                id=uuid.uuid4(),
                organisation_id=_OTHER_ORG_ID,
                team_id=_CROSS_ORG_TEAM_ID,
                account_id=_MEMBER_ID,
                role="viewer",
            )
        )


def test_password_reset_of_a_user_managed_in_another_org_is_refused(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.manage()
    old_hash = "$2b$12$existing"
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(password_hash=old_hash))
    principal = _system_admin_principal()

    async def _reset() -> None:
        async with database.maker() as session:
            await admin_routes.admin_reset_password(_MEMBER_ID, principal, session=session, settings=config["settings"])

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_reset())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_USER_DETAIL
    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash == old_hash
    assert account.must_change_password is False


def test_deactivating_a_user_managed_in_another_admin_org_is_refused(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.manage()

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(_MEMBER_ID, _other_org_admin(), session=session, settings=config["settings"])

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_deactivate())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_USER_DETAIL
    assert database.member(ORG_ID).deactivated_at is None
    assert database.member(_OTHER_ORG_ID).deactivated_at is None


def test_deactivating_a_user_in_another_admin_orgs_managed_team_is_refused(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.mark_team_managed()

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(_MEMBER_ID, _other_org_admin(), session=session, settings=config["settings"])

    with (
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_deactivate())

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    assert database.member(ORG_ID).deactivated_at is None
    assert database.member(_OTHER_ORG_ID).deactivated_at is None
    assert database.scalar(select(func.count()).select_from(TeamMembership)) == 1


def test_cross_org_guard_restores_org_context_for_an_unmanaged_target(database: _Database, config: dict[str, Any]) -> None:
    async def _call() -> Any:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            await admin_routes._refuse_cross_org_scim_managed_deactivation(session, config["settings"], _org_admin(), _MEMBER_ID, account)
            return session.info.get("org_id")

    with patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())):
        context = asyncio.run(_call())

    assert context == ORG_ID


def _record_guarded_team_locks() -> tuple[list[uuid.UUID], Any]:
    locked_order: list[uuid.UUID] = []
    original_team = admin_routes.get_team_for_update

    async def _record_team(session: Any, team_id: uuid.UUID) -> Any:
        locked_order.append(team_id)
        return await original_team(session, team_id)

    return locked_order, _record_team


def test_cross_org_guard_locks_relevant_org_teams_ascending_and_skips_non_enforced_team(
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_other_org_memberships(database))
    asyncio.run(_add_cross_org_team_membership(database))
    database.execute(update(Team).where(Team.id == _CROSS_ORG_TEAM_ID).values(scim_managed=True))
    locked_order, record_team = _record_guarded_team_locks()

    async def _call() -> Any:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            await admin_routes._refuse_cross_org_scim_managed_deactivation(session, config["settings"], _other_org_admin(), _MEMBER_ID, account)
            return session.info.get("org_id")

    with (
        patch.object(admin_routes, "get_team_for_update", new=record_team),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        context = asyncio.run(_call())

    assert locked_order == [_CROSS_ORG_TEAM_ID, _TEAM_ID]
    assert context == _OTHER_ORG_ID


def test_cross_org_guard_locks_relevant_org_teams_before_refusing_enforced_team(
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_other_org_memberships(database))
    asyncio.run(_add_cross_org_team_membership(database))
    database.execute(update(Team).where(Team.id == _TEAM_ID).values(scim_managed=True))
    locked_order, record_team = _record_guarded_team_locks()

    async def _call() -> tuple[int, Any, Any]:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            with pytest.raises(HTTPException) as refused:
                await admin_routes._refuse_cross_org_scim_managed_deactivation(session, config["settings"], _other_org_admin(), _MEMBER_ID, account)
            return refused.value.status_code, refused.value.detail, session.info.get("org_id")

    with (
        patch.object(admin_routes, "get_team_for_update", new=record_team),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        status_code, detail, context = asyncio.run(_call())

    assert status_code == 409
    assert detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    assert locked_order == [_CROSS_ORG_TEAM_ID, _TEAM_ID]
    assert context == _OTHER_ORG_ID


def test_cross_org_guard_exempt_account_locks_relevant_teams_without_refusal(
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_other_org_memberships(database))
    asyncio.run(_add_cross_org_team_membership(database))
    database.execute(update(Team).where(Team.id == _TEAM_ID).values(scim_managed=True))
    database.execute(update(Account).where(Account.id == _MEMBER_ID).values(is_system_admin=True))
    locked_order, record_team = _record_guarded_team_locks()

    async def _call() -> Any:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            await admin_routes._refuse_cross_org_scim_managed_deactivation(session, config["settings"], _other_org_admin(), _MEMBER_ID, account)
            return session.info.get("org_id")

    with (
        patch.object(admin_routes, "get_team_for_update", new=record_team),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        context = asyncio.run(_call())

    assert locked_order == [_CROSS_ORG_TEAM_ID, _TEAM_ID]
    assert context == _OTHER_ORG_ID


def test_cross_org_deactivation_locks_relevant_teams_before_advisory(
    database: _Database,
    config: dict[str, Any],
) -> None:
    asyncio.run(_add_other_org_memberships(database))
    asyncio.run(_add_cross_org_team_membership(database))
    locked_order, record_team = _record_guarded_team_locks()
    order: list[Any] = []
    original_locks = admin_routes.acquire_last_admin_org_locks

    async def _record_advisory(session: Any, org_ids: list[uuid.UUID]) -> None:
        order.append(("advisory", tuple(sorted(locked_order))))
        await original_locks(session, org_ids)

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _other_org_admin(),
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # test double implements the subset used
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "get_team_for_update", new=record_team),
        patch.object(admin_routes, "acquire_last_admin_org_locks", new=_record_advisory),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_deactivate())

    assert locked_order == [_CROSS_ORG_TEAM_ID, _TEAM_ID]
    assert order == [("advisory", (_CROSS_ORG_TEAM_ID, _TEAM_ID))]
    assert database.member().deactivated_at is not None


def test_deactivation_loop_rechecks_locked_teams_sorted(config: dict[str, Any]) -> None:
    session = AsyncMock()
    account = MagicMock()
    team_low = _TEAM_ID
    team_high = _OTHER_TEAM_ID
    membership_low = MagicMock(team_id=team_low, id=uuid.uuid4())
    membership_high = MagicMock(team_id=team_high, id=uuid.uuid4())
    checked_order: list[uuid.UUID] = []

    async def _get_team(_model: Any, team_id: uuid.UUID) -> Any:
        checked_order.append(team_id)
        return SimpleNamespace(id=team_id)

    session.get = AsyncMock(side_effect=_get_team)

    async def _is_locked(_session: Any, _settings: Any, *, org_id: uuid.UUID, team: Any) -> bool:
        assert org_id == ORG_ID
        return team.id == team_high

    remove = AsyncMock()
    with (
        patch.object(admin_routes, "list_team_memberships_for_account", new=AsyncMock(return_value=[membership_high, membership_low])),
        patch.object(admin_routes, "team_is_scim_locked", new=_is_locked),
        patch.object(admin_routes, "remove_team_member", new=remove),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(
            admin_routes._deactivate_target_membership(
                session,
                _org_admin(),
                _MEMBER_ID,
                account,
                config["settings"],
                prelocked_team_ids={team_low, team_high},
            )
        )

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    assert checked_order == [team_low, team_high]
    remove.assert_awaited_once_with(session, membership_low.id)


def test_admin_member_removal_prelocks_teams_before_advisory_and_leaves_new_membership(
    database: _Database,
    config: dict[str, Any],
) -> None:
    async def _add_second_team() -> None:
        async with database.maker() as session, session.begin():
            session.add(Team(id=_OTHER_TEAM_ID, organisation_id=ORG_ID, name="Second", account_id=_ADMIN_ID))

    asyncio.run(_add_second_team())
    order: list[Any] = []
    original_guard = admin_orgs.assert_not_last_admin

    async def _record_lock(_session: Any, team_id: uuid.UUID) -> Any:
        order.append(("team-lock", team_id))
        return await get_team_for_update(_session, team_id)

    async def _guard_then_add_membership(session: Any, **kwargs: Any) -> None:
        order.append("advisory")
        await original_guard(session, **kwargs)
        session.add(
            TeamMembership(
                id=uuid.uuid4(),
                organisation_id=ORG_ID,
                team_id=_OTHER_TEAM_ID,
                account_id=_MEMBER_ID,
                role="viewer",
            )
        )
        await session.flush()

    async def _remove() -> None:
        async with database.maker() as session:
            await admin_orgs.admin_delete_org_member(
                ORG_ID,
                _MEMBER_ID,
                MagicMock(account_id=uuid.uuid4()),
                session=session,
                settings=config["settings"],
            )

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch.object(admin_orgs, "assert_not_last_admin", new=_guard_then_add_membership),
        patch("farna.core.scim_managed.get_team_for_update", new=_record_lock),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_remove())

    assert order == [("team-lock", _TEAM_ID), "advisory"]
    assert database.member().deactivated_at is not None

    async def _remaining_team_ids(session: AsyncSession) -> list[uuid.UUID]:
        rows = await session.execute(select(TeamMembership.team_id).where(TeamMembership.account_id == _MEMBER_ID))
        return list(rows.scalars())

    assert database.run(_remaining_team_ids) == [_OTHER_TEAM_ID]


def test_invitation_cannot_set_a_password_on_a_scim_managed_account(database: _Database, config: dict[str, Any]) -> None:
    database.manage()

    async def _invite() -> None:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            invitation = MagicMock(organisation_id=ORG_ID, email="member@example.com", display_name="Member", org_role="runner")
            await auth_routes._resolve_invite_account(session, invitation, account, _STRONG_PASSWORD, None, "127.0.0.1")

    with (
        _locked_environment(config),
        patch("farna.api.routes.auth.get_settings", new=lambda: config["settings"]),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_invite())

    assert refused.value.status_code == 400
    account = database.account(_MEMBER_ID)
    assert account is not None
    assert account.password_hash is None


def test_current_org_team_precheck_refuses_managed_team_membership() -> None:
    account = MagicMock(id=_MEMBER_ID, is_system_admin=False, is_break_glass=False)
    with (
        patch.object(admin_routes, "account_has_scim_locked_team_membership", new=AsyncMock(return_value=True)) as check,
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(admin_routes._refuse_scim_managed_team_membership(MagicMock(), _settings(), ORG_ID, account))

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    check.assert_awaited_once()


@pytest.mark.parametrize(("is_system_admin", "is_break_glass"), [(True, False), (False, True)], ids=["system-admin", "break-glass"])
def test_current_org_team_precheck_still_locks_teams_for_exempt_account(
    is_system_admin: bool,
    is_break_glass: bool,
) -> None:
    session = MagicMock()
    settings = _settings()
    account = MagicMock(id=_MEMBER_ID, is_system_admin=is_system_admin, is_break_glass=is_break_glass)
    with patch.object(admin_routes, "account_has_scim_locked_team_membership", new=AsyncMock(return_value=False)) as check:
        asyncio.run(admin_routes._refuse_scim_managed_team_membership(session, settings, ORG_ID, account))

    check.assert_awaited_once_with(session, settings, org_id=ORG_ID, account=account)


def test_current_org_team_lock_helper_refuses_scim_locked_ids() -> None:
    account = MagicMock()
    locks = AsyncMock(return_value=({_TEAM_ID}, {_TEAM_ID}))

    with (
        patch.object(admin_routes, "scim_team_locks_for_account", new=locks),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(admin_routes._lock_current_org_scim_teams(MagicMock(), _settings(), ORG_ID, account))

    assert refused.value.status_code == 409
    assert refused.value.detail == SCIM_MANAGED_TEAM_MEMBERSHIP_DETAIL
    locks.assert_awaited_once()


def test_admin_update_deactivation_locks_team_rows_before_last_admin_guard(database: _Database, config: dict[str, Any]) -> None:
    calls: list[str] = []

    async def _team_guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("team")

    async def _last_admin_guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("advisory")

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_update_user(
                _MEMBER_ID,
                admin_routes.UpdateUserRequest(is_active=False),
                _org_admin(),
                session,
                config["settings"],
            )

    with (
        patch.object(admin_routes, "_refuse_scim_managed_team_membership", new=_team_guard),
        patch.object(admin_routes, "assert_not_last_admin", new=_last_admin_guard),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_deactivate())

    assert calls == ["team", "advisory"]
    assert database.member().deactivated_at is not None


def test_scim_deactivation_locks_memberships_before_last_admin_guard(database: _Database) -> None:
    database.manage()
    calls: list[str] = []

    async def _lock(*_args: Any, **_kwargs: Any) -> list[Any]:
        calls.append("memberships")
        return []

    async def _last_admin_guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("advisory")

    async def _deactivate() -> Any:
        async with database.maker() as session, session.begin():
            return await scim_routes._deactivate_scim_user(session, ORG_ID, _MEMBER_ID)

    with (
        patch.object(scim_routes, "_resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
        patch.object(scim_routes, "lock_scim_target_memberships", new=_lock),
        patch.object(scim_routes, "assert_not_last_admin", new=_last_admin_guard),
        patch.object(scim_routes, "scim_deactivate_user", new=AsyncMock(return_value=database.account(_MEMBER_ID))),
    ):
        account = asyncio.run(_deactivate())

    assert account is not None
    assert calls == ["memberships", "advisory"]


def test_admin_deactivation_acquires_advisory_locks_before_guard_and_definer(
    database: _Database,
    config: dict[str, Any],
) -> None:
    calls: list[Any] = []

    async def _acquire(_session: Any, org_ids: list[uuid.UUID]) -> None:
        calls.append(("advisory_locks", tuple(org_ids)))

    async def _guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("guard")

    async def _deactivate(*_args: Any, **_kwargs: Any) -> str:
        calls.append("definer")
        return "runner"

    async def _run() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=session,
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "acquire_last_admin_org_locks", new=_acquire),
        patch.object(admin_routes, "assert_not_last_admin", new=_guard),
        patch.object(admin_routes, "_deactivate_target_membership", new=_deactivate),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        asyncio.run(_run())

    assert calls == [("advisory_locks", (ORG_ID,)), "guard", "definer"]


def test_admin_deactivation_prelocks_teams_before_advisory_and_leaves_new_membership(
    database: _Database,
    config: dict[str, Any],
) -> None:
    async def _add_second_team() -> None:
        async with database.maker() as session, session.begin():
            session.add(Team(id=_OTHER_TEAM_ID, organisation_id=ORG_ID, name="Second", account_id=_ADMIN_ID))

    asyncio.run(_add_second_team())
    order: list[Any] = []
    original_guard = admin_routes.acquire_last_admin_org_locks

    async def _record_team_lock(session: Any, team_id: uuid.UUID) -> Any:
        order.append(("team-lock", team_id))
        return await get_team_for_update(session, team_id)

    async def _advisory_then_add_membership(session: Any, org_ids: list[uuid.UUID]) -> None:
        order.append("advisory")
        session.add(
            TeamMembership(
                id=uuid.uuid4(),
                organisation_id=ORG_ID,
                team_id=_OTHER_TEAM_ID,
                account_id=_MEMBER_ID,
                role="viewer",
            )
        )
        await session.flush()
        await original_guard(session, org_ids)

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(
                _MEMBER_ID,
                _org_admin(),
                session=_SQLiteDefinerSession(session),  # type: ignore[arg-type]  # test double implements the subset used
                settings=config["settings"],
            )

    with (
        patch.object(admin_routes, "acquire_last_admin_org_locks", new=_advisory_then_add_membership),
        patch("farna.core.scim_managed.get_team_for_update", new=_record_team_lock),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        patch("farna.core.audit_logger.append_audit_event", new=AsyncMock()),
    ):
        asyncio.run(_deactivate())

    async def _remaining_team_ids(session: AsyncSession) -> list[uuid.UUID]:
        rows = await session.execute(select(TeamMembership.team_id).where(TeamMembership.account_id == _MEMBER_ID))
        return list(rows.scalars())

    assert order == [("team-lock", _TEAM_ID), "advisory"]
    assert database.run(_remaining_team_ids) == [_OTHER_TEAM_ID]


def test_scim_deactivation_acquires_advisory_locks_before_guard_and_definer(database: _Database) -> None:
    calls: list[Any] = []
    membership = MagicMock(organisation_id=ORG_ID, deactivated_at=None)

    async def _lock(*_args: Any, **_kwargs: Any) -> list[Any]:
        calls.append("memberships")
        return [membership]

    async def _acquire(_session: Any, org_ids: list[uuid.UUID]) -> None:
        calls.append(("advisory_locks", tuple(org_ids)))

    async def _guard(*_args: Any, **_kwargs: Any) -> None:
        calls.append("guard")

    async def _definer(*args: Any, **_kwargs: Any) -> Any:
        calls.append("definer")
        return await args[0].get(Account, _MEMBER_ID)

    async def _run() -> Any:
        async with database.maker() as session, session.begin():
            return await scim_routes._deactivate_scim_user(session, ORG_ID, _MEMBER_ID)

    with (
        patch.object(scim_routes, "_resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
        patch.object(scim_routes, "lock_scim_target_memberships", new=_lock),
        patch.object(scim_routes, "acquire_last_admin_org_locks", new=_acquire),
        patch.object(scim_routes, "assert_not_last_admin", new=_guard),
        patch.object(scim_routes, "scim_deactivate_user", new=_definer),
    ):
        asyncio.run(_run())

    assert calls == ["memberships", ("advisory_locks", (ORG_ID,)), "guard", "definer"]


@pytest.mark.parametrize(("is_system_admin", "is_break_glass"), [(True, False), (False, True)], ids=["system-admin", "break-glass"])
def test_privileged_accounts_are_exempt_from_team_membership_guard(is_system_admin: bool, is_break_glass: bool) -> None:
    result_rows = MagicMock()
    result_rows.scalars.return_value = [_TEAM_ID]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=result_rows)
    account = MagicMock(id=_MEMBER_ID, is_system_admin=is_system_admin, is_break_glass=is_break_glass)
    team = MagicMock(id=_TEAM_ID, scim_managed=True)

    with (
        patch("farna.core.scim_managed.get_team_for_update", new=AsyncMock(return_value=team)) as lock_team,
        patch("farna.core.scim_managed.scim_enforced_for_org", new=AsyncMock(return_value=True)),
    ):
        result = asyncio.run(account_has_scim_locked_team_membership(session, _settings(), org_id=ORG_ID, account=account))
        locked = asyncio.run(scim_locked_team_ids_for_account(session, _settings(), org_id=ORG_ID, account=account))

    assert result is False
    assert not locked
    assert account_is_scim_exempt(account) is True
    assert lock_team.await_count == 2
    for await_call in lock_team.await_args_list:
        assert await_call.args == (session, _TEAM_ID)


def test_admin_org_member_routes_take_the_membership_lock(database: _Database, config: dict[str, Any]) -> None:
    database.manage()
    lock_flags: list[bool | None] = []
    original = admin_orgs.get_org_member

    async def _record(*args: Any, **kwargs: Any) -> Any:
        lock_flags.append(kwargs.get("for_update"))
        return await original(*args, **kwargs)

    async def _call_both() -> list[int]:
        statuses: list[int] = []
        for route in (admin_orgs.admin_delete_org_member, admin_orgs.admin_restore_org_member):
            async with database.maker() as session:
                with pytest.raises(HTTPException) as refused:
                    await route(ORG_ID, _MEMBER_ID, MagicMock(account_id=uuid.uuid4()), session=session, settings=config["settings"])
            statuses.append(refused.value.status_code)
        return statuses

    with (
        patch.object(admin_orgs, "RESERVED_ORG_IDS", frozenset()),
        patch.object(admin_orgs, "get_org_member", new=_record),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
    ):
        statuses = asyncio.run(_call_both())

    assert statuses == [409, 409]
    assert lock_flags == [True, True]


def test_invitation_membership_lookup_takes_the_membership_lock(database: _Database) -> None:
    membership = MagicMock()
    membership.deactivated_at = None
    membership.role = "runner"

    async def _accept(session: AsyncSession) -> Any:
        account = await session.get(Account, _MEMBER_ID)
        invitation = MagicMock(organisation_id=ORG_ID, org_role="admin")
        with patch("farna.api.routes.auth.get_membership_by_account_and_org", new=AsyncMock(return_value=membership)) as lookup:
            await _ensure_invite_membership(session, account, invitation, None, "127.0.0.1")
        return lookup

    lookup = database.run(_accept)

    assert lookup.await_args.kwargs.get("for_update") is True


def test_sso_provisioning_membership_lookup_takes_the_membership_lock(database: _Database, config: dict[str, Any]) -> None:
    membership = MagicMock(role="runner", deactivated_at=None)

    async def _provision(session: AsyncSession) -> Any:
        account = await session.get(Account, _MEMBER_ID)
        with (
            patch.object(sso, "_upsert_sso_identity", new=AsyncMock(return_value=account)),
            patch.object(sso, "get_membership_by_account_and_org", new=AsyncMock(return_value=membership)) as lookup,
        ):
            await sso._provision_membership(session, config["settings"], "member@example.com", "M", MagicMock(), ORG_ID)
        return lookup

    lookup = database.run(_provision)

    assert lookup.await_args.kwargs.get("for_update") is True


def test_account_is_scim_managed_anywhere_locks_all_memberships(database: _Database) -> None:
    account = database.account(_MEMBER_ID)

    async def _check(session: AsyncSession) -> tuple[bool, Any]:
        with patch("farna.core.scim_managed.lock_memberships_for_account", new=AsyncMock(return_value=[])) as lock:
            result = await account_is_scim_managed_anywhere(session, _settings(), account)
        return result, lock.await_args.args[1]

    result, locked_account_id = database.run(_check)

    assert result is False
    assert locked_account_id == _MEMBER_ID


def test_deactivate_route_locks_memberships_before_current_membership(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.manage()
    calls: list[str] = []
    original_lock = admin_routes.lock_memberships_for_account
    original_current = admin_routes.get_membership_for_update

    async def _record_lock(*args: Any, **kwargs: Any) -> Any:
        calls.append("memberships")
        return await original_lock(*args, **kwargs)

    async def _record_current(*args: Any, **kwargs: Any) -> Any:
        calls.append("current")
        return await original_current(*args, **kwargs)

    async def _deactivate() -> None:
        async with database.maker() as session:
            await admin_routes.admin_deactivate_user(_MEMBER_ID, _other_org_admin(), session=session, settings=config["settings"])

    with (
        patch.object(admin_routes, "lock_memberships_for_account", new=_record_lock),
        patch.object(admin_routes, "get_membership_for_update", new=_record_current),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_deactivate())

    assert refused.value.status_code == 409
    assert calls[0] == "memberships"
    assert calls[1] == "current"


def test_cross_org_deactivation_locks_memberships_before_teams(database: _Database, config: dict[str, Any]) -> None:
    asyncio.run(_add_other_org_memberships(database))
    database.mark_team_managed()
    calls: list[str] = []
    original_lock = admin_routes.lock_memberships_for_account
    original_team = admin_routes.get_team_for_update

    async def _record_lock(*args: Any, **kwargs: Any) -> Any:
        calls.append("memberships")
        return await original_lock(*args, **kwargs)

    async def _record_team(*args: Any, **kwargs: Any) -> Any:
        calls.append("team")
        return await original_team(*args, **kwargs)

    async def _deactivate() -> None:
        async with database.maker() as session, session.begin():
            account = await session.get(Account, _MEMBER_ID)
            await admin_routes._refuse_cross_org_scim_managed_deactivation(session, config["settings"], _other_org_admin(), _MEMBER_ID, account)

    with (
        patch.object(admin_routes, "lock_memberships_for_account", new=_record_lock),
        patch.object(admin_routes, "get_team_for_update", new=_record_team),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_deactivate())

    assert refused.value.status_code == 409
    assert calls == ["memberships", "team"]


def test_reset_password_locks_all_memberships_before_current_membership(database: _Database, config: dict[str, Any]) -> None:
    database.manage()
    calls: list[str] = []
    original_anywhere = admin_routes.account_is_scim_managed_anywhere
    original_current = admin_routes.get_membership_for_update

    async def _record_anywhere(*args: Any, **kwargs: Any) -> Any:
        calls.append("all_memberships")
        return await original_anywhere(*args, **kwargs)

    async def _record_current(*args: Any, **kwargs: Any) -> Any:
        calls.append("current")
        return await original_current(*args, **kwargs)

    async def _reset() -> None:
        async with database.maker() as session:
            await admin_routes.admin_reset_password(_MEMBER_ID, _org_admin(), session=session, settings=config["settings"])

    with (
        patch.object(admin_routes, "account_is_scim_managed_anywhere", new=_record_anywhere),
        patch.object(admin_routes, "get_membership_for_update", new=_record_current),
        patch("farna.core.scim_managed.resolve_plan_context", new=AsyncMock(return_value=_team_plan())),
        pytest.raises(HTTPException) as refused,
    ):
        asyncio.run(_reset())

    assert refused.value.status_code == 409
    assert calls == ["all_memberships", "current"]


# ── Row locks for team and membership mutations ─────────────────────


class _RecordingSession:
    def __init__(self, team: Any, rows: list[Any] | None = None) -> None:
        self._team = team
        self.statements: list[Any] = []
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._team
        scalars = MagicMock()
        scalars.all.return_value = list(rows or [])
        result.scalars.return_value = scalars
        result.first.return_value = None
        self.result = result

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return self.result

    async def flush(self) -> None:
        return None


def test_get_membership_for_update_locks_and_refreshes_the_row() -> None:
    membership = MagicMock()
    session = _RecordingSession(membership)

    found = asyncio.run(get_membership_for_update(session, _MEMBER_ID, ORG_ID))  # type: ignore[arg-type]  # test double implements the subset used
    missing_session = _RecordingSession(None)
    missing = asyncio.run(get_membership_for_update(missing_session, _MEMBER_ID, ORG_ID))  # type: ignore[arg-type]  # test double implements the subset used

    assert found is membership
    assert missing is None
    statement = session.statements[0]
    assert isinstance(statement, Select)
    assert statement._for_update_arg is not None
    assert statement.get_execution_options().get("populate_existing") is True


def test_lock_memberships_for_account_orders_by_org_and_locks_rows() -> None:
    first = MagicMock(organisation_id=ORG_ID)
    second = MagicMock(organisation_id=_OTHER_ORG_ID)
    session = _RecordingSession(None, rows=[first, second])

    found = asyncio.run(lock_memberships_for_account(session, _MEMBER_ID, organisation_ids={ORG_ID, _OTHER_ORG_ID}))  # type: ignore[arg-type]  # test double implements the subset used
    empty_session = _RecordingSession(None)
    empty = asyncio.run(lock_memberships_for_account(empty_session, _MEMBER_ID, organisation_ids=set()))  # type: ignore[arg-type]  # test double implements the subset used

    assert found == [first, second]
    assert not empty
    assert not empty_session.statements
    statement = session.statements[0]
    assert isinstance(statement, Select)
    assert statement._for_update_arg is not None
    assert statement.get_execution_options().get("populate_existing") is True
    assert "ORDER BY org_memberships.organisation_id" in str(statement)


def test_get_org_member_for_update_locks_membership_row() -> None:
    membership = MagicMock()
    account = MagicMock()
    session = _RecordingSession(None)
    session.result.first.return_value = (membership, account)

    found = asyncio.run(get_org_member(session, account_id=_MEMBER_ID, org_id=ORG_ID, for_update=True))  # type: ignore[arg-type]  # test double implements the subset used

    assert found == (membership, account)
    statement = session.statements[0]
    assert isinstance(statement, Select)
    assert statement._for_update_arg is not None
    assert statement.get_execution_options().get("populate_existing") is True


def test_get_org_member_without_update_does_not_lock() -> None:
    membership = MagicMock()
    account = MagicMock()
    session = _RecordingSession(None)
    session.result.first.return_value = (membership, account)

    found = asyncio.run(get_org_member(session, account_id=_MEMBER_ID, org_id=ORG_ID))  # type: ignore[arg-type]  # test double implements the subset used

    assert found == (membership, account)
    statement = session.statements[0]
    assert isinstance(statement, Select)
    assert statement._for_update_arg is None


def test_scim_membership_marks_take_the_membership_lock() -> None:
    from farna.db.crud.scim import scim_mark_user_managed, scim_set_user_external_id

    membership = MagicMock()
    session = _RecordingSession(membership)

    asyncio.run(scim_mark_user_managed(session, org_id=ORG_ID, account_id=_MEMBER_ID))  # type: ignore[arg-type]  # test double implements the subset used
    asyncio.run(scim_set_user_external_id(session, org_id=ORG_ID, account_id=_MEMBER_ID, external_id="idp-lock"))  # type: ignore[arg-type]  # test double implements the subset used

    assert len(session.statements) == 2
    for statement in session.statements:
        assert isinstance(statement, Select)
        assert statement._for_update_arg is not None
        assert statement.get_execution_options().get("populate_existing") is True
    assert membership.scim_managed is True
    assert membership.scim_external_id == "idp-lock"


def test_get_team_for_update_locks_and_refreshes_the_row() -> None:
    team = MagicMock()
    session = _RecordingSession(team)

    found = asyncio.run(get_team_for_update(session, _TEAM_ID))  # type: ignore[arg-type]  # test double implements the subset used
    missing_session = _RecordingSession(None)
    missing = asyncio.run(get_team_for_update(missing_session, _TEAM_ID))  # type: ignore[arg-type]  # test double implements the subset used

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
