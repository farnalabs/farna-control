"""An invitation enrolls an EXISTING account only with proof it is the holder's (FAR-3688)."""

import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from farna.api.dependencies import get_db_session
from farna.api.routes.auth import REFRESH_COOKIE
from farna.api.routes.auth import router as auth_router
from farna.auth.jwt import CLIENT_KIND_BROWSER, CLIENT_KIND_PROGRAMMATIC, create_access_token, create_refresh_token
from farna.auth.login_lockout import LockoutVerdict
from farna.auth.passwords import hash_password
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_SECRET = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_CURRENT = "old-weak"
_STRONG = "C0rr3ct-Horse-Battery"
_CURRENT_HASH = hash_password(_CURRENT)
_URL = "/api/v1/auth/accept-invite"
_MODULE = "farna.api.routes.auth"


def _account(*, password_hash: str | None = _CURRENT_HASH, active: bool = True) -> MagicMock:
    account = MagicMock()
    account.id = _ACCOUNT_ID
    account.email = "invited@example.com"
    account.auth_provider = "local"
    account.password_hash = password_hash
    account.active = active
    account.is_system_admin = False
    account.is_break_glass = False
    return account


class _Harness:
    def __init__(self, account: MagicMock, *, lockout_enabled: bool, verdict: LockoutVerdict) -> None:
        self.account = account
        self.invitation = MagicMock(id=uuid.uuid4(), organisation_id=_ORG_ID, email=account.email, org_role="runner")
        self.create_membership = AsyncMock()
        self.consume = AsyncMock(return_value=True)
        self.audit = AsyncMock()
        self.begin_attempt = AsyncMock(return_value=verdict)
        self.reset_failures = AsyncMock()
        self.limiter = MagicMock(record_failure=AsyncMock(), record_success=AsyncMock())
        self.lockout_enabled = lockout_enabled
        self.family_live = AsyncMock(return_value=True)

    def settings(self) -> Settings:
        return Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key=_SECRET,
            fernet_key=_SECRET,
            admin_password="testpass",
            redis_url="",
            auth_account_lockout_enabled=self.lockout_enabled,
        )


@contextmanager
def _harness(
    account: MagicMock,
    *,
    lockout_enabled: bool = True,
    verdict: LockoutVerdict | None = None,
) -> Iterator[tuple[TestClient, _Harness]]:
    harness = _Harness(account, lockout_enabled=lockout_enabled, verdict=verdict or LockoutVerdict(locked=False))
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)

    async def _session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[get_settings] = harness.settings
    app.dependency_overrides[get_db_session] = _session
    with patch.dict(
        f"{_MODULE}.__dict__",
        {
            "get_auth_rate_limiter": MagicMock(return_value=harness.limiter),
            "hash_invitation_token": MagicMock(return_value="hash"),
            "get_valid_by_token_hash": AsyncMock(return_value=harness.invitation),
            "set_rls_org": AsyncMock(),
            "get_account_by_email": AsyncMock(return_value=account),
            "get_membership_by_account_and_org": AsyncMock(return_value=None),
            "create_membership": harness.create_membership,
            "consume_invitation": harness.consume,
            "append_audit_event": harness.audit,
            "begin_login_attempt": harness.begin_attempt,
            "reset_account_failures": harness.reset_failures,
            "is_family_live": harness.family_live,
        },
    ):
        yield TestClient(app), harness


def _bearer(account_id: uuid.UUID, *, client_kind: str = CLIENT_KIND_BROWSER, org_id: str = "") -> dict[str, str]:
    token = create_access_token(
        "invited@example.com",
        _SECRET,
        organisation_id=org_id,
        account_id=str(account_id),
        org_role="runner" if org_id else "",
        ttl_minutes=5,
        client_kind=client_kind,
    )
    return {"Authorization": f"Bearer {token}"}


def _refresh_cookie(account_id: uuid.UUID) -> dict[str, str]:
    token = create_refresh_token(
        "invited@example.com",
        _SECRET,
        organisation_id="",
        account_id=str(account_id),
        org_role="",
        token_family=str(uuid.uuid4()),
        token_sequence=0,
        ttl_hours=1,
        client_kind=CLIENT_KIND_BROWSER,
    )
    return {"Cookie": f"{REFRESH_COOKIE}={token}"}


def _session(account_id: uuid.UUID, *, org_id: str = "") -> dict[str, str]:
    return {**_bearer(account_id, org_id=org_id), **_refresh_cookie(account_id)}


def _post(client: TestClient, password: str, headers: dict[str, str] | None = None) -> object:
    return client.post(_URL, json={"token": "tok", "password": password}, headers=headers or {})


def _assert_refused(harness: _Harness, reason: str) -> None:
    harness.create_membership.assert_not_awaited()
    harness.consume.assert_not_awaited()
    harness.limiter.record_failure.assert_awaited_once()
    assert harness.audit.await_args.kwargs["event_type"] == "invite_refused"
    assert harness.audit.await_args.kwargs["payload_json"]["reason"] == reason


def test_existing_account_requires_its_current_password() -> None:
    with _harness(_account()) as (client, harness):
        response = _post(client, _STRONG)

    assert response.status_code == 403
    _assert_refused(harness, "password_mismatch")
    harness.begin_attempt.assert_awaited_once()
    harness.reset_failures.assert_not_awaited()


def test_current_password_is_accepted_even_below_todays_strength_rules() -> None:
    with _harness(_account()) as (client, harness):
        response = _post(client, _CURRENT)

    assert response.status_code == 200
    assert response.json()["existing_account"] is True
    assert harness.account.password_hash == _CURRENT_HASH
    harness.reset_failures.assert_awaited_once()
    harness.create_membership.assert_awaited_once()


def test_current_password_is_accepted_with_account_lockout_disabled() -> None:
    with _harness(_account(), lockout_enabled=False) as (client, harness):
        response = _post(client, _CURRENT)

    assert response.status_code == 200
    harness.begin_attempt.assert_not_awaited()
    harness.reset_failures.assert_not_awaited()


def test_signed_in_session_of_the_account_is_proof() -> None:
    with _harness(_account()) as (client, harness):
        response = _post(client, _STRONG, _session(_ACCOUNT_ID))

    assert response.status_code == 200
    assert harness.account.password_hash == _CURRENT_HASH
    harness.begin_attempt.assert_not_awaited()


@pytest.mark.parametrize(
    "headers",
    [
        _session(uuid.uuid4()),
        {**_bearer(_ACCOUNT_ID, client_kind=CLIENT_KIND_PROGRAMMATIC), **_refresh_cookie(_ACCOUNT_ID)},
        {**_bearer(_ACCOUNT_ID), **_refresh_cookie(uuid.uuid4())},
        _bearer(_ACCOUNT_ID),
        _refresh_cookie(_ACCOUNT_ID),
        {"Authorization": "Bearer not-a-token", **_refresh_cookie(_ACCOUNT_ID)},
        {**_bearer(_ACCOUNT_ID), "Cookie": f"{REFRESH_COOKIE}=not-a-token"},
        {"Authorization": "Basic abc", **_refresh_cookie(_ACCOUNT_ID)},
    ],
    ids=["other-account", "programmatic", "mismatched-cookie", "no-cookie", "cookie-only", "garbage-bearer", "garbage-cookie", "not-bearer"],
)
def test_other_credentials_are_not_proof(headers: dict[str, str]) -> None:
    with _harness(_account()) as (client, harness):
        response = _post(client, _STRONG, headers)

    assert response.status_code == 403
    harness.create_membership.assert_not_awaited()


def test_signed_out_session_is_not_proof() -> None:
    with _harness(_account()) as (client, harness):
        harness.family_live.return_value = False
        response = _post(client, _STRONG, _session(_ACCOUNT_ID))

    assert response.status_code == 403
    harness.create_membership.assert_not_awaited()


@pytest.mark.parametrize("rejected", [True, False], ids=["membership-revoked", "membership-live"])
def test_org_session_goes_through_normal_session_validation(rejected: bool) -> None:
    validate = AsyncMock(side_effect=HTTPException(status_code=401) if rejected else None)
    with (
        _harness(_account()) as (client, _),
        patch(f"{_MODULE}.get_current_tenant_user", new=validate),
    ):
        response = _post(client, _STRONG, _session(_ACCOUNT_ID, org_id=str(_ORG_ID)))

    assert response.status_code == (403 if rejected else 200)
    validate.assert_awaited_once()


def test_inactive_account_session_is_not_proof() -> None:
    with _harness(_account(active=False)) as (client, harness):
        response = _post(client, _CURRENT, _session(_ACCOUNT_ID))

    assert response.status_code == 403
    harness.create_membership.assert_not_awaited()


def test_passwordless_account_cannot_be_claimed_with_a_new_password() -> None:
    with _harness(_account(password_hash=None)) as (client, harness):
        response = _post(client, _STRONG)

    assert response.status_code == 403
    assert harness.account.password_hash is None
    _assert_refused(harness, "sign_in_required")


def test_signed_in_passwordless_account_must_still_choose_a_strong_password() -> None:
    with _harness(_account(password_hash=None)) as (client, harness):
        response = _post(client, "weak", _session(_ACCOUNT_ID))

    assert response.status_code == 422
    assert harness.account.password_hash is None
    harness.limiter.record_failure.assert_awaited_once()


def test_locked_account_is_refused_before_the_password_is_checked() -> None:
    verdict = LockoutVerdict(locked=True, retry_after_seconds=42)
    with _harness(_account(), verdict=verdict) as (client, harness):
        response = _post(client, _CURRENT)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "42"
    _assert_refused(harness, "account_locked")


def test_lockout_that_this_attempt_triggers_is_audited() -> None:
    verdict = LockoutVerdict(locked=True, retry_after_seconds=60, lockout_triggered=True)
    lockout_audit = AsyncMock()
    with (
        _harness(_account(), verdict=verdict) as (client, _),
        patch(f"{_MODULE}._audit_account_lockout_fail_open", new=lockout_audit),
    ):
        response = _post(client, _STRONG)

    assert response.status_code == 429
    lockout_audit.assert_awaited_once()


def test_refusal_without_a_rate_limiter_still_refuses() -> None:
    with _harness(_account()) as (client, harness), patch(f"{_MODULE}.get_auth_rate_limiter", return_value=None):
        response = _post(client, _STRONG)

    assert response.status_code == 403
    harness.create_membership.assert_not_awaited()


def test_weak_password_for_a_new_account_without_a_rate_limiter_is_422() -> None:
    with (
        _harness(_account()) as (client, _),
        patch(f"{_MODULE}.get_account_by_email", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.get_auth_rate_limiter", return_value=None),
    ):
        response = _post(client, "weak")

    assert response.status_code == 422


def test_refusal_survives_an_audit_failure() -> None:
    with _harness(_account()) as (client, harness):
        harness.audit.side_effect = RuntimeError("audit down")
        response = _post(client, _STRONG)

    assert response.status_code == 403


def test_break_glass_account_cannot_be_enrolled() -> None:
    account = _account()
    account.is_break_glass = True
    with _harness(account) as (client, harness):
        response = _post(client, _CURRENT)

    assert response.status_code == 400
    harness.create_membership.assert_not_awaited()
