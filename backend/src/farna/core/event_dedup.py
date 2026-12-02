"""Shared Redis event-id dedup for Stripe webhook work.

Fulfilment (``core.stripe_fulfilment``) and operator alerts
(``api.routes.stripe_webhook``) need the same primitive: "has this Stripe event
id already been handled?". Redis is the durable shared store and a
process-local set is the single-instance fallback; the only difference between
the two callers is the key namespace and the TTL. The implementation therefore
lives here once and is parameterised, so the two uses cannot drift apart.

Fail-open by design: a Redis error reports "not seen" (and logs), preferring a
duplicate email/fulfilment retry over silently dropping the event. The check
and the claim are separate calls so a caller can send first and claim only on
success, leaving a failed send unmarked for Stripe's retry.

Because "handled" is only recorded after the work succeeds, it cannot stop two
CONCURRENT deliveries from both doing the work. :func:`acquire_lease` /
:func:`release_lease` cover that window: a short-lived, owner-checked in-flight
marker that is released when the work ends (success or failure) and that
expires on its own if the process dies mid-way.

What this process wrote locally while Redis was unavailable stays authoritative
for it after Redis recovers: Redis never saw it, so its "not there" is not
evidence that the event is unhandled. This protects the same process only;
another process, or this one after a restart, has no record of it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Iterator, MutableMapping, MutableSet

from redis.asyncio import Redis

from farna.settings import Settings

_log = logging.getLogger(__name__)

#: Shared fail-open log message when Redis client construction fails (S1192).
_REDIS_CLIENT_FAILED_MSG = "%s.redis_client_failed event_id=%s"

_CONNECT_TIMEOUT_SECONDS = 2.0
_SOCKET_TIMEOUT_SECONDS = 2.0

#: Delete the lease only while it still carries the caller's token, so a holder
#: whose lease already expired can never release the next holder's.
_RELEASE_LEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"

#: Most event ids a process-local claim record keeps.
_LOCAL_RECORD_MAX_IDS = 10_000


class LocalClaimRecord(MutableSet[str]):
    """The event ids this process has recorded as handled, oldest forgotten first.

    The bound caps memory while Redis is unavailable or not configured.
    Forgetting an id can only allow that event to be handled again; it can never
    suppress one that was not handled.
    """

    def __init__(self, max_size: int = _LOCAL_RECORD_MAX_IDS) -> None:
        self._max_size = max_size
        self._ids: dict[str, None] = {}

    def __contains__(self, event_id: object) -> bool:
        return event_id in self._ids

    def __iter__(self) -> Iterator[str]:
        return iter(self._ids)

    def __len__(self) -> int:
        return len(self._ids)

    def add(self, value: str) -> None:
        self._ids[value] = None
        while len(self._ids) > self._max_size:
            del self._ids[next(iter(self._ids))]

    def discard(self, value: str) -> None:
        self._ids.pop(value, None)


def _client(settings: Settings) -> Redis | None:
    """A Redis client for *settings*, or None when Redis is not configured."""
    if not settings.redis_url:
        return None
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        socket_timeout=_SOCKET_TIMEOUT_SECONDS,
    )


async def is_event_claimed(
    settings: Settings,
    event_id: str,
    *,
    key_prefix: str,
    fallback: MutableSet[str],
    log_namespace: str,
) -> bool:
    """Read-only check for whether *event_id* has already been handled.

    Does NOT claim. A local record answers first; otherwise Redis does, and a
    Redis failure reports "not seen" so a retried event may be handled again
    rather than dropped silently.
    """
    if event_id in fallback:
        return True
    # Client construction is part of the fail-open path: Redis.from_url raises
    # ValueError on a malformed REDIS_URL, and that must fall back to the local
    # set rather than abort the caller's fulfilment/alert work.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning(_REDIS_CLIENT_FAILED_MSG, log_namespace, event_id, exc_info=True)
        redis = None
    if redis is not None:
        try:
            return bool(await redis.exists(f"{key_prefix}{event_id}"))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("%s.redis_check_failed event_id=%s", log_namespace, event_id, exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                await redis.aclose()
    # Read again: a claim may have been recorded while Redis was being tried.
    return event_id in fallback


async def claim_event_id(
    settings: Settings,
    event_id: str,
    *,
    key_prefix: str,
    ttl_seconds: int,
    fallback: MutableSet[str],
    log_namespace: str,
) -> bool:
    """Atomically claim *event_id*. True if newly claimed, False if already seen.

    Called only AFTER a successful send so a transient failure leaves the
    event unclaimed and Stripe's retry can re-attempt. An id already in the
    local record is not new, but is still written to a reachable Redis so other
    processes learn of it.
    """
    recorded_here = event_id in fallback
    # See is_event_claimed: construction failure must fall back, never raise.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning(_REDIS_CLIENT_FAILED_MSG, log_namespace, event_id, exc_info=True)
        redis = None
    if redis is not None:
        try:
            claimed = await redis.set(
                f"{key_prefix}{event_id}",
                "1",
                nx=True,
                ex=ttl_seconds,
            )
            return bool(claimed) and not recorded_here
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("%s.redis_claim_failed event_id=%s", log_namespace, event_id, exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                await redis.aclose()
    if event_id in fallback:
        return False
    fallback.add(event_id)
    return True


def _is_leased_locally(fallback: MutableMapping[str, tuple[str, float]], event_id: str) -> bool:
    held = fallback.get(event_id)
    return held is not None and held[1] > time.monotonic()


async def acquire_lease(
    settings: Settings,
    event_id: str,
    *,
    key_prefix: str,
    ttl_seconds: int,
    fallback: MutableMapping[str, tuple[str, float]],
    log_namespace: str,
) -> str | None:
    """Take the in-flight lease on *event_id*.

    Returns the owner token to hand back to :func:`release_lease`, or ``None``
    when someone else holds the lease. ``fallback`` maps event id to
    ``(token, monotonic expiry)`` and serves when Redis is unavailable
    (single process only). A live local lease still excludes once Redis is back.
    """
    if _is_leased_locally(fallback, event_id):
        return None
    token = uuid.uuid4().hex
    # See is_event_claimed: construction failure must fall back, never raise.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning(_REDIS_CLIENT_FAILED_MSG, log_namespace, event_id, exc_info=True)
        redis = None
    if redis is not None:
        try:
            acquired = await redis.set(f"{key_prefix}{event_id}", token, nx=True, ex=ttl_seconds)
            return token if acquired else None
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("%s.redis_lease_failed event_id=%s", log_namespace, event_id, exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                await redis.aclose()
    # Checked again: another attempt may have leased it while Redis was tried.
    if _is_leased_locally(fallback, event_id):
        return None
    fallback[event_id] = (token, time.monotonic() + ttl_seconds)
    return token


async def release_lease(
    settings: Settings,
    event_id: str,
    token: str,
    *,
    key_prefix: str,
    fallback: MutableMapping[str, tuple[str, float]],
    log_namespace: str,
) -> None:
    """Release the lease *token* holds on *event_id*.

    A Redis failure is logged and swallowed: the lease then expires on its own.
    """
    held = fallback.get(event_id)
    if held is not None and held[0] == token:
        del fallback[event_id]
        return
    try:
        redis = _client(settings)
    except Exception:
        _log.warning(_REDIS_CLIENT_FAILED_MSG, log_namespace, event_id, exc_info=True)
        return
    if redis is None:
        return
    try:
        await redis.eval(_RELEASE_LEASE_SCRIPT, 1, f"{key_prefix}{event_id}", token)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("%s.redis_lease_release_failed event_id=%s", log_namespace, event_id, exc_info=True)
    finally:
        with contextlib.suppress(Exception):
            await redis.aclose()
