"""FAR-3671: SCIM neither adopts nor modifies protected accounts."""

import uuid
from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.db.crud import scim as scim_crud
from tests.unit.scim.helpers import (
    AUTH_HEADERS,
    ORG_ID,
    PATCH_USER_BODY,
    PATCH_USER_RENAME_BODY,
    USER_CREATE_BODY,
    USER_ID,
    assert_scim_error,
    make_user,
)

_MODULE = "farna.api.routes.scim"


@pytest.fixture(autouse=True)
def scim_feature_enabled() -> Generator[None, None, None]:
    from farna.api.main import app
    from farna.auth.scim_auth import get_scim_plan_context
    from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry

    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team"))
    yield
    app.dependency_overrides.pop(get_scim_plan_context, None)


def _account(*, is_system_admin: bool = False, password_hash: str | None = None) -> MagicMock:
    return make_user(is_system_admin=is_system_admin, password_hash=password_hash)


def _membership(*, deleted: bool) -> MagicMock:
    membership = MagicMock()
    membership.deactivated_at = "then" if deleted else None
    membership.scim_deleted_at = "then" if deleted else None
    return membership


@pytest.mark.parametrize(
    ("account", "membership", "reason"),
    [
        (_account(is_system_admin=True), None, "system_admin_protected"),
        (_account(is_system_admin=True), _membership(deleted=True), "system_admin_protected"),
        (_account(password_hash="hash"), None, "local_account_protected"),
    ],
    ids=["system-admin-not-member", "system-admin-recreate", "local-password-not-member"],
)
def test_create_refuses_to_adopt_protected_account(
    scim_client: Callable[..., TestClient],
    account: MagicMock,
    membership: MagicMock | None,
    reason: str,
) -> None:
    client = scim_client()
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.get_account_by_email", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.get_membership_by_account_and_org", new=AsyncMock(return_value=membership)),
        patch(f"{_MODULE}.scim_create_user", new=AsyncMock()) as create,
        patch(f"{_MODULE}.bind_audit_reason") as bind_reason,
    ):
        response = client.post("/scim/v2/Users", json=USER_CREATE_BODY, headers=AUTH_HEADERS)

    assert_scim_error(response, 409, scim_type="uniqueness")
    create.assert_not_awaited()
    assert bind_reason.call_args.args[1] == reason


def test_revive_by_external_id_refuses_system_admin(scim_client: Callable[..., TestClient]) -> None:
    client = scim_client()
    account = _account(is_system_admin=True)
    account.scim_membership_scim_deleted = True
    account.scim_membership_deactivated = True
    body = {**USER_CREATE_BODY, "externalId": "ext-1", "userName": "other@example.com"}
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}.scim_get_user_by_external_id", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.get_account_by_email", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.scim_revive_user", new=AsyncMock()) as revive,
    ):
        response = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)

    assert_scim_error(response, 409, scim_type="uniqueness")
    revive.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("put", USER_CREATE_BODY),
        ("put", {**USER_CREATE_BODY, "active": False}),
        ("patch", PATCH_USER_BODY),
        ("patch", PATCH_USER_RENAME_BODY),
        ("delete", None),
    ],
    ids=["put", "put-deactivate", "patch-deactivate", "patch-rename", "delete"],
)
def test_mutating_a_system_admin_is_refused(
    scim_client: Callable[..., TestClient],
    method: str,
    body: dict[str, object] | None,
) -> None:
    client = scim_client()
    account = _account(is_system_admin=True)
    original_email = account.email
    with (
        patch(f"{_MODULE}.set_rls_org"),
        patch(f"{_MODULE}._resolve_scim_admin_caller", new=AsyncMock(return_value=uuid.uuid4())),
        patch(f"{_MODULE}.scim_get_user", new=AsyncMock(return_value=account)),
        patch(f"{_MODULE}.scim_update_user", new=AsyncMock()) as update,
        patch(f"{_MODULE}.scim_deactivate_user", new=AsyncMock()) as deactivate,
        patch(f"{_MODULE}.scim_delete_user_by_id", new=AsyncMock()) as delete,
        patch(f"{_MODULE}.scim_set_user_attributes", new=AsyncMock()) as attributes,
        patch(f"{_MODULE}.bind_audit_reason") as bind_reason,
    ):
        response = client.request(method, f"/scim/v2/Users/{USER_ID}", json=body, headers=AUTH_HEADERS)

    assert_scim_error(response, 403)
    update.assert_not_awaited()
    deactivate.assert_not_awaited()
    delete.assert_not_awaited()
    attributes.assert_not_awaited()
    assert account.email == original_email
    assert bind_reason.call_args.args[1] == "system_admin_protected"


@pytest.mark.parametrize(
    "operation",
    ["create", "revive", "update", "deactivate", "delete"],
)
async def test_crud_refuses_to_write_a_system_admin(operation: str) -> None:
    session = AsyncMock()
    account = _account(is_system_admin=True, password_hash="hash")
    with (
        patch.object(scim_crud, "get_account_by_email", new=AsyncMock(return_value=account)),
        patch.object(scim_crud, "scim_get_user", new=AsyncMock(return_value=account)),
    ):
        calls = {
            "create": lambda: scim_crud.scim_create_user(session, org_id=ORG_ID, email="a@example.com", display_name="A"),
            "revive": lambda: scim_crud.scim_revive_user(session, account, org_id=ORG_ID, email="a@example.com", display_name="A"),
            "update": lambda: scim_crud.scim_update_user(session, account, org_id=ORG_ID, email="a@example.com"),
            "deactivate": lambda: scim_crud.scim_deactivate_user(session, ORG_ID, USER_ID, caller_account_id=USER_ID),
            "delete": lambda: scim_crud.scim_delete_user_by_id(session, ORG_ID, USER_ID, caller_account_id=USER_ID),
        }
        with pytest.raises(scim_crud.ScimProtectedAccountError):
            await calls[operation]()

    assert account.password_hash == "hash"
    session.execute.assert_not_awaited()
    session.flush.assert_not_awaited()


async def test_crud_refuses_to_adopt_a_local_password_non_member() -> None:
    account = _account(password_hash="hash")
    with (
        patch.object(scim_crud, "get_account_by_email", new=AsyncMock(return_value=account)),
        patch.object(scim_crud, "get_membership_by_account_and_org", new=AsyncMock(return_value=None)),
        patch.object(scim_crud, "create_membership", new=AsyncMock()) as create_membership,
        pytest.raises(scim_crud.ScimProtectedAccountError),
    ):
        await scim_crud.scim_create_user(AsyncMock(), org_id=ORG_ID, email="a@example.com", display_name="A")

    create_membership.assert_not_awaited()


async def test_crud_still_adopts_a_passwordless_non_member() -> None:
    account = _account()
    with (
        patch.object(scim_crud, "get_account_by_email", new=AsyncMock(return_value=account)),
        patch.object(scim_crud, "get_membership_by_account_and_org", new=AsyncMock(return_value=None)),
        patch.object(scim_crud, "create_membership", new=AsyncMock()) as create_membership,
    ):
        result = await scim_crud.scim_create_user(AsyncMock(), org_id=ORG_ID, email="a@example.com", display_name="A")

    assert result is account
    create_membership.assert_awaited_once()
