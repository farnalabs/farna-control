"""Unit tests for the dedicated SCIM rate limiter and failed-auth lockout (FAR-3234).

``RateLimitMiddleware`` covers ``/api/v1`` and ``/mcp`` and
``AuthRateLimitMiddleware`` is scoped to ``/api/v1/auth`` — nothing matched
``/scim``, so the shared bearer was an unthrottled online guessing oracle. These
tests pin the dedicated bucket, the per-token / per-IP keying, the 429 shape and
the failed-auth lockout.
"""

import hashlib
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
from farna.core.rate_limiter import RateLimiterRegistry
from farna.settings import Settings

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


class _FakeFailureTracker:
    """Failure-tracker double with an explicit locked set and call recording."""

    def __init__(self, locked: set[str] | None = None, retry_after: int = 30) -> None:
        self.locked = locked or set()
        self.retry_after = retry_after
        self.checked: list[str] = []
        self.failures: list[str] = []
        self.successes: list[str] = []

    async def check(self, key: str) -> tuple[bool, int]:
        self.checked.append(key)
        if key in self.locked:
            return False, self.retry_after
        return True, 0

    async def record_failure(self, key: str) -> None:
        self.failures.append(key)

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

    def test_ceiling_exhaustion_returns_json_429_with_retry_after(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"}, retry_after=42)
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "42"
        assert "json" in resp.headers["content-type"]
        assert resp.json()["status"] == 429

    def test_both_ip_and_token_buckets_are_consumed(self) -> None:
        registry = _FakeRegistry()
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 200
        assert "scim:ip:testclient" in registry.checked
        assert f"scim:tok:{_digest(_TOKEN_A)}" in registry.checked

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

    def test_bypass_token_skips_the_scim_bucket(self) -> None:
        registry = _FakeRegistry(denied={"scim:ip:testclient"})
        with TestClient(_make_app(registry=registry)) as client:
            resp = client.get("/scim/v2/Users", headers={_BYPASS_HEADER: "scim-bypass"})
        assert resp.status_code == 200
        assert not registry.checked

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
        assert registry.checked == ["scim:ip:testclient", f"scim:tok:{_digest(_TOKEN_A)}"]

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
        assert redis.eval.await_count == 2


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
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "17"
        assert not counter

    def test_401_records_failure_for_ip_and_token_identity(self) -> None:
        tracker = _FakeFailureTracker()
        with TestClient(_make_app(failure_tracker=tracker, scim_status=401)) as client:
            resp = client.get("/scim/v2/Users", headers=_auth(_TOKEN_A))
        assert resp.status_code == 401
        assert tracker.failures == ["ip:testclient", f"tok:{_digest(_TOKEN_A)}"]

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

    async def test_expired_lockout_relocks_while_failures_remain_in_the_window(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock, max_attempts=2, window_s=600)
        for _ in range(2):
            await tracker.record_failure("ip:1.2.3.4")
        await tracker.check("ip:1.2.3.4")
        clock[0] += 61.0
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is False
        assert retry_after == 60

    async def test_backoff_doubles_at_the_next_tier(self) -> None:
        clock = [1000.0]
        tracker = self._tracker(clock, max_attempts=2)
        for _ in range(4):
            await tracker.record_failure("ip:1.2.3.4")
        allowed, retry_after = await tracker.check("ip:1.2.3.4")
        assert allowed is False
        assert retry_after == 120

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
