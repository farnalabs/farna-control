"""Unit tests for the dedicated SCIM rate limiter and failed-auth lockout (FAR-3234).

``RateLimitMiddleware`` covers ``/api/v1`` and ``/mcp`` and
``AuthRateLimitMiddleware`` is scoped to ``/api/v1/auth`` — nothing matched
``/scim``, so the shared bearer was an unthrottled online guessing oracle. These
tests pin the dedicated bucket, the per-token / per-IP keying, the 429 shape and
the failed-auth lockout.
"""

import asyncio
import hashlib
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from farna.api.middleware import rate_limiter as rate_limiter_module
from farna.api.middleware.rate_limiter import (
    ScimRateLimitMiddleware,
    _is_scim_path,
    _NoopRateLimiter,
    _request_client_ip,
    _scim_token_key,
    _ScimFailureTracker,
)
from farna.auth.scim_oauth import ScimTokenClaims, mint_access_token
from farna.core.rate_limiter import RateLimiterRegistry
from farna.settings import Settings
from tests.unit.scim.helpers import assert_scim_error

_TOKEN_A = "scim-token-a" + "a1b2c3d4" * 4
_TOKEN_B = "scim-token-b" + "e5f6a7b8" * 4
_BYPASS_HEADER = "FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": "a" * 32,
        "fernet_key": "a" * 32,
        "admin_password": "testpass",
        "ratelimit_bypass_token": "scim-bypass",
    }
    values.update(overrides)
    return Settings(**values)


class _FakeRegistry:
    """Registry double: denies an exact set of keys and records every check."""

    def __init__(self, denied: set[str] | None = None, retry_after: int = 42, *, raises: bool = False) -> None:
        self.denied = denied or set()
        self.retry_after = retry_after
        self.raises = raises
        self.checked: list[str] = []

    async def check(self, key: str, max_requests: int, window_s: int = 60) -> bool | tuple[bool, int]:
        self.checked.append(key)
        if self.raises:
            raise RuntimeError("redis unavailable")
        if key in self.denied:
            return False, self.retry_after
        return True, 0


class _BoolRegistry:
    """Registry double presenting the plain boolean ``check`` interface."""

    def __init__(self, allow: bool) -> None:
        self.allow = allow
        self.checked: list[str] = []

    async def check(self, key: str, max_requests: int, window_s: int = 60) -> bool:
        self.checked.append(key)
        return self.allow


class _CancelledRegistry:
    """Registry double whose check is cancelled (e.g. server shutdown mid-request)."""

    async def check(self, key: str, max_requests: int, window_s: int = 60) -> bool:
        raise asyncio.CancelledError


class _FakeFailureTracker:
    """Failure-tracker double with explicit locked sets and call recording."""

    def __init__(self, locked: set[str] | None = None, retry_after: int = 30, *, global_locked: bool = False) -> None:
        self.locked = locked or set()
        self.retry_after = retry_after
        self.global_locked = global_locked
        self.checked: list[str] = []
        self.global_checks: int = 0
        self.failures: list[str] = []
        self.global_failures: int = 0
        self.successes: list[str] = []

    async def check(self, key: str) -> tuple[bool, int]:
        self.checked.append(key)
        if key in self.locked:
            return False, self.retry_after
        return True, 0

    async def check_global(self) -> tuple[bool, int]:
        self.global_checks += 1
        if self.global_locked:
            return False, self.retry_after
        return True, 0

    async def record_failure(self, key: str) -> None:
        self.failures.append(key)

    async def record_global_failure(self) -> None:
        self.global_failures += 1

    async def record_success(self, key: str) -> None:
        self.successes.append(key)


def _make_app(
    *,
    settings: Settings | None = None,
    registry: Any = None,
    failure_tracker: _FakeFailureTracker | None = None,
    scim_status: int = 200,
    counter: list[int] | None = None,
) -> FastAPI:
    app = FastAPI()
    calls = counter if counter is not None else []

    @app.get("/scim/v2/Users")
    async def scim_users() -> dict[str, list[object]]:
        calls.append(1)
        if scim_status >= 400:
            raise HTTPException(status_code=scim_status, detail="Invalid SCIM token")
        return {"Resources": []}

    @app.get("/api/v1/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        ScimRateLimitMiddleware,
        settings=settings or _settings(),
        registry=registry if registry is not None else _FakeRegistry(),
        failure_tracker=failure_tracker if failure_tracker is not None else _FakeFailureTracker(),
    )
    return app


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestScimPathAndBuckets:
    def test_disabled_surface_is_not_limited(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        app = _make_app(settings=_settings(scim_rate_limit_enabled=False), registry=registry)
        with TestClient(app) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert not registry.checked

    def test_non_scim_path_is_not_limited(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        assert not registry.checked

    def test_ceiling_exhaustion_returns_scim_429_with_retry_after(self) -> None:
        """The limiter's 429 is the SCIM envelope, not an RFC 7807 problem body (FAR-3224)."""
        registry = _FakeRegistry(denied={f"scim:tok:{_digest(_TOKEN_A)}"}, retry_after=42)
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        body = assert_scim_error(resp, 429, scim_type="tooMany")
        assert resp.headers["Retry-After"] == "42"
        assert body["detail"] == "SCIM rate limit exceeded. Try again later."

    def test_request_bucket_is_keyed_by_token_when_present(self) -> None:
        """Behind a shared proxy the ceiling follows the token, not the proxy IP."""
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert registry.checked == [f"scim:tok:{_digest(_TOKEN_A)}"]

    def test_request_bucket_falls_back_to_ip_without_a_bearer(self) -> None:
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users")
        assert resp.status_code == 200
        assert registry.checked == ["scim:ip:testclient"]

    def test_valid_token_is_not_throttled_by_another_tokens_bucket(self) -> None:
        """A bucket exhausted by guesses at token A must leave token B untouched."""
        registry = _FakeRegistry(denied={f"scim:tok:{_digest(_TOKEN_A)}"})
        with TestClient(_make_app(registry=registry)) as client:
            denied = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
            allowed = client.get("/scim/v2/Users", headers=_auth(_TOKEN_B))
        assert denied.status_code == 429
        assert allowed.status_code == 200

    def test_no_bearer_key_is_not_hashed_into_a_token_bucket(self) -> None:
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users")
        assert resp.status_code == 200
        assert not any(key.startswith("scim:tok:") for key in registry.checked)

    def test_lowercase_bearer_scheme_is_charged_the_token_bucket(self) -> None:
        """RFC 7235 makes the scheme case-insensitive, so ``bearer`` cannot dodge the bucket."""
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers={"Authorization": f"bearer {_TOKEN_A}"})
        assert resp.status_code == 200
        assert registry.checked == [f"scim:tok:{_digest(_TOKEN_A)}"]

    def test_bypass_token_skips_the_scim_bucket(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers={_BYPASS_HEADER: "scim-bypass"})
        assert resp.status_code == 200
        assert not registry.checked

    def test_rotated_scim_token_is_recognised_without_a_restart(self) -> None:
        """FAR-3661: the limiter's valid-token check follows a runtime override."""
        from farna.core.runtime_config.store import get_runtime_config_store

        app = _make_app(settings=_settings(scim_token=_TOKEN_A))
        middleware = ScimRateLimitMiddleware(app, settings=_settings(scim_token=_TOKEN_A))
        store = get_runtime_config_store()
        store.set_override("FARNA_CONTROL_SCIM_TOKEN", _TOKEN_B)
        try:
            assert middleware._presented_token_is_valid(_TOKEN_B) is True
            assert middleware._presented_token_is_valid(_TOKEN_A) is False
        finally:
            store.clear_override("FARNA_CONTROL_SCIM_TOKEN")

    def test_token_fingerprint_is_never_the_raw_credential(self) -> None:
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert all(_TOKEN_A not in key for key in registry.checked)
        assert f"scim:tok:{_digest(_TOKEN_A)}" in registry.checked

    def test_non_auth_failure_records_neither_failure_nor_success(self) -> None:
        tracker = _FakeFailureTracker()
        with TestClient(_make_app(failure_tracker=tracker, scim_status=500)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 500
        assert not tracker.failures
        assert not tracker.successes


class TestScimRegistryInterfaces:
    def test_boolean_registry_allow_path(self) -> None:
        registry = _BoolRegistry(allow=True)
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert registry.checked == [f"scim:tok:{_digest(_TOKEN_A)}"]

    def test_boolean_registry_deny_path(self) -> None:
        registry = _BoolRegistry(allow=False)
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "60"

    def test_real_registry_check_with_retry_after_is_used(self) -> None:
        """The concrete registry exposes retry-after; the middleware must use it."""
        redis = MagicMock()
        redis.eval = AsyncMock(return_value=[1, 0])
        registry = RateLimiterRegistry(redis_client=redis)
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert redis.eval.await_count == 1

    async def test_cancelled_registry_check_is_reraised(self) -> None:
        """A cancelled request must not be converted into a fail-open allow."""
        middleware = ScimRateLimitMiddleware(app=FastAPI(), settings=_settings(), registry=_CancelledRegistry())
        with pytest.raises(asyncio.CancelledError):
            await middleware._consume_request_key("scim:tok:cancelled")


class TestScimDegradedRegistry:
    def test_noop_registry_disables_the_shared_ceiling(self) -> None:
        """Without Redis the ceiling is disabled (logged) — the lockout remains."""
        app = _make_app(settings=_settings(scim_rate_limit_requests=2), registry=_NoopRateLimiter())
        with TestClient(app) as client:
            responses = [client.get("/scim/v2/Users", headers=_auth(_TOKEN_A)) for _ in range(3)]
        assert [response.status_code for response in responses] == [200, 200, 200]

    def test_registry_failure_fails_open_without_a_500(self) -> None:
        registry = _FakeRegistry(raises=True)
        app = _make_app(settings=_settings(scim_rate_limit_requests=1), registry=registry)
        with TestClient(app) as client:
            first = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
            second = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert first.status_code == 200
        assert second.status_code == 200


class TestScimFailedAuthLockout:
    def test_locked_identity_is_refused_before_the_route_runs(self) -> None:
        tracker = _FakeFailureTracker(locked={"ip:testclient"}, retry_after=17)
        counter: list[int] = []
        with TestClient(_make_app(failure_tracker=tracker, counter=counter)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        body = assert_scim_error(resp, 429, scim_type="tooMany")
        assert resp.headers["Retry-After"] == "17"
        assert body["detail"] == "Too many failed SCIM authentication attempts. Try again later."
        assert not counter

    def test_401_records_failure_for_ip_and_token_identity(self) -> None:
        tracker = _FakeFailureTracker()
        with TestClient(_make_app(failure_tracker=tracker, scim_status=401)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 401
        assert tracker.failures == ["ip:testclient", f"tok:{_digest(_TOKEN_A)}"]
        assert tracker.global_failures == 1

    def test_successful_request_clears_failure_state_for_ip_and_token(self) -> None:
        tracker = _FakeFailureTracker()
        with TestClient(_make_app(failure_tracker=tracker)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert tracker.successes == ["ip:testclient", f"tok:{_digest(_TOKEN_A)}"]

    def test_request_without_a_bearer_tracks_the_ip_only(self) -> None:
        tracker = _FakeFailureTracker()
        with TestClient(_make_app(failure_tracker=tracker, scim_status=401)) as client:
            resp = client.get("/scim/v2/Users")
        assert resp.status_code == 401
        assert tracker.failures == ["ip:testclient"]

    def test_global_ceiling_refuses_an_identity_it_has_not_seen(self) -> None:
        tracker = _FakeFailureTracker(global_locked=True, retry_after=13)
        with TestClient(_make_app(failure_tracker=tracker)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "13"

    def test_valid_token_bypasses_the_failed_auth_lockout(self) -> None:
        """A shared proxy IP must not let another token's failures lock the IdP out."""
        tracker = _FakeFailureTracker(locked={"ip:testclient", f"tok:{_digest(_TOKEN_A)}"}, global_locked=True)
        counter: list[int] = []
        app = _make_app(settings=_settings(scim_token=_TOKEN_A), failure_tracker=tracker, counter=counter)
        with TestClient(app) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert len(counter) == 1
        assert not tracker.checked
        assert tracker.global_checks == 0

    def test_valid_token_still_consumes_the_request_ceiling(self) -> None:
        registry = _FakeRegistry(denied={f"scim:tok:{_digest(_TOKEN_A)}"}, retry_after=9)
        with TestClient(_make_app(settings=_settings(scim_token=_TOKEN_A), registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "9"

    def test_backoff_escalates_through_the_whole_middleware(self) -> None:
        """60 → 120 → 240 seconds, driven through dispatch, not a helper call.

        Each lockout is set by a real request reaching the route (401), and the
        next request is refused before the route runs. A strike that survives
        the failure window is what makes the delay double instead of reset.
        """
        clock = [1000.0]
        tracker = _ScimFailureTracker(max_attempts=2, window_s=60, clock=lambda: clock[0])
        counter: list[int] = []
        app = _make_app(failure_tracker=tracker, scim_status=401, registry=_NoopRateLimiter(), counter=counter)
        with TestClient(app) as client:
            for _ in range(2):
                assert client.get("/scim/v2/Users", headers=_auth(_TOKEN_A)).status_code == 401
            first_lock = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
            assert first_lock.status_code == 429
            assert first_lock.headers["Retry-After"] == "60"
            # A request during the lock never reaches the route.
            assert len(counter) == 2

            clock[0] += 61.0
            for _ in range(2):
                assert client.get("/scim/v2/Users", headers=_auth(_TOKEN_A)).status_code == 401
            second_lock = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
            assert second_lock.status_code == 429
            assert second_lock.headers["Retry-After"] == "120"

            clock[0] += 121.0
            for _ in range(2):
                assert client.get("/scim/v2/Users", headers=_auth(_TOKEN_A)).status_code == 401
            third_lock = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
            assert third_lock.status_code == 429
            assert third_lock.headers["Retry-After"] == "240"

    def test_global_ceiling_bounds_rotating_tokens_through_the_middleware(self) -> None:
        """A fresh token per guess still hits the surface-wide ceiling."""
        clock = [1000.0]
        tracker = _ScimFailureTracker(
            max_attempts=1000,
            window_s=60,
            clock=lambda: clock[0],
            global_max_failures=3,
            global_window_s=60,
        )
        counter: list[int] = []
        app = _make_app(failure_tracker=tracker, scim_status=401, registry=_NoopRateLimiter(), counter=counter)
        with TestClient(app) as client:
            for index in range(3):
                rotated = f"{_TOKEN_A}-{index}"
                assert client.get("/scim/v2/Users", headers=_auth(rotated)).status_code == 401
            blocked = client.get("/scim/v2/Users", headers=_auth("another-fresh-token"))
        assert blocked.status_code == 429
        assert blocked.headers["Retry-After"] == "60"
        assert len(counter) == 3


class TestScimFailureTracker:
    def _tracker(self, clock: list[float], max_attempts: int = 2, window_s: int = 60) -> _ScimFailureTracker:
        return _ScimFailureTracker(max_attempts=max_attempts, window_s=window_s, clock=lambda: clock[0])

    async def test_allows_under_the_threshold(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock)
        await tracker.record_failure("ip:1.2.3.4")
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_locks_out_at_the_threshold_with_backoff(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is False
        assert retry_after == 60

    async def test_lockout_retry_after_shrinks_as_time_passes(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        await tracker.check("ip:1.2.3.4")
        clock[0] += 25.0
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is False
        assert retry_after == 35

    async def test_lockout_expires_after_the_backoff(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        await tracker.check("ip:1.2.3.4")
        clock[0] += 61.0
        # The old failures are outside the window, so the identity is free again.
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_expired_lockout_relocks_at_the_next_strike(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock, max_attempts=2, window_s=600)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        await tracker.check("ip:1.2.3.4")
        clock[0] += 61.0
        # The failure window is still open, so the identity re-locks — at the
        # next strike, which doubles the delay instead of resetting it.
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is False
        assert retry_after == 120

    async def test_each_lockout_escalates_the_strike(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock, max_attempts=2, window_s=60)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        assert (await tracker.check("ip:1.2.3.4"))[1] == 60
        # Let the failures and lockout age out, then re-arm the identity. The
        # strike survives the failure window, so the second lockout doubles.
        clock[0] += 61.0
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        assert (await tracker.check("ip:1.2.3.4"))[1] == 120
        clock[0] += 121.0
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        assert (await tracker.check("ip:1.2.3.4"))[1] == 240

    async def test_success_clears_failures_and_lockout(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        await tracker.check("ip:1.2.3.4")
        await tracker.record_success("ip:1.2.3.4")
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is True
        assert retry_after == 0

    async def test_identities_are_isolated_by_key(self) -> None:
        """Failures under one token never lock another token's identity."""
        clock = [1000.0]
        tracker = self._tracker(clock)
        for _ in range(2):
            await tracker.record_failure("tok:guessed")
        allowed, retry_after = await tracker.check("tok:valid")
        assert allowed is True
        assert retry_after == 0

    async def test_failure_map_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rate_limiter_module, "_SCIM_FAILURE_MAX_KEYS", 2)
        tracker = _ScimFailureTracker(max_attempts=5, window_s=60, clock=lambda: 1000.0)
        await tracker.record_failure("a")
        await tracker.record_failure("b")
        await tracker.record_failure("c")
        assert "a" not in tracker._failures
        assert "c" in tracker._failures

    async def test_lockout_and_strike_maps_are_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rate_limiter_module, "_SCIM_FAILURE_MAX_KEYS", 2)
        tracker = _ScimFailureTracker(max_attempts=1, window_s=60, clock=lambda: 1000.0)
        for key in ("a", "b", "c"):
            await tracker.record_failure(key)
            await tracker.check(key)
        assert "a" not in tracker._lockouts
        assert "c" in tracker._lockouts
        assert "a" not in tracker._strikes
        assert "c" in tracker._strikes

    async def test_global_check_allows_under_the_ceiling(self) -> None:
        tracker = _ScimFailureTracker(
            max_attempts=1000,
            window_s=60,
            global_max_failures=5,
            clock=lambda: 1000.0,
        )
        await tracker.record_global_failure()
        allowed, retry_after = await tracker.check_global()
        assert allowed is True
        assert retry_after == 0

    async def test_global_ceiling_trips_across_identities(self) -> None:
        clock = [1000.0]
        tracker = _ScimFailureTracker(
            max_attempts=1000,
            window_s=60,
            clock=lambda: clock[0],
            global_max_failures=3,
            global_window_s=60,
        )
        for _ in range(3):
            await tracker.record_global_failure()
        allowed, retry_after = await tracker.check_global()
        assert allowed is False
        assert retry_after == 60
        clock[0] += 61.0
        allowed, retry_after = await tracker.check_global()
        assert allowed is True
        assert retry_after == 0

    async def test_global_retry_after_tracks_the_oldest_failure(self) -> None:
        clock = [1000.0]
        tracker = _ScimFailureTracker(
            max_attempts=1000,
            window_s=60,
            clock=lambda: clock[0],
            global_max_failures=2,
            global_window_s=60,
        )
        await tracker.record_global_failure()
        await tracker.record_global_failure()
        clock[0] = 1030.0
        allowed, retry_after = await tracker.check_global()
        assert allowed is False
        assert retry_after == 30

    async def test_record_success_does_not_clear_the_global_log(self) -> None:
        tracker = _ScimFailureTracker(
            max_attempts=1000,
            window_s=60,
            global_max_failures=2,
            clock=lambda: 1000.0,
        )
        await tracker.record_failure("ip:1")
        await tracker.record_global_failure()
        await tracker.record_global_failure()
        await tracker.record_success("ip:1")
        allowed, _retry_after = await tracker.check_global()
        assert allowed is False

    async def test_global_failure_log_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rate_limiter_module, "_SCIM_GLOBAL_FAILURE_MAX_ENTRIES", 2)
        clock = [1000.0]
        tracker = _ScimFailureTracker(max_attempts=1000, window_s=60, clock=lambda: clock[0])
        for _index in range(3):
            clock[0] += 1.0
            await tracker.record_global_failure()
        assert len(tracker._global_failures) == 2


class TestScimRequestHelpers:
    def _request(self, *, client: tuple[str, int] | None, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/scim/v2/Users",
                "headers": headers,
                "client": client,
            }
        )

    def test_scim_path_matches_the_bare_prefix_and_its_children(self) -> None:
        assert _is_scim_path("/scim")
        assert _is_scim_path("/scim/v2/Users")

    def test_scim_path_rejects_similar_prefixes(self) -> None:
        assert not _is_scim_path("/scimfoo")
        assert not _is_scim_path("/api/v1/scim")

    def test_token_key_is_a_digest(self) -> None:
        request = self._request(client=("1.2.3.4", 1), headers=[(b"authorization", f"Bearer {_TOKEN_A}".encode())])
        assert _scim_token_key(request) == f"tok:{_digest(_TOKEN_A)}"

    def test_token_key_matches_a_case_insensitive_scheme(self) -> None:
        request = self._request(client=("1.2.3.4", 1), headers=[(b"authorization", f"bearer {_TOKEN_A}".encode())])
        assert _scim_token_key(request) == f"tok:{_digest(_TOKEN_A)}"

    def test_token_key_absent_without_a_bearer_header(self) -> None:
        assert _scim_token_key(self._request(client=("1.2.3.4", 1), headers=[])) is None

    def test_token_key_absent_for_an_empty_bearer(self) -> None:
        request = self._request(client=("1.2.3.4", 1), headers=[(b"authorization", b"Bearer   ")])
        assert _scim_token_key(request) is None

    def test_token_key_absent_for_a_basic_authorization(self) -> None:
        request = self._request(client=("1.2.3.4", 1), headers=[(b"authorization", b"Basic abc")])
        assert _scim_token_key(request) is None

    def test_client_ip_prefers_the_peer_address(self) -> None:
        request = self._request(client=("198.51.100.7", 1234), headers=[(b"x-forwarded-for", b"203.0.113.5")])
        assert _request_client_ip(request) == "198.51.100.7"

    def test_client_ip_falls_back_to_the_forwarded_header(self) -> None:
        request = self._request(client=None, headers=[(b"x-forwarded-for", b"203.0.113.5, 10.0.0.1")])
        assert _request_client_ip(request) == "203.0.113.5"

    def test_client_ip_falls_back_to_unknown(self) -> None:
        assert _request_client_ip(self._request(client=None, headers=[])) == "unknown"


class TestScimOauthAccessTokens:
    def test_access_token_is_bucketed_by_client_and_bypasses_the_lockout(self) -> None:
        token = mint_access_token(client_id="scim_abc", organisation_id=uuid.uuid4(), generation=1, secret_key=_settings().secret_key)
        registry = _FakeRegistry()
        tracker = _FakeFailureTracker(locked={"ip:testclient"}, global_locked=True)
        with TestClient(_make_app(registry=registry, failure_tracker=tracker)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(token))
        assert resp.status_code == 200
        assert registry.checked == ["scim:client:scim_abc:1"]

    def test_tokens_from_older_secret_generations_cannot_spend_the_current_budget(self) -> None:
        organisation_id = uuid.uuid4()
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            for generation in (1, 3, 1, 2, 3):
                token = mint_access_token(client_id="scim_abc", organisation_id=organisation_id, generation=generation, secret_key=_settings().secret_key)
                assert client.get("/scim/v2/Users", headers=_auth(token)).status_code == 200
        current, stale = "scim:client:scim_abc:3", "scim:client:scim_abc:stale"
        assert registry.checked == ["scim:client:scim_abc:1", current, stale, stale, current]

    def test_the_remembered_generations_are_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rate_limiter_module, "_SCIM_FAILURE_MAX_KEYS", 2)
        middleware = ScimRateLimitMiddleware(FastAPI(), settings=_settings(), registry=_FakeRegistry())
        for client_id in ("scim_a", "scim_b", "scim_b", "scim_c"):
            middleware._client_bucket_key(ScimTokenClaims(client_id=client_id, organisation_id=uuid.uuid4(), generation=1))
        assert list(middleware._latest_generation) == ["scim_b", "scim_c"]

    def test_forged_access_token_is_treated_as_an_unknown_credential(self) -> None:
        token = mint_access_token(client_id="scim_abc", organisation_id=uuid.uuid4(), generation=1, secret_key="b" * 32)
        tracker = _FakeFailureTracker(global_locked=True)
        with TestClient(_make_app(failure_tracker=tracker)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(token))
        assert resp.status_code == 429


def _make_token_app(registry: _FakeRegistry, tracker: _FakeFailureTracker) -> FastAPI:
    app = FastAPI()

    @app.post("/scim/oauth/token")
    async def token(request: Request, outcome: int = 200, proven: bool = False) -> dict[str, bool]:
        if proven and await request.state.scim_client_budget("scim_abc") is not None:
            raise HTTPException(status_code=429)
        if outcome >= 400:
            raise HTTPException(status_code=outcome)
        return {"ok": True}

    app.add_middleware(ScimRateLimitMiddleware, settings=_settings(), registry=registry, failure_tracker=tracker)
    return app


class TestScimOauthTokenEndpoint:
    def _post(self, registry: _FakeRegistry, tracker: _FakeFailureTracker, query: str) -> int:
        with TestClient(_make_token_app(registry, tracker)) as client:
            return client.post(f"/scim/oauth/token?{query}").status_code

    def test_a_proven_client_spends_only_its_own_budget(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        tracker = _FakeFailureTracker(locked={"ip:testclient"}, global_locked=True)
        assert self._post(registry, tracker, "proven=true") == 200
        assert registry.checked == ["scim:issue:scim_abc"]

    def test_a_proven_client_over_its_budget_is_throttled(self) -> None:
        registry = _FakeRegistry(denied={"scim:issue:scim_abc"})
        assert self._post(registry, _FakeFailureTracker(), "proven=true") == 429

    def test_success_without_a_client_is_passed_through(self) -> None:
        registry = _FakeRegistry()
        assert self._post(registry, _FakeFailureTracker(), "outcome=200") == 200
        assert not registry.checked

    def test_a_refused_secret_is_counted_against_the_source_ip(self) -> None:
        tracker = _FakeFailureTracker()
        assert self._post(_FakeRegistry(), tracker, "outcome=401") == 401
        assert tracker.failures == ["ip:testclient"]
        assert tracker.global_failures == 1

    def test_a_malformed_request_is_not_counted_as_a_guess(self) -> None:
        tracker = _FakeFailureTracker()
        assert self._post(_FakeRegistry(), tracker, "outcome=400") == 400
        assert not tracker.failures

    @pytest.mark.parametrize("tracker", [_FakeFailureTracker(locked={"ip:testclient"}), _FakeFailureTracker(global_locked=True)], ids=["ip", "global"])
    def test_refusals_are_locked_out(self, tracker: _FakeFailureTracker) -> None:
        assert self._post(_FakeRegistry(), tracker, "outcome=401") == 429

    def test_refusals_share_the_source_ip_ceiling(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        assert self._post(registry, _FakeFailureTracker(), "outcome=401") == 429
