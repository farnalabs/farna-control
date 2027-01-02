"""FAR-3671: an org admin cannot modify a system admin account."""

import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.api.routes import admin as admin_routes
from farna.api.routes import auth as auth_routes
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACTOR_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TARGET_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_MODULE = "farna.api.routes.admin"
_URL = f"/api/v1/admin/users/{_TARGET_ID}"


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        redis_url="",
    )


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)

    async def _session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    overrides = {
        get_settings: _settings,
        get_db_session: _session,
        _get_engine: lambda: MagicMock(),
        get_current_user: lambda: AuthenticatedPrincipal(username="admin", organisation_id=_ORG_ID, account_id=_ACTOR_ID, org_role="admin"),
    }
    app.dependency_overrides.update(overrides)
    yield TestClient(app)
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)


def _system_admin() -> MagicMock:
    account = MagicMock()
    account.id = _TARGET_ID
    account.is_system_admin = True
    account.is_break_glass = False
    account.password_hash = None
    return account


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/reset-password", None),
        ("put", "", {"org_role": "viewer"}),
        ("put", "", {"is_active": False}),
        ("post", "/deactivate", None),
        ("post", "/reactivate", None),
    ],
    ids=["reset-password", "update-role", "update-deactivate", "deactivate", "reactivate"],
)
def test_org_admin_cannot_modify_system_admin(client: TestClient, method: str, path: str, body: dict[str, object] | None) -> None:
    account = _system_admin()
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.set_rls_user_context"),
        patch(f"{_MODULE}.assert_not_last_admin", new=AsyncMock()),
        patch(f"{_MODULE}.get_account_by_id", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.get_membership_by_account_and_org", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}.get_membership_for_update", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}._tombstone_org_membership", new=AsyncMock()) as tombstone,
        patch(f"{_MODULE}._set_org_membership_role", new=AsyncMock()) as set_role,
        patch(f"{_MODULE}._deactivate_target_membership", new=AsyncMock()) as deactivate,
        patch(f"{_MODULE}.list_families_for_account", new=AsyncMock(return_value=[])) as families,
    ):
        response = client.request(method, f"{_URL}{path}", json=body)

    assert response.status_code == 403
    assert response.json()["detail"] == "Only a system admin can modify a system admin account"
    tombstone.assert_not_awaited()
    set_role.assert_not_awaited()
    deactivate.assert_not_awaited()
    families.assert_not_awaited()
    assert account.password_hash is None


def test_system_admin_route_call_may_modify_system_admin(client: TestClient) -> None:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_ACTOR_ID,
        org_role="admin",
        is_system_admin=True,
    )
    account = _system_admin()
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.get_account_by_id", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.get_membership_by_account_and_org", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}.get_membership_for_update", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}.list_families_for_account", new=AsyncMock(return_value=[])),
        patch(f"{_MODULE}.append_audit_event", new=AsyncMock()),
    ):
        response = client.post(f"{_URL}/reset-password")

    assert response.status_code == 200
    assert account.password_hash is not None


def _principal(*, is_system_admin: bool) -> TenantPrincipal:
    return TenantPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_ACTOR_ID,
        org_role="admin",
        is_system_admin=is_system_admin,
    )


def test_system_admin_may_modify_system_admin() -> None:
    assert admin_routes._reject_system_admin_target(_system_admin(), _principal(is_system_admin=True)) is None


async def test_org_admin_cannot_set_a_system_admin_password_by_adoption() -> None:
    account = _system_admin()
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.create_membership", new=AsyncMock()) as create_membership,
        pytest.raises(HTTPException) as exc_info,
    ):
        await admin_routes._create_or_adopt_account(session, MagicMock(), account, "new-hash", _principal(is_system_admin=False))

    assert exc_info.value.status_code == 409
    assert account.password_hash is None
    create_membership.assert_not_awaited()


async def test_org_admin_cannot_adopt_another_orgs_passwordless_account() -> None:
    account = _system_admin()
    account.is_system_admin = False
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.create_membership", new=AsyncMock()) as create_membership,
        pytest.raises(HTTPException) as exc_info,
    ):
        await admin_routes._create_or_adopt_account(session, MagicMock(), account, "new-hash", _principal(is_system_admin=False))

    assert exc_info.value.status_code == 409
    assert account.password_hash is None
    create_membership.assert_not_awaited()


async def test_system_admin_adopts_a_passwordless_account() -> None:
    account = _system_admin()
    account.is_system_admin = False
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.create_membership", new=AsyncMock()) as create_membership,
        patch(f"{_MODULE}.append_audit_event", new=AsyncMock()),
    ):
        adopted, _membership = await admin_routes._create_or_adopt_account(session, MagicMock(), account, "new-hash", _principal(is_system_admin=True))

    assert adopted.password_hash == "new-hash"
    create_membership.assert_awaited_once()


@pytest.mark.parametrize(("is_system_admin", "expected"), [(False, 403), (True, 200)], ids=["org-admin", "system-admin"])
def test_reset_password_of_an_account_shared_with_another_org(client: TestClient, is_system_admin: bool, expected: int) -> None:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_ACTOR_ID,
        org_role="admin",
        is_system_admin=is_system_admin,
    )
    account = _system_admin()
    account.is_system_admin = False
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.has_membership_outside_org", new=AsyncMock(return_value=True)),
        patch(f"{_MODULE}.get_account_by_id", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.get_membership_by_account_and_org", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}.get_membership_for_update", new=AsyncMock(return_value=MagicMock())),
        patch(f"{_MODULE}.list_families_for_account", new=AsyncMock(return_value=[])),
        patch(f"{_MODULE}.append_audit_event", new=AsyncMock()),
    ):
        response = client.post(f"{_URL}/reset-password")

    assert response.status_code == expected
    assert (account.password_hash is None) is (expected == 403)


async def test_invite_never_sets_a_system_admin_password() -> None:
    account = _system_admin()
    account.auth_provider = "local"
    with pytest.raises(HTTPException) as exc_info:
        await auth_routes._resolve_invite_account(AsyncMock(), MagicMock(), account, "C0rr3ct-Horse-Battery", None, "127.0.0.1")

    assert exc_info.value.status_code == 400
    assert account.password_hash is None


@pytest.mark.parametrize("password_hash", [None, "existing-hash"], ids=["passwordless", "with-password"])
async def test_invite_never_reactivates_a_system_admin_membership(password_hash: str | None) -> None:
    account = _system_admin()
    account.password_hash = password_hash
    membership = MagicMock()
    with (
        patch.object(auth_routes, "get_membership_by_account_and_org", new=AsyncMock(return_value=membership)),
        patch.object(auth_routes, "reactivate_membership", new=AsyncMock()) as reactivate,
        pytest.raises(HTTPException) as exc_info,
    ):
        await auth_routes._ensure_invite_membership(AsyncMock(), account, MagicMock(), None, "127.0.0.1")

    assert exc_info.value.status_code == 400
    reactivate.assert_not_awaited()
