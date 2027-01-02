"""Rate limiting primitives — Redis sliding window with in-memory fallback.

Redis-backed sliding window uses ZADD + ZREMRANGEBYSCORE on a sorted set per
key; window duration and max requests are configurable per-route. The
in-memory ``TokenBucket`` provides a dependency-free per-process limiter for
paths that must keep working without Redis (e.g. MCP tool-level limits).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

WINDOW_SECONDS = 60

_log = logging.getLogger(__name__)

#: Seconds value sent in the Retry-After header when the auth rate-limit store is unavailable.
AUTH_RATELIMIT_UNAVAILABLE_RETRY_AFTER: Final = 15

AUTH_RATELIMIT_UNAVAILABLE_ERRORS: Final[tuple[type[Exception], ...]] = (
    RedisConnectionError,
    RedisTimeoutError,
    OSError,
)

_AUTH_RATELIMIT_UNAVAILABLE_TAIL = "the Redis rate-limit store is unreachable. Please try again."


def _log_auth_ratelimit_unavailable(operation: str, ip: str, *, level: int = logging.ERROR) -> None:
    _log.log(
        level,
        "auth_ratelimit.unavailable",
        extra={"dependency": "redis", "operation": operation, "ip": ip},
        exc_info=True,
    )


def auth_ratelimit_unavailable(detail_prefix: str, ip: str) -> tuple[str, str]:
    _log_auth_ratelimit_unavailable("check_login", ip)
    return f"{detail_prefix}: {_AUTH_RATELIMIT_UNAVAILABLE_TAIL}", str(AUTH_RATELIMIT_UNAVAILABLE_RETRY_AFTER)


_REDIS_SLIDING_WINDOW_SCRIPT = """
local now = tonumber(ARGV[1])
local window_s = tonumber(ARGV[2])
local max_requests = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now - window_s

redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, cutoff)
local count = redis.call('ZCARD', KEYS[1])
if count < max_requests then
    redis.call('ZADD', KEYS[1], now, member)
    redis.call('EXPIRE', KEYS[1], window_s * 2)
    return {1, 0}
end

local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')[2]
local retry_after = window_s
if oldest ~= nil then
    retry_after = math.max(1, math.ceil(tonumber(oldest) + window_s - now))
end
return {0, retry_after}
"""


@dataclass
class RateLimitRule:
    path_prefix: str
    max_requests: int
    window_s: int = WINDOW_SECONDS
    key_fn: Callable[[Any], str] | None = None


class RedisSlidingWindowRateLimiter:
    """Sliding window rate limiter backed by Redis.

    Each request is recorded as a member of a sorted set keyed by the
    rate-limit key. The score is the Unix timestamp. Old entries are
    pruned on every check.

    Requires a `redis.asyncio.Redis` or compatible client with
    `zadd`, `zremrangebyscore`, `zcard` methods.
    """

    def __init__(self, redis_client: Any, prefix: str = "ratelimit:") -> None:
        self._redis = redis_client
        self._prefix = prefix

    async def check_with_retry_after(self, key: str, max_requests: int, window_s: int = WINDOW_SECONDS) -> tuple[bool, int]:
        """Record an accepted request and return its verdict and retry-after.

        Rejected requests are deliberately not inserted into the window. This
        keeps repeated probes from extending the lockout and reports the
        remaining window from the oldest accepted request.
        """
        now = time.time()
        redis_key = f"{self._prefix}{key}"
        result = await self._redis.eval(
            _REDIS_SLIDING_WINDOW_SCRIPT,
            1,
            redis_key,
            now,
            window_s,
            max_requests,
            f"{now}:{uuid.uuid4().hex}",
        )
        return bool(result[0]), int(result[1])

    async def check(self, key: str, max_requests: int, window_s: int = WINDOW_SECONDS) -> bool:
        """Record an accepted request and return whether it is within the limit."""
        allowed, _retry_after = await self.check_with_retry_after(key, max_requests, window_s)
        return allowed


class RateLimiterRegistry:
    """Holds route-specific limit rules backed by Redis."""

    def __init__(self, redis_client: Any) -> None:
        if redis_client is None:
            raise ValueError("RateLimiterRegistry requires a Redis client")
        self._redis = redis_client
        self._sliding = RedisSlidingWindowRateLimiter(redis_client)

    async def check(self, key: str, max_requests: int, window_s: int = WINDOW_SECONDS) -> bool:
        return await self._sliding.check(key, max_requests, window_s)

    async def check_with_retry_after(self, key: str, max_requests: int, window_s: int = WINDOW_SECONDS) -> tuple[bool, int]:
        return await self._sliding.check_with_retry_after(key, max_requests, window_s)


class TokenBucket:
    """In-memory token bucket rate limiter (per-process, async-safe).

    Refills continuously at ``rate`` tokens per second up to a ceiling of
    ``burst``. ``consume`` is safe to call from concurrent tasks (guarded by
    an ``asyncio.Lock``) and never goes below zero tokens.
    """

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        if burst <= 0:
            raise ValueError("burst must be > 0")
        self.rate = float(rate)
        self.burst = int(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()
        self._lock = asyncio.Lock()

    async def consume(self, tokens: float = 1.0) -> bool:
        """Consume ``tokens`` from the bucket.

        Returns True when enough tokens are available (and removes them);
        False when the bucket is empty (nothing is consumed).
        """
        if tokens <= 0:
            raise ValueError("tokens must be > 0")
        async with self._lock:
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens < tokens:
                return False
            self._tokens -= tokens
            return True

    def reset(self) -> None:
        """Refill the bucket back to full capacity."""
        self._tokens = float(self.burst)
        self._last = self._clock()


class TokenBucketRegistry:
    """Holds one :class:`TokenBucket` per client key (per-process).

    Lazily creates a bucket for a key on first use, so clients are isolated
    from each other: exhausting one key's bucket never affects another. When
    ``max_keys`` is set, the oldest key is dropped on overflow so an unbounded
    key space (for example per-run buckets) cannot grow memory without limit.
    """

    def __init__(self, rate: float, burst: int, *, max_keys: int | None = None) -> None:
        if max_keys is not None and max_keys <= 0:
            raise ValueError("max_keys must be > 0")
        self.rate = float(rate)
        self.burst = int(burst)
        self.max_keys = max_keys
        self._buckets: dict[str, TokenBucket] = {}
        self._lock = asyncio.Lock()

    async def consume(self, key: str) -> bool:
        """Consume one token for ``key``; returns False when its bucket is empty."""
        async with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if self.max_keys is not None and len(self._buckets) >= self.max_keys:
                    oldest = next(iter(self._buckets))
                    del self._buckets[oldest]
                bucket = TokenBucket(rate=self.rate, burst=self.burst)
                self._buckets[key] = bucket
        # Consume OUTSIDE the registry-wide lock: each bucket serialises its own
        # consumers, so holding the registry lock across the await would stall
        # every other key behind this key's refill.
        return await bucket.consume()

    def reset(self) -> None:
        """Drop all buckets (used by tests and on reconfiguration)."""
        self._buckets.clear()


class AuthRateLimiter:
    """Tracks failed login attempts per IP with exponential backoff.

    Two key namespaces:
      - auth_ratelimit:<ip>     — sorted set of failure timestamps
      - auth_ratelimit:lockout:<ip> — TTL key holding lockout expiry

    Backoff formula (only applies when failures >= max_attempts):
      tier = floor(failures / max_attempts)
      backoff = min(2^(tier - 1) * 60, 3600) seconds
    """

    def __init__(
        self,
        redis_client: Any,
        prefix: str = "auth_ratelimit:",
        max_attempts: int = 10,
        window_s: int = 60,
    ) -> None:
        if redis_client is None:
            raise ValueError("AuthRateLimiter requires a Redis client")
        self._redis = redis_client
        self._prefix = prefix
        self._max_attempts = max_attempts
        self._window_s = window_s

    async def check_login(self, ip: str) -> tuple[bool, int]:
        """Check if login from *ip* is allowed.

        Returns (allowed, retry_after_seconds).
        """
        now = time.time()
        key = f"{self._prefix}{ip}"
        lockout_key = f"{self._prefix}lockout:{ip}"
        cutoff = now - self._window_s

        ttl = await self._redis.ttl(lockout_key)
        if ttl > 0:
            return (False, int(ttl))

        pipe = self._redis.pipeline(transaction=True)
        pipe.zremrangebyscore(key, 0, cutoff)
        pipe.zcard(key)
        _, count = await pipe.execute()

        if count >= max(self._max_attempts, 1):
            backoff = self._compute_backoff(count)
            await self._redis.setex(lockout_key, backoff, "1")
            return (False, backoff)

        return (True, 0)

    async def record_failure(self, ip: str) -> None:
        """Record a failed login attempt for *ip*."""
        now = time.time()
        key = f"{self._prefix}{ip}"
        try:
            await self._redis.zadd(key, {f"{now}:{uuid.uuid4().hex}": now})
            await self._redis.expire(key, self._window_s * 2)
        except AUTH_RATELIMIT_UNAVAILABLE_ERRORS:
            _log_auth_ratelimit_unavailable("record_failure", ip, level=logging.WARNING)

    async def record_success(self, ip: str) -> None:
        """Reset all failure counters for *ip* on successful login."""
        key = f"{self._prefix}{ip}"
        lockout_key = f"{self._prefix}lockout:{ip}"
        try:
            pipe = self._redis.pipeline(transaction=True)
            pipe.delete(key)
            pipe.delete(lockout_key)
            await pipe.execute()
        except AUTH_RATELIMIT_UNAVAILABLE_ERRORS:
            _log_auth_ratelimit_unavailable("record_success", ip, level=logging.WARNING)

    def _compute_backoff(self, count: int) -> int:
        tier = count // max(self._max_attempts, 1)
        return min(int(pow(2, tier - 1) * 60), 3600)
