"""Per-account failed-login tracking and cool-down.

Password-login brute-force protection has two independent dimensions: a
per-IP Redis backoff (``farna.core.rate_limiter.AuthRateLimiter``) and a
per-account lockout persisted in PostgreSQL (this module). The per-account
state survives a process or Redis restart and works without Redis.

Rows are keyed by a SHA-256 hash of the trimmed, lower-cased email address.
The hash is not a secrecy boundary (email addresses are low-entropy and
already held in the accounts table); it keeps the lockout table free of raw
addresses. An unknown address is tracked identically to a real account, so the
lockout response is not an account-enumeration oracle.

Live break-glass accounts are exempt: their addresses are random and their
one-time credential is high-entropy and TTL-bounded, so locking them would
block emergency recovery. They remain subject to the per-IP dimension.

Callers own the transaction: ``begin_login_attempt`` runs inside the caller's
``session.begin()`` block so the attempt is recorded atomically before the
password check.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.break_glass_deny import live_predicate
from farna.db.models.account import Account
from farna.db.models.login_lockout import LoginLockout
from farna.settings import Settings

_log = logging.getLogger(__name__)

_PRUNE_BATCH_SIZE = 2000
_PRUNE_INTERVAL_SECONDS = 10
_MAX_TRACKED_ACCOUNTS = 100_000

_last_prune_monotonic: float | None = None


@dataclass(frozen=True)
class LockoutPolicy:
    max_attempts: int
    window_seconds: int
    lockout_seconds: int
    max_lockout_seconds: int


@dataclass(frozen=True)
class LockoutVerdict:
    locked: bool
    retry_after_seconds: int = 0
    email_hash: str = ""
    strike_count: int = 0
    lockout_triggered: bool = False
    exempt: bool = False
    locked_until: datetime | None = None


def policy_from_settings(settings: Settings) -> LockoutPolicy:
    return LockoutPolicy(
        max_attempts=max(1, settings.auth_account_max_attempts),
        window_seconds=max(1, settings.auth_account_window_seconds),
        lockout_seconds=max(1, settings.auth_account_lockout_seconds),
        max_lockout_seconds=max(1, settings.auth_account_max_lockout_seconds),
    )


def normalize_email(email: str) -> str:
    return email.strip().lower()


def email_hash(email: str) -> str:
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()


def compute_lockout_seconds(strike_count: int, policy: LockoutPolicy) -> int:
    seconds = policy.lockout_seconds
    for _ in range(max(0, max(1, strike_count) - 1)):
        if seconds >= policy.max_lockout_seconds:
            break
        seconds *= 2
    return min(seconds, policy.max_lockout_seconds)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def _is_live_break_glass_email(session: AsyncSession, email: str) -> bool:
    candidates = [email.strip(), normalize_email(email)]
    result = await session.execute(
        select(Account.id).where(
            Account.email.in_(candidates),
            live_predicate(),
        )
    )
    return result.scalar_one_or_none() is not None


async def begin_login_attempt(
    session: AsyncSession,
    email: str,
    *,
    now: datetime,
    policy: LockoutPolicy,
) -> LockoutVerdict:
    """Atomically count a login attempt and report whether it is allowed.

    The attempt is recorded under a row lock before the password is checked,
    so parallel guesses for one account cannot slip past the threshold. A
    successful login resets the row through ``reset_account_failures``.
    """
    key = email_hash(email)
    if await _is_live_break_glass_email(session, email):
        return LockoutVerdict(locked=False, email_hash=key, exempt=True)

    now_utc = _as_utc(now)
    row = await _load_for_update(session, key)
    if row is None:
        row = await _create_row(session, key)

    if row.locked_until is not None:
        locked_until = _as_utc(row.locked_until)
        remaining = (locked_until - now_utc).total_seconds()
        if remaining > 0:
            return LockoutVerdict(
                locked=True,
                retry_after_seconds=max(1, math.ceil(remaining)),
                email_hash=key,
                strike_count=row.strike_count or 0,
                locked_until=locked_until,
            )

    window_expired = row.window_started_at is None or _as_utc(row.window_started_at) + timedelta(seconds=policy.window_seconds) <= now_utc
    if window_expired:
        row.window_started_at = now_utc
        row.failure_count = 0

    row.failure_count = (row.failure_count or 0) + 1
    row.last_failed_at = now_utc

    triggered = False
    retry_after = 0
    locked_until_out: datetime | None = None
    if row.failure_count > policy.max_attempts:
        row.strike_count = (row.strike_count or 0) + 1
        retry_after = compute_lockout_seconds(row.strike_count, policy)
        locked_until_out = now_utc + timedelta(seconds=retry_after)
        row.locked_until = locked_until_out
        row.failure_count = 0
        row.window_started_at = None
        triggered = True

    await session.flush()
    await _maybe_prune(session, now=now_utc, policy=policy)

    if triggered:
        return LockoutVerdict(
            locked=True,
            retry_after_seconds=retry_after,
            email_hash=key,
            strike_count=row.strike_count or 0,
            lockout_triggered=True,
            locked_until=locked_until_out,
        )
    return LockoutVerdict(locked=False, email_hash=key, strike_count=row.strike_count or 0)


async def reset_account_failures(session: AsyncSession, email: str) -> None:
    await session.execute(delete(LoginLockout).where(LoginLockout.email_hash == email_hash(email)))


async def _load_for_update(session: AsyncSession, key: str) -> LoginLockout | None:
    result = await session.execute(select(LoginLockout).where(LoginLockout.email_hash == key).with_for_update())
    return result.scalar_one_or_none()


async def _create_row(session: AsyncSession, key: str) -> LoginLockout:
    row = LoginLockout(email_hash=key, failure_count=0, strike_count=0)
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        result = await session.execute(select(LoginLockout).where(LoginLockout.email_hash == key).with_for_update())
        return result.scalar_one()
    return row


async def _maybe_prune(session: AsyncSession, *, now: datetime, policy: LockoutPolicy) -> None:
    global _last_prune_monotonic
    monotonic_now = time.monotonic()
    if _last_prune_monotonic is not None and monotonic_now - _last_prune_monotonic < _PRUNE_INTERVAL_SECONDS:
        return
    _last_prune_monotonic = monotonic_now
    try:
        async with session.begin_nested():
            await _prune_stale_rows(session, now=now, policy=policy)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("auth.login_lockout_prune_failed", exc_info=True)


async def _prune_stale_rows(session: AsyncSession, *, now: datetime, policy: LockoutPolicy) -> None:
    window_cutoff = now - timedelta(seconds=policy.window_seconds)
    retention_cutoff = now - timedelta(seconds=policy.max_lockout_seconds + policy.window_seconds)
    stale = or_(
        and_(LoginLockout.locked_until.is_(None), LoginLockout.last_failed_at < window_cutoff),
        and_(LoginLockout.locked_until < now, LoginLockout.last_failed_at < retention_cutoff),
    )
    stale_keys = select(LoginLockout.email_hash).where(stale).limit(_PRUNE_BATCH_SIZE)
    await session.execute(delete(LoginLockout).where(LoginLockout.email_hash.in_(stale_keys)))

    count = (await session.execute(select(func.count()).select_from(LoginLockout))).scalar_one()
    overflow = count - _MAX_TRACKED_ACCOUNTS
    if overflow > 0:
        expired_lock = or_(LoginLockout.locked_until.is_(None), LoginLockout.locked_until < now)
        oldest_keys = select(LoginLockout.email_hash).where(expired_lock).order_by(LoginLockout.last_failed_at.asc()).limit(min(overflow, _PRUNE_BATCH_SIZE))
        await session.execute(delete(LoginLockout).where(LoginLockout.email_hash.in_(oldest_keys)))
