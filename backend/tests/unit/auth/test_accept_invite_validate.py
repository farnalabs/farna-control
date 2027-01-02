"""Tests for POST /api/v1/auth/accept-invite/validate (FAR-3325).

The route is a READ-ONLY, pre-auth probe: it answers WHY an invite token is
unusable without consuming it. These tests drive the real route through the
app, mirroring ``tests/unit/auth/test_accept_invite.py``'s fixture shape.
"""

import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.routes.auth import router as auth_router
from farna.core.rate_limiter import AuthRateLimiter
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
# A normal tenant id: the all-zeros/000001 ids are the system/registry sentinels,
# which `is_login_active_org` deliberately treats as not login-active.
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_INVITATION_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_ORG_NAME = "Acme Corp"
_STRONG_PASSWORD = "C0rr3ct-Horse-Battery"


def _override(admin_password: str = "testpass") -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password=admin_password,
        auth_rate_limit_enabled=False,
        redis_url="",
    )


def _make_invitation(
    *,
    consumed_at: datetime | None = None,
    revoked_at: datetime | None = None,
    expires_in_seconds: int = 3 * 24 * 3600,
) -> MagicMock:
    invitation = MagicMock()
    invitation.id = _INVITATION_ID
    invitation.organisation_id = _ORG_ID
    invitation.email = "invited@example.com"
    invitation.display_name = "Invited User"
    invitation.org_role = "runner"
    invitation.consumed_at = consumed_at
    invitation.revoked_at = revoked_at
    invitation.expires_at = datetime.now(UTC) + timedelta(seconds=expires_in_seconds)
    return invitation


def _make_organisation(
    name: str = _ORG_NAME,
    *,
    status: str = "active",
    deleted_at: datetime | None = None,
) -> MagicMock:
    """An org row shaped so ``is_login_active_org`` can judge it."""
    organisation = MagicMock()
    organisation.id = _ORG_ID
    organisation.name = name
    organisation.status = status
    organisation.deleted_at = deleted_at
    return organisation


@pytest.fixture(autouse=True)
def _set_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/test")
    monkeypatch.setenv("SECRET_KEY", _VALID_32)
    monkeypatch.setenv("FERNET_KEY", _VALID_32)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _stub_audit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``audited_system(...)`` probe dependency writes its event on a fresh
    ``audit_session`` (a real engine — no database in the unit tier), so stub that
    seam; the dependency itself still runs."""
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncMock, None]:
        yield session

    monkeypatch.setattr("farna.core.audit_coverage._shared_session_factory", lambda: _factory)


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=None)
    nested.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=nested)
    result_mock = MagicMock()
    result_mock.scalar_one_or_none.return_value = None
    scalars_mock = MagicMock()
    scalars_mock.all.return_value = []
    result_mock.scalars.return_value = scalars_mock
    session.execute.return_value = result_mock
    return session


@pytest.fixture
def app() -> FastAPI:
    _app = FastAPI()
    _app.include_router(auth_router)
    return _app


@pytest.fixture
def client(mock_session: AsyncMock, app: FastAPI) -> AsyncGenerator[TestClient, None]:
    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _override
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _validate_patches(
    invitation: MagicMock | None,
    *,
    organisation: MagicMock | None = None,
) -> dict[str, object]:
    """Patch the non-locking lookup, token hash, and the org read."""
    return {
        "hash_invitation_token": MagicMock(return_value=_VALID_32),
        "get_by_token_hash": AsyncMock(return_value=invitation),
        "get_organisation": AsyncMock(return_value=organisation),
    }


def _post(client: TestClient) -> object:
    return client.post("/api/v1/auth/accept-invite/validate", json={"token": "secret-invite-token"})


def _fake_probe_limiter(*, allowed: bool = True, retry_after: int = 0) -> MagicMock:
    """A stand-in for the probe's OWN budget — never the login / accept one."""
    limiter = MagicMock()
    limiter.check_login = AsyncMock(return_value=(allowed, retry_after))
    limiter.record_failure = AsyncMock()
    limiter.record_success = AsyncMock()
    return limiter


def _assert_no_identity_leak(body: dict[str, object]) -> None:
    assert "email" not in body
    assert "organisation_name" not in body


class TestValidateStates:
    def test_valid_reports_email_and_organisation_name(self, client: TestClient) -> None:
        invitation = _make_invitation()
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "valid"
        assert body["email"] == "invited@example.com"
        assert body["organisation_name"] == _ORG_NAME

    def test_expired(self, client: TestClient) -> None:
        invitation = _make_invitation(expires_in_seconds=-60)
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "expired"
        _assert_no_identity_leak(body)

    def test_used(self, client: TestClient) -> None:
        invitation = _make_invitation(consumed_at=datetime.now(UTC) - timedelta(days=1))
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "used"
        _assert_no_identity_leak(body)

    def test_revoked(self, client: TestClient) -> None:
        invitation = _make_invitation(revoked_at=datetime.now(UTC) - timedelta(days=1))
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "revoked"
        _assert_no_identity_leak(body)

    def test_not_found(self, client: TestClient) -> None:
        with patch.dict("farna.api.routes.auth.__dict__", _validate_patches(None)):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "not_found"
        _assert_no_identity_leak(body)

    def test_live_invitation_with_missing_organisation_reports_not_found(self, client: TestClient) -> None:
        """An invitation whose org row is gone leaves no usable invitation."""
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(_make_invitation(), organisation=None),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "not_found"
        _assert_no_identity_leak(body)

    @pytest.mark.parametrize(
        "organisation",
        [
            pytest.param(_make_organisation(deleted_at=datetime.now(UTC) - timedelta(days=1)), id="soft-deleted"),
            pytest.param(_make_organisation(status="suspended"), id="suspended"),
        ],
    )
    def test_live_invitation_for_an_inactive_organisation_reports_not_found(self, client: TestClient, organisation: MagicMock) -> None:
        """An org nobody can sign in to is not a usable invitation.

        ``get_organisation`` does not filter ``deleted_at``/``status``, so a bare
        "the row is missing" guard never fires for a real organisation: a
        soft-deleted one would report ``valid`` and disclose the invited email.
        The guard is the login surface's own active-org predicate.
        """
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(_make_invitation(), organisation=organisation),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "not_found"
        _assert_no_identity_leak(body)


class TestValidateNaiveExpiry:
    """SQLite does not round-trip ``DateTime(timezone=True)``, so ``expires_at``
    arrives naive there. The route normalises a naive value to UTC before
    comparing; these cases exercise that branch in both directions."""

    def test_naive_future_expires_at_reports_valid(self, client: TestClient) -> None:
        invitation = _make_invitation()
        # Naive ON PURPOSE (the SQLite shape): build it from an aware value so
        # the test-style scanner's naive datetime.now() ban still holds.
        invitation.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        assert resp.json()["state"] == "valid"

    def test_naive_past_expires_at_reports_expired(self, client: TestClient) -> None:
        invitation = _make_invitation()
        invitation.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=60)
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        assert resp.json()["state"] == "expired"


class TestValidatePrecedence:
    def test_consumed_and_expired_reports_used(self, client: TestClient) -> None:
        invitation = _make_invitation(
            consumed_at=datetime.now(UTC) - timedelta(days=1),
            expires_in_seconds=-60,
        )
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "used"

    def test_revoked_and_expired_reports_revoked(self, client: TestClient) -> None:
        invitation = _make_invitation(
            revoked_at=datetime.now(UTC) - timedelta(days=1),
            expires_in_seconds=-60,
        )
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "revoked"

    def test_consumed_and_revoked_reports_used(self, client: TestClient) -> None:
        invitation = _make_invitation(
            consumed_at=datetime.now(UTC) - timedelta(days=1),
            revoked_at=datetime.now(UTC) - timedelta(hours=1),
        )
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "used"


class TestValidateReadOnly:
    def test_does_not_consume_or_move_expiry_and_token_stays_acceptable(self, client: TestClient) -> None:
        invitation = _make_invitation()
        original_expires_at = invitation.expires_at
        consume = AsyncMock(return_value=True)
        account = MagicMock()
        account.id = uuid.UUID("00000000-0000-0000-0000-000000000002")
        account.auth_provider = "local"
        account.password_hash = None
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            {
                **_validate_patches(invitation, organisation=_make_organisation()),
                # Accept-path surface: the follow-up redemption must still work.
                "get_valid_by_token_hash": AsyncMock(return_value=invitation),
                "consume_invitation": consume,
                "set_rls_org": AsyncMock(),
                "append_audit_event": AsyncMock(),
                "validate_password_strength": MagicMock(),
                "get_account_by_email": AsyncMock(return_value=None),
                "create_account": AsyncMock(return_value=account),
                "get_membership_by_account_and_org": AsyncMock(return_value=None),
                "create_membership": AsyncMock(return_value=MagicMock()),
            },
        ):
            resp = _post(client)
            # A follow-up accept proves the probe left the invitation redeemable.
            accept_resp = client.post(
                "/api/v1/auth/accept-invite",
                json={"token": "secret-invite-token", "password": _STRONG_PASSWORD},
            )

        assert resp.json()["state"] == "valid"
        assert invitation.expires_at == original_expires_at
        # The probe never touched consumption within its own request; only the
        # explicit accept that followed did.
        assert consume.await_count == 1
        assert accept_resp.status_code == 200

    def test_uses_the_non_locking_lookup_inside_the_bootstrap_grant(self, client: TestClient) -> None:
        invitation = _make_invitation()
        order: list[str] = []
        locking_lookup = AsyncMock(return_value=invitation)

        async def _set_grant(*_args: object, **_kwargs: object) -> None:
            order.append("set")

        async def _clear_grant(*_args: object, **_kwargs: object) -> None:
            order.append("clear")

        async def _lookup(*_args: object, **_kwargs: object) -> MagicMock:
            order.append("lookup")
            return invitation

        with (
            patch.dict(
                "farna.api.routes.auth.__dict__",
                {
                    **_validate_patches(invitation, organisation=_make_organisation()),
                    "get_by_token_hash": _lookup,
                    "get_valid_by_token_hash": locking_lookup,
                },
            ),
            patch("farna.db.rls.set_rls_bootstrap_context", new=_set_grant),
            patch("farna.db.rls.clear_rls_bootstrap_context", new=_clear_grant),
        ):
            resp = _post(client)

        assert resp.status_code == 200
        assert order == ["set", "lookup", "clear"], f"the grant must wrap exactly the pinned lookup, got {order}"
        locking_lookup.assert_not_awaited()


class TestValidatePreAuthAndRateLimit:
    def test_reachable_without_authorization_header(self, client: TestClient) -> None:
        invitation = _make_invitation()
        with patch.dict(
            "farna.api.routes.auth.__dict__",
            _validate_patches(invitation, organisation=_make_organisation()),
        ):
            resp = client.post(
                "/api/v1/auth/accept-invite/validate",
                json={"token": "secret-invite-token"},
                headers={},
            )

        assert resp.status_code == 200

    def test_unusable_token_records_a_rate_limit_failure_on_the_probe_budget(self, client: TestClient) -> None:
        probe_limiter = _fake_probe_limiter()
        with (
            patch.dict("farna.api.routes.auth.__dict__", _validate_patches(None)),
            patch("farna.api.routes.auth.get_invite_validate_rate_limiter", return_value=probe_limiter),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "not_found"
        probe_limiter.record_failure.assert_awaited_once_with(ANY)

    def test_valid_token_records_no_failure_and_clears_nothing(self, client: TestClient) -> None:
        probe_limiter = _fake_probe_limiter()
        with (
            patch.dict(
                "farna.api.routes.auth.__dict__",
                _validate_patches(_make_invitation(), organisation=_make_organisation()),
            ),
            patch("farna.api.routes.auth.get_invite_validate_rate_limiter", return_value=probe_limiter),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "valid"
        probe_limiter.record_failure.assert_not_awaited()
        probe_limiter.record_success.assert_not_awaited()

    def test_probe_never_reaches_the_login_rate_limiter(self, client: TestClient) -> None:
        """FAR-3325: the probe must not read OR write the login / accept budget.

        The defect this replaces: every unusable probe recorded a failure on the
        shared auth limiter, so repeatedly reloading an expired link (or several
        of them behind one NAT IP) pushed that IP into the LOGIN lockout. The
        login accessor is made a hard failure here, so any future re-coupling
        fails loudly instead of quietly consuming someone's sign-in budget.
        """
        login_limiter = MagicMock(side_effect=AssertionError("the probe must not touch the login rate limiter"))
        with (
            patch.dict("farna.api.routes.auth.__dict__", _validate_patches(None)),
            patch("farna.api.routes.auth.get_auth_rate_limiter", login_limiter),
            patch("farna.api.routes.auth.get_invite_validate_rate_limiter", return_value=_fake_probe_limiter()),
        ):
            resp = _post(client)

        assert resp.json()["state"] == "not_found"
        login_limiter.assert_not_called()

    def test_probe_refused_once_its_own_budget_is_exhausted(self, client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
        """The probe is still bounded: a 429 with ``Retry-After``, not unlimited."""
        probe_limiter = _fake_probe_limiter(allowed=False, retry_after=42)
        with (
            patch.dict(
                "farna.api.routes.auth.__dict__",
                _validate_patches(_make_invitation(), organisation=_make_organisation()),
            ),
            patch("farna.api.routes.auth.get_invite_validate_rate_limiter", return_value=probe_limiter),
            caplog.at_level(logging.WARNING, logger="farna.api.routes.auth"),
        ):
            resp = _post(client)

        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "42"
        assert "auth.accept_invite_validate.rate_limited" in caplog.text
        probe_limiter.record_failure.assert_not_awaited()

    async def test_many_unusable_probes_never_lock_the_ip_out_of_login(self, client: TestClient) -> None:
        """FAR-3325 prove-the-fix: a probe burst cannot consume the login budget.

        Both buckets are the REAL limiter on one fakeredis server, so this fails
        if the route ever records its failures on the login namespace again: the
        login bucket's ``check_login`` (what ``AuthRateLimitMiddleware`` asks
        before a sign-in) must still allow the IP after far more unusable probes
        than its own budget tolerates — while the probe itself is refused.
        """
        redis_client = FakeAsyncRedis(decode_responses=False)
        login_limiter = AuthRateLimiter(redis_client=redis_client, prefix="auth_ratelimit:", max_attempts=3, window_s=60)
        probe_limiter = AuthRateLimiter(redis_client=redis_client, prefix="invite_validate_ratelimit:", max_attempts=3, window_s=60)
        statuses: list[int] = []
        try:
            with (
                patch.dict("farna.api.routes.auth.__dict__", _validate_patches(None)),
                patch("farna.api.routes.auth.get_invite_validate_rate_limiter", return_value=probe_limiter),
                patch("farna.api.routes.auth.get_auth_rate_limiter", return_value=login_limiter),
            ):
                for _ in range(10):
                    statuses.append(_post(client).status_code)
            login_allowed, login_retry_after = await login_limiter.check_login("203.0.113.9")
        finally:
            await redis_client.aclose()

        assert statuses[0] == 200, statuses
        assert 429 in statuses, f"the probe must be bounded, got {statuses}"
        assert login_allowed is True, "a probe burst consumed the login lockout budget"
        assert login_retry_after == 0
