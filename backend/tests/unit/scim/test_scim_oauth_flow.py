"""End-to-end SCIM OAuth client credentials over a real SQLite session (FAR-3657).

Admin creates a client, the identity provider exchanges it for a token, the
token works on ``/scim/v2`` and nowhere else, and rotate / revoke kill it. Only
the plan entitlement and the admin's browser login are stubbed.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_plan_context_any_credential
from farna.api.main import app
from farna.api.middleware.rate_limiter import ScimRateLimitMiddleware
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import TenantPrincipal, create_access_token
from farna.auth.scim_auth import get_scim_plan_context
from farna.auth.scim_oauth import mint_access_token, refusal_audit_throttle
from farna.core.audit_coverage import append_machine_audit_event, audit_session
from farna.db.models.account import Account
from farna.db.models.api_key import OrgApiKey
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.notification import Notification
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.models.scim_rejected_write import ScimRejectedWrite
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.models.token_family import TokenFamily
from farna.settings import get_settings
from tests.unit.scim.helpers import AUTH_HEADERS, ORG_ID, VALID_32, make_settings

_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000ff")
_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000004")
_SECOND_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000005")
_CLIENTS = "/api/v1/admin/scim/clients"
_TOKEN = "/scim/oauth/token"
_USERS = "/scim/v2/Users"

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
    AuditEvent.__table__,
    AuditChainHead.__table__,
    TokenFamily.__table__,
    OrgApiKey.__table__,
    ScimRejectedWrite.__table__,
    Notification.__table__,
    ScimOAuthClient.__table__,
    SystemConfig.__table__,
]


class _Plan:
    def __init__(self) -> None:
        self.enabled = True

    def feature_enabled(self, _name: str) -> bool:
        return self.enabled

    def tier(self) -> str:
        return "community"


@dataclass
class _Env:
    client: TestClient
    factory: async_sessionmaker[AsyncSession]
    plan: _Plan
    settings: dict[str, Any] = field(default_factory=dict)
    admin: dict[str, Any] = field(default_factory=dict)

    def events(self) -> list[AuditEvent]:
        async def _read() -> list[AuditEvent]:
            async with self.factory() as session, session.begin():
                return list((await session.execute(select(AuditEvent))).scalars())

        return asyncio.run(_read())

    def event_types(self) -> list[str]:
        return [event.event_type for event in self.events()]

    def create(self, name: str = "Entra") -> dict[str, Any]:
        response = self.client.post(_CLIENTS, json={"name": name})
        assert response.status_code == 201, response.text
        return dict(response.json())

    def token(self, client_id: str, secret: str) -> str:
        response = self.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret})
        assert response.status_code == 200, response.text
        return str(response.json()["access_token"])

    def users(self, bearer: str) -> int:
        return self.client.get(_USERS, headers={"Authorization": f"Bearer {bearer}"}).status_code


async def _prepare(engine: AsyncEngine, factory: async_sessionmaker[AsyncSession]) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_TABLES)
    async with factory() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="Org", slug="org", settings_json={}))
        session.add(Organisation(id=_OTHER_ORG_ID, name="Other", slug="other", settings_json={}))
        session.add(Account(id=_ADMIN_ID, email="admin@example.com", display_name="Admin", kind="human", auth_provider="local", preferences={}, active=True, is_break_glass=False, is_system_admin=True))
        session.add(Account(id=_SECOND_ADMIN_ID, email="second@example.com", display_name="Second", kind="human", auth_provider="local", preferences={}, active=True, is_break_glass=False, is_system_admin=True))
        for account_id in (_ADMIN_ID, _SECOND_ADMIN_ID):
            session.add(OrgMembership(account_id=account_id, organisation_id=ORG_ID, role="admin"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[_Env, None, None]:
    # The rebuilt middleware reads the cached process settings, not the
    # dependency override, so pin SECRET_KEY to the test settings' key (a CI
    # SECRET_KEY would otherwise make it reject every access token this test
    # mints) and drop the cache so the next stack build sees it.
    monkeypatch.setenv("SECRET_KEY", VALID_32)
    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'scim_oauth.db').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    asyncio.run(_prepare(engine, factory))
    plan = _Plan()
    holder = _Env(client=TestClient(app), factory=factory, plan=plan)
    holder.settings.update({"scim_enabled": True, "scim_default_org_id": str(ORG_ID), "public_url": "https://farna.example.com"})
    holder.admin.update({"organisation_id": ORG_ID, "org_role": "admin", "is_system_admin": True, "account_id": _ADMIN_ID})
    refusal_audit_throttle.reset()

    async def _session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    def _principal() -> TenantPrincipal:
        return TenantPrincipal(username="admin", **holder.admin)

    async def _scim_plan(*_args: object) -> _Plan:
        return plan

    overrides = {
        get_settings: lambda: make_settings(**holder.settings),
        get_db_session: _session,
        audit_session: _session,
        _get_engine: lambda: engine,
        get_current_user: _principal,
        get_current_tenant_user: _principal,
        get_current_tenant_user_or_api_key: _principal,
        get_plan_context_any_credential: lambda: plan,
        get_plan_context: lambda: plan,
        get_scim_plan_context: lambda: plan,
    }
    previous = dict(app.dependency_overrides)
    app.dependency_overrides.update(overrides)
    # A fresh middleware stack gives this test its own failed-auth lockout state.
    monkeypatch.setattr(app, "middleware_stack", None)
    # The package conftest stubs the SCIM success audit; these tests read it.
    with (
        patch("farna.api.routes.scim_oauth.get_scim_plan_context", new=_scim_plan),
        patch("farna.api.routes.scim.append_machine_audit_event", new=append_machine_audit_event),
    ):
        yield holder
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)
    get_settings.cache_clear()
    asyncio.run(engine.dispose())


# ── management ────────────────────────────────────────────────────────


def test_create_shows_the_secret_once_and_stores_only_a_hash(env: _Env) -> None:
    created = env.create("  Entra  ")
    secret = created["client_secret"]
    assert secret.startswith("scims_")
    assert created["client"]["name"] == "Entra"

    listing = env.client.get(_CLIENTS)
    assert listing.status_code == 200
    assert secret not in listing.text
    body = listing.json()
    assert body["token_endpoint"] == "https://farna.example.com/scim/oauth/token"
    assert body["scim_base_url"] == "https://farna.example.com/scim/v2"
    assert body["is_target_organisation"] is True
    assert [item["client_id"] for item in body["clients"]] == [created["client"]["client_id"]]

    async def _stored() -> str:
        async with env.factory() as session, session.begin():
            return str((await session.execute(text("SELECT client_secret_hash FROM scim_oauth_clients"))).scalar_one())

    assert asyncio.run(_stored()) != secret
    assert env.event_types() == ["scim_oauth_client_created"]
    assert secret not in str(env.events()[0].payload_json)


def test_blank_name_is_rejected(env: _Env) -> None:
    assert env.client.post(_CLIENTS, json={"name": "   "}).status_code == 422


@pytest.mark.parametrize("role", ["viewer", "runner", "operator"])
def test_only_admins_manage_clients(env: _Env, role: str) -> None:
    env.admin["org_role"] = role
    assert env.client.get(_CLIENTS).status_code == 403
    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 403


def test_management_needs_the_entitlement(env: _Env) -> None:
    env.plan.enabled = False
    assert env.client.get(_CLIENTS).status_code == 402
    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 402


@pytest.mark.parametrize(
    "settings",
    [{"scim_enabled": False}, {"scim_default_org_id": str(_OTHER_ORG_ID)}, {"scim_default_org_id": ""}],
)
def test_create_is_refused_unless_scim_serves_this_organisation(env: _Env, settings: dict[str, Any]) -> None:
    env.settings.update(settings)
    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 409
    assert env.event_types() == ["api_access_post"]
    assert env.events()[0].payload_json["outcome"] == "error"


def _join(env: _Env, org_id: uuid.UUID) -> None:
    """Make the acting system administrator an admin of *org_id* too."""

    async def _write() -> None:
        async with env.factory() as session, session.begin():
            session.add(OrgMembership(account_id=_ADMIN_ID, organisation_id=org_id, role="admin"))

    asyncio.run(_write())


def test_another_organisation_cannot_see_or_touch_a_client(env: _Env) -> None:
    created = env.create()
    row_id = created["client"]["id"]
    _join(env, _OTHER_ORG_ID)
    env.admin["organisation_id"] = _OTHER_ORG_ID

    listing = env.client.get(_CLIENTS).json()
    assert not listing["clients"]
    assert listing["is_target_organisation"] is False
    assert env.client.delete(f"{_CLIENTS}/{row_id}").status_code == 404
    env.settings["scim_default_org_id"] = str(_OTHER_ORG_ID)
    assert env.client.post(f"{_CLIENTS}/{row_id}/rotate").status_code == 404

    env.settings["scim_default_org_id"] = str(ORG_ID)
    assert env.users(env.token(created["client"]["client_id"], created["client_secret"])) == 200


# ── token endpoint ────────────────────────────────────────────────────


def _basic(client_id: str, secret: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()}


@pytest.mark.parametrize("style", ["basic", "body", "both"])
def test_every_client_authentication_style_issues_a_working_token(env: _Env, style: str) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    data = {"grant_type": "client_credentials", "scope": "anything"}
    headers = _basic(client_id, secret) if style in {"basic", "both"} else {}
    if style in {"body", "both"}:
        data.update({"client_id": client_id, "client_secret": secret})

    response = env.client.post(f"{_TOKEN}?scope=custom", data=data, headers=headers)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 3600
    assert body["scope"] == "scim"
    assert env.users(body["access_token"]) == 200
    assert env.client.get(_CLIENTS).json()["clients"][0]["last_token_issued_at"] is not None


def test_header_and_body_that_differ_are_rejected(env: _Env) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    response = env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": "scim_other"}, headers=_basic(client_id, secret))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize("which", ["unknown_client", "wrong_secret", "client_revoked"])
def test_failed_client_authentication_is_audited_without_the_secret(env: _Env, which: str) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    if which == "unknown_client":
        client_id = "scim_" + "0" * 24
    elif which == "wrong_secret":
        secret = "scims_wrong"
    else:
        env.client.delete(f"{_CLIENTS}/{created['client']['id']}")

    response = env.client.post(_TOKEN, data={"grant_type": "client_credentials"}, headers=_basic(client_id, secret))

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"
    assert response.headers["www-authenticate"] == 'Basic realm="scim"'
    refused = [event for event in env.events() if event.event_type == "scim_oauth_token_refused"]
    assert [event.payload_json["reason"] for event in refused] == [which]
    assert secret not in str(refused[0].payload_json)


@pytest.mark.parametrize(
    ("request_kwargs", "url", "status", "error"),
    [
        ({"json": {"grant_type": "client_credentials"}}, _TOKEN, 400, "invalid_request"),
        ({"data": {"client_id": "a", "client_secret": "b"}}, _TOKEN, 400, "invalid_request"),
        ({"data": {"client_id": "a", "client_secret": "b", "grant_type": "password"}}, _TOKEN, 400, "unsupported_grant_type"),
        ({"data": {"grant_type": "client_credentials"}}, f"{_TOKEN}?client_secret=x", 400, "invalid_request"),
        ({"data": {"pad": "x" * 9000}}, _TOKEN, 413, "invalid_request"),
        ({"content": "&".join(f"p{i}=1" for i in range(30)), "headers": {"Content-Type": "application/x-www-form-urlencoded"}}, _TOKEN, 400, "invalid_request"),
        ({"content": b"a=\xff", "headers": {"Content-Type": "application/x-www-form-urlencoded"}}, _TOKEN, 400, "invalid_request"),
        ({"data": {"grant_type": "client_credentials"}}, _TOKEN, 401, "invalid_client"),
    ],
    ids=["json_body", "no_grant_type", "password_grant", "secret_in_url", "oversize_body", "too_many_fields", "bad_utf8", "no_credentials"],
)
def test_malformed_token_requests(env: _Env, request_kwargs: dict[str, Any], url: str, status: int, error: str) -> None:
    response = env.client.post(url, **request_kwargs)
    assert response.status_code == status
    assert response.json()["error"] == error


def test_token_endpoint_honours_the_entitlement(env: _Env) -> None:
    created = env.create()
    env.plan.enabled = False
    response = env.client.post(_TOKEN, data={"grant_type": "client_credentials"}, headers=_basic(created["client"]["client_id"], created["client_secret"]))
    assert response.status_code == 400
    assert response.json()["error"] == "unauthorized_client"


def test_issued_token_stops_working_when_the_entitlement_lapses(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    env.plan.enabled = False
    assert env.users(token) == 402


@pytest.mark.parametrize(("org", "status"), [("", 500), ("nope", 500)])
def test_token_endpoint_fails_closed_without_a_target_organisation(env: _Env, org: str, status: int) -> None:
    env.settings["scim_default_org_id"] = org
    response = env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": "a", "client_secret": "b"})
    assert response.status_code == status
    assert response.json()["error"] == "server_error"


def test_client_of_another_organisation_gets_no_token(env: _Env) -> None:
    created = env.create()
    env.settings["scim_default_org_id"] = str(_OTHER_ORG_ID)
    response = env.client.post(_TOKEN, data={"grant_type": "client_credentials"}, headers=_basic(created["client"]["client_id"], created["client_secret"]))
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("failure", "status"),
    [(ProgrammingError("s", {}, Exception()), 501), (SQLAlchemyError("boom"), 503)],
)
def test_token_endpoint_database_failures(env: _Env, failure: Exception, status: int) -> None:
    with patch("farna.api.routes.scim_oauth.get_scim_client_by_client_id", side_effect=failure):
        response = env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": "scim_" + "0" * 24, "client_secret": "b"})
    assert response.status_code == status
    assert "access_token" not in response.json()


def test_repeated_failures_lock_the_token_endpoint_out(env: _Env) -> None:
    data = {"grant_type": "client_credentials", "client_id": "scim_nope", "client_secret": "guess"}
    statuses = [env.client.post(_TOKEN, data=data).status_code for _ in range(11)]
    assert statuses == [401] * 10 + [429]


# ── the access token on /scim/v2 and elsewhere ────────────────────────


def test_static_token_keeps_working_alongside_oauth(env: _Env) -> None:
    env.create()
    assert env.client.get(_USERS, headers=AUTH_HEADERS).status_code == 200


def test_oauth_works_with_no_static_token_configured(env: _Env) -> None:
    env.settings["scim_token"] = ""
    created = env.create()
    assert env.users(env.token(created["client"]["client_id"], created["client_secret"])) == 200


def test_rotation_kills_old_tokens_and_the_old_secret(env: _Env) -> None:
    created = env.create()
    client_id = created["client"]["client_id"]
    old_token = env.token(client_id, created["client_secret"])

    rotated = env.client.post(f"{_CLIENTS}/{created['client']['id']}/rotate")

    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["client_secret"]
    assert new_secret != created["client_secret"]
    assert env.users(old_token) == 401
    stale = env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": created["client_secret"]})
    assert stale.status_code == 401
    assert env.users(env.token(client_id, new_secret)) == 200
    assert "scim_oauth_client_secret_rotated" in env.event_types()
    reasons = [event.payload_json.get("reason") for event in env.events() if event.event_type == "scim_oauth_access_refused"]
    assert reasons == ["secret_rotated"]


def test_revocation_kills_tokens_and_is_idempotent(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    path = f"{_CLIENTS}/{created['client']['id']}"

    first = env.client.delete(path)
    second = env.client.delete(path)

    assert first.status_code == 200
    assert second.json()["revoked_at"] == first.json()["revoked_at"]
    response = env.client.get(_USERS, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert env.client.post(f"{path}/rotate").status_code == 404
    assert "scim_oauth_client_revoked" in env.event_types()
    reasons = [event.payload_json.get("reason") for event in env.events() if event.event_type == "scim_oauth_access_refused"]
    assert reasons == ["client_revoked"]


def test_unknown_missing_client_id_is_refused(env: _Env) -> None:
    token = mint_access_token(secret_key=VALID_32, client_id="scim_gone", organisation_id=ORG_ID, generation=1)
    assert env.users(token) == 401


@pytest.mark.parametrize(
    "token_arguments",
    [
        {"organisation_id": _OTHER_ORG_ID},
        {"secret_key": "z" * 32},
        {"now": 1_000_000},
    ],
)
def test_cross_org_forged_and_expired_tokens_are_refused(env: _Env, token_arguments: dict[str, Any]) -> None:
    created = env.create()
    arguments: dict[str, Any] = {"secret_key": VALID_32, "client_id": created["client"]["client_id"], "organisation_id": ORG_ID, "generation": 1}
    arguments.update(token_arguments)
    assert env.users(mint_access_token(**arguments)) == 401


def test_other_credentials_do_not_work_on_scim(env: _Env) -> None:
    user_jwt = create_access_token(str(_ADMIN_ID), VALID_32, organisation_id=str(ORG_ID), org_role="admin", client_kind="browser")
    assert env.users(user_jwt) == 401
    assert env.users("mk_0123456789abcdef") == 401


@pytest.mark.parametrize(
    "path",
    ["/api/v1/pipelines", "/api/v1/admin/users", _CLIENTS, "/mcp/"],
)
def test_scim_token_is_useless_on_other_surfaces(env: _Env, path: str) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    for dependency in (get_current_user, get_current_tenant_user, get_current_tenant_user_or_api_key, get_plan_context, get_plan_context_any_credential):
        app.dependency_overrides.pop(dependency)

    response = env.client.get(path, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("failure", "status"),
    [(ProgrammingError("s", {}, Exception()), 501), (SQLAlchemyError("boom"), 503)],
)
def test_access_token_check_fails_closed_on_database_errors(env: _Env, failure: Exception, status: int) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    with patch("farna.auth.scim_auth.get_scim_client_by_client_id", side_effect=failure):
        assert env.users(token) == status


# ── who may mint ──────────────────────────────────────────────────────


def _set_creator(env: _Env, **values: object) -> None:
    async def _write() -> None:
        async with env.factory() as session, session.begin():
            account = await session.get(Account, _ADMIN_ID)
            for key, value in values.items():
                setattr(account, key, value)

    asyncio.run(_write())


def _grant(env: _Env, client_id: str, secret: str) -> int:
    return env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}).status_code


def test_an_org_admin_who_is_not_a_system_admin_cannot_mint_or_rotate(env: _Env) -> None:
    created = env.create()
    env.admin["is_system_admin"] = False

    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 403
    assert env.client.post(f"{_CLIENTS}/{created['client']['id']}/rotate").status_code == 403
    listing = env.client.get(_CLIENTS).json()
    assert listing["can_mint"] is False
    assert len(listing["clients"]) == 1
    assert env.client.delete(f"{_CLIENTS}/{created['client']['id']}").status_code == 200


@pytest.mark.parametrize("withdrawn", [{"is_system_admin": False}, {"active": False}], ids=["demoted", "deactivated"])
def test_a_stale_system_admin_claim_cannot_mint_or_rotate(env: _Env, withdrawn: dict[str, Any]) -> None:
    created = env.create()
    _set_creator(env, **withdrawn)

    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 403
    assert env.client.post(f"{_CLIENTS}/{created['client']['id']}/rotate").status_code == 403


@pytest.mark.parametrize("withdrawn", [{"is_system_admin": False}, {"active": False}, {"is_break_glass": True, "break_glass_expires_at": datetime(2099, 1, 1, tzinfo=UTC)}], ids=["demoted", "deactivated", "break-glass"])
def test_a_client_stops_working_when_its_creator_loses_authority(env: _Env, withdrawn: dict[str, Any]) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    token = env.token(client_id, secret)
    assert created["client"]["minted_by_email"] == "admin@example.com"
    assert created["client"]["minted_by_authorised"] is True

    _set_creator(env, **withdrawn)

    assert env.users(token) == 401
    assert _grant(env, client_id, secret) == 401
    [item] = env.client.get(_CLIENTS).json()["clients"]
    assert item["minted_by_authorised"] is False
    reasons = {event.payload_json["reason"] for event in env.events() if "reason" in event.payload_json}
    assert reasons == {"creator_not_authorised"}


def test_a_client_with_no_recorded_creator_is_refused(env: _Env) -> None:
    created = env.create()

    async def _forget() -> None:
        async with env.factory() as session, session.begin():
            await session.execute(text("UPDATE scim_oauth_clients SET account_id = NULL"))

    asyncio.run(_forget())

    assert _grant(env, created["client"]["client_id"], created["client_secret"]) == 401
    [item] = env.client.get(_CLIENTS).json()["clients"]
    assert item["minted_by_email"] is None
    assert item["minted_by_authorised"] is False


# ── anonymous callers ─────────────────────────────────────────────────


def test_anonymous_bad_requests_cannot_stop_the_right_secret(env: _Env) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]

    statuses = [_grant(env, client_id, "guess") for _ in range(150)]

    assert statuses[0] == 401
    assert statuses[-1] == 429
    assert env.users(env.token(client_id, secret)) == 200


@pytest.mark.parametrize("client_id", ["scim_\x00", "scims_typed-into-the-wrong-box", "scim_x"], ids=["nul", "secret", "short"])
def test_a_badly_shaped_client_id_is_never_queried_or_recorded(env: _Env, client_id: str) -> None:
    with patch("farna.api.routes.scim_oauth.get_scim_client_by_client_id", side_effect=AssertionError("queried")):
        assert _grant(env, client_id, "guess") == 401

    [event] = env.events()
    assert "client_id" not in event.payload_json
    assert client_id not in str(event.payload_json)


def test_repeated_refusals_do_not_grow_the_audit_chain(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])

    for index in range(5):
        _grant(env, "scim_" + f"{index:024x}", "guess")
        _grant(env, created["client"]["client_id"], "guess")
    env.client.delete(f"{_CLIENTS}/{created['client']['id']}")
    assert [env.users(token) for _ in range(3)] == [401, 401, 401]

    types = env.event_types()
    assert types.count("scim_oauth_token_refused") == 2
    assert types.count("scim_oauth_access_refused") == 1


def test_anonymous_callers_learn_no_setting_names(env: _Env) -> None:
    env.settings.update({"scim_default_org_id": "", "scim_token": ""})
    responses = [
        env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": "a", "client_secret": "b"}),
        env.client.get(_USERS, headers={"Authorization": "Bearer nonsense"}),
    ]

    for response in responses:
        assert response.status_code >= 400
        assert "FARNA_CONTROL" not in response.text


# ── attribution ───────────────────────────────────────────────────────


def test_scim_writes_and_token_issuance_name_the_client(env: _Env) -> None:
    created = env.create()
    client_id = created["client"]["client_id"]
    token = env.token(client_id, created["client_secret"])
    for bearer, user in ((token, "by-oauth@example.com"), (str(AUTH_HEADERS["Authorization"]).split()[1], "by-token@example.com")):
        response = env.client.post(
            _USERS,
            json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": user},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert response.status_code == 201, response.text

    events = env.events()
    [issued] = [event for event in events if event.event_type == "scim_oauth_token_issued"]
    assert issued.payload_json["client_id"] == client_id
    writers = [event.payload_json.get("scim_client_id") for event in events if "scim_client_id" in event.payload_json or event.payload_json.get("path") == _USERS]
    assert sorted(writers, key=str) == sorted([client_id, None], key=str)


# ── the minter must still be an admin of the client's organisation ────


def _set_membership(env: _Env, **values: object) -> None:
    async def _write() -> None:
        async with env.factory() as session, session.begin():
            membership = (await session.execute(select(OrgMembership).where(OrgMembership.account_id == _ADMIN_ID))).scalar_one()
            for key, value in values.items():
                setattr(membership, key, value)

    asyncio.run(_write())


@pytest.mark.parametrize("withdrawn", [{"deactivated_at": datetime(2026, 1, 1, tzinfo=UTC)}, {"role": "operator"}, {"organisation_id": _OTHER_ORG_ID}], ids=["offboarded", "org-role-demoted", "not-a-member"])
def test_a_client_stops_when_its_creator_leaves_the_organisation_admins(env: _Env, withdrawn: dict[str, Any]) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    token = env.token(client_id, secret)

    _set_membership(env, **withdrawn)

    assert env.users(token) == 401
    assert _grant(env, client_id, secret) == 401
    listing = env.client.get(_CLIENTS).json()
    assert listing["clients"][0]["minted_by_authorised"] is False
    assert listing["can_mint"] is False
    assert env.client.post(_CLIENTS, json={"name": "x"}).status_code == 403


def test_deactivating_the_creator_stops_the_client_until_another_admin_rotates_it(env: _Env) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    token = env.token(client_id, secret)
    env.admin["account_id"] = _SECOND_ADMIN_ID

    deactivated = env.client.put(f"/api/v1/admin/users/{_ADMIN_ID}", json={"is_active": False})
    assert deactivated.status_code == 200, deactivated.text

    assert env.users(token) == 401
    assert _grant(env, client_id, secret) == 401
    assert env.client.get(_CLIENTS).json()["clients"][0]["minted_by_authorised"] is False
    rotated = env.client.post(f"{_CLIENTS}/{created['client']['id']}/rotate")
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["client"]["minted_by_email"] == "second@example.com"
    assert env.users(env.token(client_id, rotated.json()["client_secret"])) == 200


# ── budgets and concurrency on the token route ────────────────────────


def test_a_client_over_its_budget_gets_no_token_and_no_record(env: _Env) -> None:
    created = env.create()
    client_id, secret = created["client"]["client_id"], created["client_secret"]
    with patch.object(ScimRateLimitMiddleware, "_consume_client_budget", new=AsyncMock(return_value=7)):
        response = env.client.post(_TOKEN, data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret})

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"
    assert "access_token" not in response.json()
    assert "scim_oauth_token_issued" not in env.event_types()
    assert env.client.get(_CLIENTS).json()["clients"][0]["last_token_issued_at"] is None


def test_authentication_concurrency_is_capped(env: _Env) -> None:
    with (
        patch("farna.api.routes.scim_oauth._authentication_slots", new=asyncio.Semaphore(0)),
        patch("farna.api.routes.scim_oauth._SLOT_WAIT_SECONDS", new=0.01),
        patch("farna.api.routes.scim_oauth.get_scim_client_by_client_id", side_effect=AssertionError("queried")),
    ):
        assert _grant(env, "scim_" + "0" * 24, "guess") == 503


def test_a_failed_scim_write_names_the_client(env: _Env) -> None:
    created = env.create()
    client_id = created["client"]["client_id"]
    headers = {"Authorization": f"Bearer {env.token(client_id, created['client_secret'])}"}
    body = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "twice@example.com"}
    assert env.client.post(_USERS, json=body, headers=headers).status_code == 201
    assert env.client.post(_USERS, json=body, headers=headers).status_code == 409

    [failed] = [event for event in env.events() if event.payload_json.get("path") == _USERS and event.payload_json["outcome"] != "success"]
    assert failed.payload_json["scim_client_id"] == client_id


# ── rejected writes from an OAuth client ──────────────────────────────


def _rejected(env: _Env) -> list[ScimRejectedWrite]:
    async def _read() -> list[ScimRejectedWrite]:
        async with env.factory() as session, session.begin():
            return list((await session.execute(select(ScimRejectedWrite))).scalars())

    return asyncio.run(_read())


def _bad_create(env: _Env, bearer: str) -> int:
    body = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"]}
    return env.client.post(_USERS, json=body, headers={"Authorization": f"Bearer {bearer}"}).status_code


def test_a_rejected_write_by_an_oauth_client_is_recorded(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])

    assert _bad_create(env, token) == 400

    [row] = _rejected(env)
    assert (row.organisation_id, row.method, row.status_code) == (ORG_ID, "POST", 400)


def test_a_write_refused_for_a_revoked_client_is_not_recorded(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    env.client.delete(f"{_CLIENTS}/{created['client']['id']}")

    assert _bad_create(env, token) == 401
    assert not _rejected(env)


@pytest.mark.parametrize(
    "token_arguments",
    [{"secret_key": "f" * 32}, {"organisation_id": _OTHER_ORG_ID}],
    ids=["forged", "other-org"],
)
def test_a_write_with_an_unacceptable_token_is_not_recorded(env: _Env, token_arguments: dict[str, Any]) -> None:
    created = env.create()
    arguments: dict[str, Any] = {"secret_key": VALID_32, "client_id": created["client"]["client_id"], "organisation_id": ORG_ID, "generation": 1}

    assert _bad_create(env, mint_access_token(**{**arguments, **token_arguments})) == 401
    assert not _rejected(env)


def test_a_throttled_oauth_write_raises_the_organisation_warning(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.scim.rejected_writes._surface_written", {})
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    with patch.object(ScimRateLimitMiddleware, "_consume_requests", new=AsyncMock(return_value=30)):
        assert _bad_create(env, token) == 429

    [row] = _rejected(env)
    assert row.status_code == 429


def _unparseable_create(env: _Env, bearer: str) -> int:
    headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/scim+json"}
    return env.client.post(_USERS, content=b"{not json", headers=headers).status_code


def test_unparseable_json_from_a_live_client_is_recorded(env: _Env) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])

    assert _unparseable_create(env, token) == 400

    [row] = _rejected(env)
    assert row.status_code == 400


@pytest.mark.parametrize("action", ["revoke", "rotate"])
def test_unparseable_json_from_a_dead_token_is_not_recorded(env: _Env, action: str) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])
    url = f"{_CLIENTS}/{created['client']['id']}"
    response = env.client.delete(url) if action == "revoke" else env.client.post(f"{url}/rotate")
    assert response.is_success, response.text

    assert _unparseable_create(env, token) == 400
    assert not _rejected(env)


@pytest.mark.parametrize(
    ("failure", "status"),
    [(SQLAlchemyError("boom"), 503), (RuntimeError("boom"), 500)],
    ids=["database", "unexpected"],
)
def test_a_write_that_failed_during_the_client_check_is_recorded(env: _Env, failure: Exception, status: int) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])

    # Fails the route's check only; the recorder's own check then succeeds.
    with patch("farna.auth.scim_auth._client_refusal_reason", side_effect=failure):
        assert _bad_create(env, token) == status

    [row] = _rejected(env)
    assert row.status_code == status


def test_a_write_is_not_recorded_when_the_client_cannot_be_checked(env: _Env, caplog: pytest.LogCaptureFixture) -> None:
    created = env.create()
    token = env.token(created["client"]["client_id"], created["client_secret"])

    with patch("farna.auth.scim_auth.get_scim_client_by_client_id", side_effect=SQLAlchemyError("boom")):
        assert _bad_create(env, token) == 503

    assert not _rejected(env)
    assert "scim.rejected_write.client_check_failed" in caplog.text


def test_the_token_endpoint_is_never_recorded_as_a_rejected_write(env: _Env) -> None:
    created = env.create()

    assert _grant(env, created["client"]["client_id"], "guess") == 401
    assert not _rejected(env)
