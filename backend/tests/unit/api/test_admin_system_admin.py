"""Unit tests for PUT /api/v1/admin/users/{user_id}/system-admin (FAR-3577).

Exercises the dedicated permission boundary, grant/revoke with the distinct
fail-closed audit events, the last-system-admin refusal (including a
self-revoke), service/break-glass 409 refusals, idempotent no-op, and the
``is_system_admin`` field on the admin users list response.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import farna.api.routes.admin as admin
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.auth.permissions import (
    PERMISSIONS,
    SYSTEM_ADMINS_MANAGE_PERMISSION,
    is_delegable,
    resolve_required,
)
from farna.db.crud.last_admin_guard import LastSystemAdminLockoutError
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_rls_preamble

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ADMIN_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_TARGET_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_NOW = datetime(2025, 6, 1, tzinfo=UTC)
_VALID_32 = "a" * 32
_URL = f"/api/v1/admin/users/{_TARGET_ID}/system-admin"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_session() -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
    session.in_transaction = MagicMock(return_value=True)
    session.get_bind = MagicMock(return_value=MagicMock(dialect=MagicMock(name="sqlite")))
    session.info = {}
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.flush = AsyncMock()
    return session


def _account(
    *,
    is_system_admin: bool = False,
    kind: str = "human",
    is_break_glass: bool = False,
) -> MagicMock:
    account = MagicMock()
    account.id = _TARGET_ID
    account.kind = kind
    account.email = "target@example.com"
    account.display_name = "Target"
    account.active = True
    account.is_system_admin = is_system_admin
    account.is_break_glass = is_break_glass
    account.auth_provider = "local"
    account.created_at = _NOW
    account.last_login = None
    return account


def _membership(role: str = "admin", deactivated_at: Any = None) -> MagicMock:
    membership = MagicMock()
    membership.role = role
    membership.deactivated_at = deactivated_at
    return membership


def _build_client(*, is_system_admin: bool, org_role: str = "admin") -> TestClient:
    session = _make_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="sysadmin",
        organisation_id=_ORG_ID,
        account_id=_ADMIN_ACCOUNT_ID,
        org_role=org_role,
        is_system_admin=is_system_admin,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="sysadmin",
        organisation_id=_ORG_ID,
        account_id=_ADMIN_ACCOUNT_ID,
        org_role=org_role,
        is_system_admin=is_system_admin,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    return TestClient(app)


@pytest.fixture
def system_admin_client() -> Generator[TestClient, None, None]:
    client = _build_client(is_system_admin=True)
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def org_admin_client() -> Generator[TestClient, None, None]:
    client = _build_client(is_system_admin=False, org_role="admin")
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def viewer_client() -> Generator[TestClient, None, None]:
    client = _build_client(is_system_admin=False, org_role="viewer")
    yield client
    app.dependency_overrides.clear()


def _patch_account(monkeypatch: pytest.MonkeyPatch, account: MagicMock | None, membership: MagicMock | None = None) -> None:
    monkeypatch.setattr(admin, "get_account_by_id", AsyncMock(return_value=account))
    monkeypatch.setattr(
        admin,
        "get_membership_by_account_and_org",
        AsyncMock(return_value=_membership() if membership is None else membership),
    )


def _capture_coarse(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Capture the ``audited()`` coarse outcomes on both its append paths.

    ``fail_closed=True`` successes go through ``_append_isolated_or_raise``
    (which calls ``append_audit_event``); a handler failure records the
    attempt through the fail-open ``append_audit_event_isolated`` path.
    """
    outcomes: dict[str, list[str]] = {"success": [], "error": []}

    async def _record_success(*_args: Any, **kwargs: Any) -> None:
        outcomes["success"].append(kwargs["payload_json"]["outcome"])

    async def _record_error(*_args: Any, **kwargs: Any) -> None:
        outcomes["error"].append(kwargs["payload"]["outcome"])

    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event", AsyncMock(side_effect=_record_success))
    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event_isolated", AsyncMock(side_effect=_record_error))
    return outcomes


class TestPermissionRegistry:
    def test_dedicated_system_admin_key_is_admin_placeholder_and_non_delegable(self) -> None:
        assert SYSTEM_ADMINS_MANAGE_PERMISSION == "system.admins.manage"
        assert PERMISSIONS[SYSTEM_ADMINS_MANAGE_PERMISSION] == "admin"
        assert resolve_required(SYSTEM_ADMINS_MANAGE_PERMISSION) == "admin"
        assert is_delegable(SYSTEM_ADMINS_MANAGE_PERMISSION) is False
        assert SYSTEM_ADMINS_MANAGE_PERMISSION not in {"system.config.manage", "system.org.manage"}
        assert SYSTEM_ADMINS_MANAGE_PERMISSION != "system.admin.manage"


class TestPermissionBoundary:
    def test_org_admin_without_system_admin_is_forbidden_403(self, org_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_account(monkeypatch, _account())
        _capture_coarse(monkeypatch)
        resp = org_admin_client.put(_URL, json={"is_system_admin": True})
        assert resp.status_code == 403
        assert "system admin role" in resp.json()["detail"]

    def test_viewer_is_forbidden_403(self, viewer_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_account(monkeypatch, _account())
        _capture_coarse(monkeypatch)
        resp = viewer_client.put(_URL, json={"is_system_admin": True})
        assert resp.status_code == 403


class TestGrantAndRevoke:
    def test_grant_sets_flag_and_records_distinct_granted_event(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=False)
        _patch_account(monkeypatch, account, _membership(role="runner"))
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": True})

        assert resp.status_code == 200
        body = resp.json()
        assert body["is_system_admin"] is True
        assert body["org_role"] == "runner"
        assert account.is_system_admin is True
        assert inline_audit.await_count == 1
        kwargs = inline_audit.await_args.kwargs
        assert kwargs["event_type"] == "user_system_admin_granted"
        assert kwargs["org_id"] == _ORG_ID
        assert kwargs["actor_user_id"] == _ADMIN_ACCOUNT_ID
        assert kwargs["resource_type"] == "user"
        assert kwargs["resource_id"] == _TARGET_ID
        assert kwargs["payload_json"]["is_system_admin"] is True
        assert kwargs["payload_json"]["target_user_id"] == str(_TARGET_ID)
        assert outcomes["success"] == ["success"]
        assert not outcomes["error"]

    def test_revoke_clears_flag_and_records_distinct_revoked_event(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=True)
        _patch_account(monkeypatch, account, _membership(role="admin"))
        guard = AsyncMock()
        monkeypatch.setattr(admin, "assert_not_last_system_admin", guard)
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": False})

        assert resp.status_code == 200
        body = resp.json()
        assert body["is_system_admin"] is False
        assert account.is_system_admin is False
        guard.assert_awaited_once()
        assert guard.await_args.kwargs["target_account_id"] == _TARGET_ID
        kwargs = inline_audit.await_args.kwargs
        assert kwargs["event_type"] == "user_system_admin_revoked"
        assert kwargs["payload_json"]["is_system_admin"] is False
        assert outcomes["success"] == ["success"]

    def test_noop_update_records_nothing_and_allows_no_membership(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=True)
        monkeypatch.setattr(admin, "get_account_by_id", AsyncMock(return_value=account))
        monkeypatch.setattr(admin, "get_membership_by_account_and_org", AsyncMock(return_value=None))
        guard = AsyncMock()
        monkeypatch.setattr(admin, "assert_not_last_system_admin", guard)
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": True})

        assert resp.status_code == 200
        body = resp.json()
        assert body["is_system_admin"] is True
        assert not body["org_role"]
        assert guard.await_count == 0
        assert inline_audit.await_count == 0
        assert not outcomes["success"]
        assert not outcomes["error"]

    def test_non_boolean_body_is_rejected_422(self, system_admin_client: TestClient) -> None:
        resp = system_admin_client.put(_URL, json={"is_system_admin": "true"})
        assert resp.status_code == 422


class TestLastSystemAdminGuardWiring:
    def test_revoke_refusal_raises_422_and_records_error_outcome(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=True)
        _patch_account(monkeypatch, account)
        monkeypatch.setattr(
            admin,
            "assert_not_last_system_admin",
            AsyncMock(side_effect=LastSystemAdminLockoutError(reason="Cannot revoke the last system admin. Grant system admin to another user first.")),
        )
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": False})

        assert resp.status_code == 422
        assert resp.json()["detail"] == "Cannot revoke the last system admin. Grant system admin to another user first."
        assert account.is_system_admin is True
        assert inline_audit.await_count == 0
        assert not outcomes["success"]
        assert outcomes["error"] == ["error"]

    def test_self_revoke_of_last_system_admin_is_refused(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=True)
        account.id = _ADMIN_ACCOUNT_ID
        monkeypatch.setattr(admin, "get_account_by_id", AsyncMock(return_value=account))
        monkeypatch.setattr(admin, "get_membership_by_account_and_org", AsyncMock(return_value=_membership()))
        guard = AsyncMock(side_effect=LastSystemAdminLockoutError(reason="last system admin"))
        monkeypatch.setattr(admin, "assert_not_last_system_admin", guard)
        monkeypatch.setattr(admin, "append_audit_event", AsyncMock())
        _capture_coarse(monkeypatch)

        resp = system_admin_client.put(f"/api/v1/admin/users/{_ADMIN_ACCOUNT_ID}/system-admin", json={"is_system_admin": False})

        assert resp.status_code == 422
        guard.assert_awaited_once()
        assert guard.await_args.kwargs["target_account_id"] == _ADMIN_ACCOUNT_ID
        assert account.is_system_admin is True


class TestRefusals:
    def test_service_account_is_refused_409(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(kind="service")
        _patch_account(monkeypatch, account)
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": True})

        assert resp.status_code == 409
        assert "Service accounts" in resp.json()["detail"]
        assert account.is_system_admin is False
        assert inline_audit.await_count == 0
        assert outcomes["error"] == ["error"]

    def test_break_glass_account_is_refused_409(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_break_glass=True)
        _patch_account(monkeypatch, account)
        inline_audit = AsyncMock()
        monkeypatch.setattr(admin, "append_audit_event", inline_audit)
        outcomes = _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": False})

        assert resp.status_code == 409
        assert "Break-glass accounts" in resp.json()["detail"]
        assert inline_audit.await_count == 0
        assert outcomes["error"] == ["error"]

    def test_unknown_user_is_refused_404(self, system_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_account(monkeypatch, None)
        _capture_coarse(monkeypatch)

        resp = system_admin_client.put(_URL, json={"is_system_admin": True})

        assert resp.status_code == 404
        assert resp.json()["detail"] == "User not found"


class TestUsersListExposesPermissionFlag:
    def test_admin_users_list_includes_is_system_admin(self, org_admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        account = _account(is_system_admin=True)
        membership = _membership(role="admin")
        monkeypatch.setattr(admin, "_list_org_accounts", AsyncMock(return_value=([(account, membership)], 1)))

        resp = org_admin_client.get("/api/v1/admin/users")

        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1
        assert items[0]["is_system_admin"] is True
