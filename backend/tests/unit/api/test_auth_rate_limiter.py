"""Unit tests for AuthRateLimiter and AuthRateLimitMiddleware."""

import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import RETRY_AFTER_HEADER
from farna.api.dependencies import _get_engine, get_db_session
from farna.api.middleware.rate_limiter import AuthRateLimitMiddleware
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.api.routes.auth import router as auth_router
from farna.core.rate_limiter import AuthRateLimiter
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.rate_limiter.helpers import make_redis_client


def _problem_type(problem_type: ProblemType) -> str:
    return ProblemDetail.from_type(problem_type=problem_type, detail="probe").type


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
        ratelimit_bypass_token="test-bypass",
    )


class TestComputeBackoff:
    @pytest.mark.parametrize(
        ("failures", "expected"),
        [
            (10, 60),
            (20, 120),
            (30, 240),
            (40, 480),
            (50, 960),
            (100, 3600),
            (200, 3600),
        ],
    )
    def test_backoff_values(self, failures: int, expected: int) -> None:
        limiter = AuthRateLimiter(redis_client=MagicMock(), max_attempts=10, window_s=60)
        assert limiter._compute_backoff(failures) == expected

    def test_requires_a_redis_client(self) -> None:
        with pytest.raises(ValueError, match="requires a Redis client"):
            AuthRateLimiter(redis_client=None)


class TestAuthRateLimiterWithMockRedis:
    @pytest.fixture
    def mock_redis(self):
        return MagicMock()

    @pytest.fixture
    def limiter(self, mock_redis) -> AuthRateLimiter:
        return AuthRateLimiter(redis_client=mock_redis, max_attempts=10, window_s=60)

    async def test_check_login_allows_when_under_limit(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 5))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_check_login_allows_under_max_attempts(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 9))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        for _ in range(9):
            await limiter.record_failure("1.2.3.4")
        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_check_login_blocks_when_over_limit(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.setex = AsyncMock()
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 10))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        for _ in range(10):
            await limiter.record_failure("1.2.3.4")
        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is False
        assert retry_after == 60

    async def test_record_failure_increments_counter(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        mock_redis.setex = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(side_effect=[(None, 2), (None, 10)])
        mock_redis.pipeline = MagicMock(return_value=pipe)

        await limiter.record_failure("1.2.3.4")
        await limiter.record_failure("1.2.3.4")
        allowed, _ = await limiter.check_login("1.2.3.4")
        assert allowed is True
        for _ in range(8):
            await limiter.record_failure("1.2.3.4")
        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is False
        assert retry_after == 60

    async def test_record_success_resets_counter(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.setex = AsyncMock()
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(side_effect=[(None, 10), (None, 0)])
        mock_redis.pipeline = MagicMock(return_value=pipe)
        mock_redis.pipeline.return_value = pipe

        for _ in range(10):
            await limiter.record_failure("1.2.3.4")
        allowed, _ = await limiter.check_login("1.2.3.4")
        assert allowed is False

        pipe2 = MagicMock()
        pipe2.delete = MagicMock(return_value=pipe2)
        pipe2.execute = AsyncMock(return_value=(True, True))
        mock_redis.pipeline = MagicMock(return_value=pipe2)

        await limiter.record_success("1.2.3.4")
        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_ips_are_independent(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.setex = AsyncMock()
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(side_effect=[(None, 10), (None, 0)])
        mock_redis.pipeline = MagicMock(return_value=pipe)

        for _ in range(10):
            await limiter.record_failure("1.2.3.4")
        blocked, _ = await limiter.check_login("1.2.3.4")
        assert blocked is False

        allowed, _ = await limiter.check_login("5.6.7.8")
        assert allowed is True

    async def test_lockout_persists_across_checks(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(side_effect=[-2, 45])
        mock_redis.setex = AsyncMock()
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 10))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        for _ in range(10):
            await limiter.record_failure("1.2.3.4")
        blocked1, _retry1 = await limiter.check_login("1.2.3.4")
        assert blocked1 is False
        blocked2, retry2 = await limiter.check_login("1.2.3.4")
        assert blocked2 is False
        assert retry2 > 0


class TestAuthRateLimiterRedis:
    @pytest.fixture
    def mock_redis(self):
        return MagicMock()

    @pytest.fixture
    def limiter(self, mock_redis):
        return AuthRateLimiter(redis_client=mock_redis, max_attempts=10, window_s=60)

    async def test_check_login_allows_when_under_limit(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 5))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_check_login_blocks_when_over_limit(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.setex = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 10))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is False
        assert retry_after == 60

    async def test_check_login_escalates_backoff_and_writes_lockout(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=-2)
        mock_redis.setex = AsyncMock()
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(None, 25))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        allowed, retry_after = await limiter.check_login("1.2.3.4")

        assert allowed is False
        assert retry_after == 120
        mock_redis.setex.assert_awaited_once_with("auth_ratelimit:lockout:1.2.3.4", 120, "1")

    async def test_active_lockout_returns_ttl(self, limiter, mock_redis) -> None:
        mock_redis.ttl = AsyncMock(return_value=45)

        allowed, retry_after = await limiter.check_login("1.2.3.4")
        assert allowed is False
        assert retry_after == 45

    async def test_record_failure_adds_to_sorted_set(self, limiter, mock_redis) -> None:
        mock_redis.zadd = AsyncMock()
        mock_redis.expire = AsyncMock()

        await limiter.record_failure("1.2.3.4")

        mock_redis.zadd.assert_awaited_once()
        mock_redis.expire.assert_awaited_once()

    async def test_record_success_deletes_keys(self, limiter, mock_redis) -> None:
        pipe = MagicMock()
        pipe.delete = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=(True, True))
        mock_redis.pipeline = MagicMock(return_value=pipe)

        await limiter.record_success("1.2.3.4")

        pipe.delete.assert_any_call("auth_ratelimit:1.2.3.4")
        pipe.delete.assert_any_call("auth_ratelimit:lockout:1.2.3.4")
        pipe.execute.assert_awaited_once()


def _make_app(rate_limiter: AuthRateLimiter | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/api/v1/auth/login")
    async def login():
        return {"access_token": "mock", "refresh_token": "mock"}

    app.add_middleware(
        AuthRateLimitMiddleware,
        settings=_make_settings(),
        rate_limiter=rate_limiter,
    )
    return app


class TestAuthRateLimitMiddleware:
    def test_get_request_not_rate_limited(self):
        app = _make_app()
        with TestClient(app) as client:
            resp = client.get("/health")
        assert resp.status_code == 200

    def test_login_allowed_when_under_limit(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(True, 0))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post("/api/v1/auth/login")
        assert resp.status_code == 200

    def test_login_returns_429_when_rate_limited(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 120))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post("/api/v1/auth/login")
        assert resp.status_code == 429
        body = resp.json()
        assert body["type"] == "urn:problem:modulo:rate_limited"

    def test_retry_after_header_present_on_429(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 60))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post("/api/v1/auth/login")
        assert resp.status_code == 429
        assert resp.headers.get("Retry-After") == "60"

    def test_bypass_token_skips_rate_limit(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 120))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/login",
                headers={"FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN": "test-bypass"},
            )
        assert resp.status_code == 200
        mock_limiter.check_login.assert_not_called()

    def test_wrong_bypass_token_does_not_skip(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 120))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/login",
                headers={"FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN": "wrong-token"},
            )
        assert resp.status_code == 429

    def test_non_auth_path_not_rate_limited(self):
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 120))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.get("/health")
        assert resp.status_code == 200
        mock_limiter.check_login.assert_not_called()

    def test_bypass_token_compared_via_constant_time_helper(self, monkeypatch):
        """Bypass header must be routed through the constant-time comparison helper."""
        import hmac

        from farna.api.middleware import rate_limiter as rate_limiter_module

        seen: list[tuple[str, str]] = []

        def fake_match(token: str, bypass: str) -> bool:
            seen.append((token, bypass))
            return hmac.compare_digest(token, bypass)

        monkeypatch.setattr(rate_limiter_module, "_matches_bypass_token", fake_match)
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(return_value=(False, 120))
        app = _make_app(rate_limiter=mock_limiter)
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/login",
                headers={"FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN": "test-bypass"},
            )
        assert resp.status_code == 200
        mock_limiter.check_login.assert_not_called()
        assert seen == [("test-bypass", "test-bypass")]


class TestAuthRateLimitRedisUnavailable:
    @pytest.mark.parametrize("error_type", [RedisConnectionError, RedisTimeoutError, OSError])
    def test_middleware_denies_with_503_and_never_runs_the_handler(
        self,
        error_type: type[Exception],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_limiter = MagicMock(spec=AuthRateLimiter)
        mock_limiter.check_login = AsyncMock(side_effect=error_type("Error 111. Connection refused."))
        calls: list[str] = []
        app = FastAPI()

        @app.post("/api/v1/auth/login")
        async def login():
            calls.append("login")
            return {"access_token": "mock"}

        app.add_middleware(
            AuthRateLimitMiddleware,
            settings=_make_settings(),
            rate_limiter=mock_limiter,
        )
        with (
            caplog.at_level(logging.INFO, logger="farna.api.middleware.rate_limiter"),
            TestClient(app) as client,
        ):
            resp = client.post("/api/v1/auth/login")

        assert resp.status_code == 503
        assert resp.json()["type"] == _problem_type(ProblemType.SERVICE_UNAVAILABLE)
        assert resp.headers[RETRY_AFTER_HEADER] == "15"
        assert not calls
        unavailable = [record for record in caplog.records if record.getMessage() == "auth_ratelimit.unavailable"]
        assert len(unavailable) == 1
        assert unavailable[0].dependency == "redis"
        assert unavailable[0].operation == "check_login"
        assert unavailable[0].ip == "testclient"
        assert unavailable[0].exc_info is not None
        mock_limiter.check_login.assert_awaited_once()


class TestInviteValidateBudgetIsolation:
    """FAR-3325: the invite-token probe gets its OWN budget, never the login one."""

    @staticmethod
    def _reset_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.api.middleware import rate_limiter as rate_limiter_module

        monkeypatch.setattr(rate_limiter_module, "_auth_rate_limiter", None)
        monkeypatch.setattr(rate_limiter_module, "_invite_validate_rate_limiter", None)

    def test_probe_budget_is_built_on_a_separate_key_namespace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The two buckets share a budget shape but never a Redis key space."""
        from redis.asyncio import Redis

        from farna.api.middleware.rate_limiter import get_auth_rate_limiter, get_invite_validate_rate_limiter

        self._reset_limiters(monkeypatch)
        monkeypatch.setattr(Redis, "from_url", staticmethod(lambda *_args, **_kwargs: MagicMock()))
        settings = _make_settings().model_copy(update={"redis_url": "redis://localhost:6379/0", "auth_rate_limit_enabled": True})

        login = get_auth_rate_limiter(settings)
        probe = get_invite_validate_rate_limiter(settings)

        assert login is not None
        assert probe is not None
        assert login is not probe
        assert login._prefix == "auth_ratelimit:"
        assert probe._prefix == "invite_validate_ratelimit:"
        # Same configured budget: the probe is bounded, just elsewhere.
        assert probe._max_attempts == login._max_attempts
        assert probe._window_s == login._window_s

    async def test_exhausting_the_probe_bucket_leaves_the_login_budget_intact(self) -> None:
        """A burst on the probe bucket cannot lock an IP out of signing in."""
        from fakeredis import FakeAsyncRedis

        redis_client = FakeAsyncRedis(decode_responses=False)
        login = AuthRateLimiter(redis_client=redis_client, prefix="auth_ratelimit:", max_attempts=3, window_s=60)
        probe = AuthRateLimiter(redis_client=redis_client, prefix="invite_validate_ratelimit:", max_attempts=3, window_s=60)
        try:
            for _ in range(10):
                await probe.record_failure("203.0.113.7")

            probe_allowed, probe_retry_after = await probe.check_login("203.0.113.7")
            login_allowed, login_retry_after = await login.check_login("203.0.113.7")
        finally:
            await redis_client.aclose()

        assert probe_allowed is False, "the probe must still be bounded"
        assert probe_retry_after > 0
        assert login_allowed is True, "probe failures consumed the login lockout budget"
        assert login_retry_after == 0

    def test_probe_budget_is_a_singleton(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One bucket per process, like the login budget (no per-request client)."""
        from redis.asyncio import Redis

        from farna.api.middleware import rate_limiter as rate_limiter_module

        self._reset_limiters(monkeypatch)
        monkeypatch.setattr(Redis, "from_url", staticmethod(lambda *_args, **_kwargs: MagicMock()))
        settings = _make_settings().model_copy(update={"redis_url": "redis://localhost:6379/0", "auth_rate_limit_enabled": True})

        first = rate_limiter_module.get_invite_validate_rate_limiter(settings)
        second = rate_limiter_module.get_invite_validate_rate_limiter(settings)

        assert first is second
        assert first is not None

    def test_probe_budget_is_absent_when_auth_rate_limiting_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Degrades exactly like the login budget: no Redis, no bound from here."""
        from farna.api.middleware.rate_limiter import get_invite_validate_rate_limiter

        self._reset_limiters(monkeypatch)
        settings = _make_settings().model_copy(update={"auth_rate_limit_enabled": False})

        assert get_invite_validate_rate_limiter(settings) is None

    def test_probe_budget_is_absent_when_redis_is_unconfigured(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        """No REDIS_URL: the probe is unbounded here, exactly like the login budget.

        The warning names the PROBE namespace, so a degraded probe bucket is not
        mistaken for a degraded login bucket in the logs.
        """
        import logging

        from farna.api.middleware.rate_limiter import get_invite_validate_rate_limiter

        self._reset_limiters(monkeypatch)
        settings = _make_settings().model_copy(update={"redis_url": "", "auth_rate_limit_enabled": True})

        with caplog.at_level(logging.WARNING, logger="farna.api.middleware.rate_limiter"):
            assert get_invite_validate_rate_limiter(settings) is None

        assert "invite_validate_ratelimit.no_redis_url" in caplog.text


def _route_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
        auth_rate_limit_enabled=True,
        auth_account_lockout_enabled=False,
    )


@pytest.fixture
def stub_audit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncMock, None]:
        yield session

    monkeypatch.setattr("farna.core.audit_coverage._shared_session_factory", lambda: _factory)


def _mock_db_session() -> AsyncMock:
    return configure_mock_session(AsyncMock(spec=AsyncSession), allow_empty_execute=True)


def _route_app(session: AsyncMock, settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(auth_router)

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    return app


def _unreachable_redis_limiter(error: Exception | None = None) -> AuthRateLimiter:
    client = make_redis_client(auth=True)
    down = error or RedisConnectionError("Error 111. Connection refused.")
    client.ttl = AsyncMock(side_effect=down)
    client.zadd = AsyncMock(side_effect=down)
    client.pipeline.return_value.execute = AsyncMock(side_effect=down)
    return AuthRateLimiter(redis_client=client, max_attempts=10, window_s=60)


def _unavailable_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == "auth_ratelimit.unavailable"]


def test_wrong_password_still_401s_when_record_failure_cannot_reach_redis(
    stub_audit_session: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_db_session()
    app = _route_app(session, _route_settings())
    user = MagicMock()
    user.id = uuid.uuid4()
    user.email = "admin@example.com"
    user.active = True
    with (
        patch("farna.api.routes.auth.get_auth_rate_limiter", return_value=_unreachable_redis_limiter()),
        patch("farna.api.routes.auth.get_account_by_email", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.auth.authenticate_db_user", return_value=False),
        caplog.at_level(logging.INFO, logger="farna.core.rate_limiter"),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": "wrong"},
        )

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Incorrect email or password"
    unavailable = _unavailable_records(caplog)
    assert len(unavailable) == 1
    assert unavailable[0].dependency == "redis"
    assert unavailable[0].operation == "record_failure"
    assert unavailable[0].ip == "testclient"
    assert unavailable[0].exc_info is not None


def test_correct_password_still_logs_in_when_record_success_cannot_reach_redis(
    stub_audit_session: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_db_session()
    app = _route_app(session, _route_settings())
    user = MagicMock()
    user.id = uuid.uuid4()
    user.email = "admin@example.com"
    user.active = True
    user.is_system_admin = False
    user.must_change_password = False
    family = MagicMock()
    family.family_id = uuid.uuid4()
    membership = MagicMock()
    membership.organisation_id = uuid.uuid4()
    membership.role = "admin"
    with (
        patch("farna.api.routes.auth.get_auth_rate_limiter", return_value=_unreachable_redis_limiter()),
        patch("farna.api.routes.auth.get_account_by_email", new=AsyncMock(return_value=user)),
        patch("farna.api.routes.auth.authenticate_db_user", return_value=True),
        patch("farna.api.routes.auth.update_last_login", new=AsyncMock()),
        patch("farna.api.routes.auth.create_family", new=AsyncMock(return_value=family)),
        patch("farna.api.routes.auth.list_memberships_for_account", new=AsyncMock(return_value=[membership])),
        caplog.at_level(logging.INFO, logger="farna.core.rate_limiter"),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": "testpass"},
        )

    assert resp.status_code == 200
    assert "access_token" in resp.json()
    unavailable = _unavailable_records(caplog)
    assert len(unavailable) == 1
    assert unavailable[0].dependency == "redis"
    assert unavailable[0].operation == "record_success"
    assert unavailable[0].ip == "testclient"
    assert unavailable[0].exc_info is not None


def test_accept_invite_denial_still_400s_when_record_failure_cannot_reach_redis(
    stub_audit_session: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_db_session()
    app = _route_app(session, _route_settings())
    with (
        patch("farna.api.routes.auth.get_auth_rate_limiter", return_value=_unreachable_redis_limiter()),
        patch("farna.api.routes.auth.get_valid_by_token_hash", new=AsyncMock(return_value=None)),
        caplog.at_level(logging.INFO, logger="farna.core.rate_limiter"),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/auth/accept-invite",
            json={"token": "tok", "password": "C0rr3ct-Horse-Battery"},
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid or expired invitation"
    unavailable = _unavailable_records(caplog)
    assert len(unavailable) == 1
    assert unavailable[0].dependency == "redis"
    assert unavailable[0].operation == "record_failure"
    assert unavailable[0].ip == "testclient"
    assert unavailable[0].exc_info is not None


@pytest.mark.parametrize("error_type", [RedisConnectionError, RedisTimeoutError, OSError])
def test_real_login_route_through_middleware_fails_closed_when_redis_unreachable(
    error_type: type[Exception],
    stub_audit_session: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_db_session()
    settings = _route_settings()
    app = _route_app(session, settings)
    app.add_middleware(
        AuthRateLimitMiddleware,
        settings=settings,
        rate_limiter=_unreachable_redis_limiter(error_type("Redis transport failure")),
    )
    lookup = AsyncMock(return_value=None)
    with (
        patch("farna.api.routes.auth.get_account_by_email", new=lookup),
        caplog.at_level(logging.INFO, logger="farna.api.middleware.rate_limiter"),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": "testpass"},
        )

    assert resp.status_code == 503
    assert resp.json()["type"] == _problem_type(ProblemType.SERVICE_UNAVAILABLE)
    assert resp.json()["detail"] == "Authentication is temporarily unavailable: the Redis rate-limit store is unreachable. Please try again."
    assert resp.headers[RETRY_AFTER_HEADER] == "15"
    lookup.assert_not_awaited()
    unavailable = _unavailable_records(caplog)
    assert len(unavailable) == 1
    assert unavailable[0].dependency == "redis"
    assert unavailable[0].operation == "check_login"
    assert unavailable[0].ip == "testclient"
    assert unavailable[0].exc_info is not None


@pytest.mark.parametrize("error_type", [RedisConnectionError, RedisTimeoutError, OSError])
def test_accept_invite_validate_gate_denies_with_503_when_check_login_cannot_reach_redis(
    error_type: type[Exception],
    stub_audit_session: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _mock_db_session()
    app = _route_app(session, _route_settings())
    token_lookup = AsyncMock(return_value=None)
    with (
        patch(
            "farna.api.routes.auth.get_invite_validate_rate_limiter",
            return_value=_unreachable_redis_limiter(error_type("Redis transport failure")),
        ),
        patch("farna.api.routes.auth.get_by_token_hash", new=token_lookup),
        caplog.at_level(logging.INFO, logger="farna.api.routes.auth"),
        TestClient(app) as client,
    ):
        resp = client.post("/api/v1/auth/accept-invite/validate", json={"token": "tok"})

    assert resp.status_code == 503
    assert resp.headers[RETRY_AFTER_HEADER] == "15"
    assert resp.json()["detail"] == "Invitation check is temporarily unavailable: the Redis rate-limit store is unreachable. Please try again."
    token_lookup.assert_not_awaited()
    unavailable = _unavailable_records(caplog)
    assert len(unavailable) == 1
    assert unavailable[0].dependency == "redis"
    assert unavailable[0].operation == "check_login"
    assert unavailable[0].exc_info is not None
