"""Unit tests for AuthRateLimiter and AuthRateLimitMiddleware."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from farna.api.middleware.rate_limiter import AuthRateLimitMiddleware
from farna.core.rate_limiter import AuthRateLimiter
from farna.settings import Settings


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
