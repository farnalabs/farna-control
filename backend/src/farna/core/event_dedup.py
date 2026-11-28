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
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import MutableMapping, MutableSet

from redis.asyncio import Redis

from farna.settings import Settings

_log = logging.getLogger(__name__)

_CONNECT_TIMEOUT_SECONDS = 2.0
_SOCKET_TIMEOUT_SECONDS = 2.0

#: Delete the lease only while it still carries the caller's token, so a holder
#: whose lease already expired can never release the next holder's.
_RELEASE_LEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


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

    Does NOT claim. A Redis failure reports "not seen" so a retried event may
    be handled again rather than dropped silently.
    """
    # Client construction is part of the fail-open path: Redis.from_url raises
    # ValueError on a malformed REDIS_URL, and that must fall back to the local
    # set rather than abort the caller's fulfilment/alert work.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning("%s.redis_client_failed event_id=%s", log_namespace, event_id, exc_info=True)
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
    event unclaimed and Stripe's retry can re-attempt.
    """
    # See is_event_claimed: construction failure must fall back, never raise.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning("%s.redis_client_failed event_id=%s", log_namespace, event_id, exc_info=True)
        redis = None
    if redis is not None:
        try:
            claimed = await redis.set(
                f"{key_prefix}{event_id}",
                "1",
                nx=True,
                ex=ttl_seconds,
            )
            return bool(claimed)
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
    (single process only).
    """
    token = uuid.uuid4().hex
    # See is_event_claimed: construction failure must fall back, never raise.
    try:
        redis = _client(settings)
    except Exception:
        _log.warning("%s.redis_client_failed event_id=%s", log_namespace, event_id, exc_info=True)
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
    held = fallback.get(event_id)
    now = time.monotonic()
    if held is not None and held[1] > now:
        return None
    fallback[event_id] = (token, now + ttl_seconds)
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
        _log.warning("%s.redis_client_failed event_id=%s", log_namespace, event_id, exc_info=True)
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
