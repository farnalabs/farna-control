"""Per-account failed-login tracking and cool-down.

Password-login brute-force protection has two independent dimensions:

* **Per-IP** - ``farna.core.rate_limiter.AuthRateLimiter`` (Redis, sliding
  window with exponential backoff), enforced by ``AuthRateLimitMiddleware`` and
  the login handler's ``record_failure``/``record_success`` calls.
* **Per-account** - this module, persisted in PostgreSQL. A rotating source IP
  cannot bypass it: every failed credential attempt for the same normalised
  email counts against one account-level counter.

The per-account state is durable in PostgreSQL so a lockout survives a process
or Redis restart in the self-hosted deployment, and it keeps working when
Redis is not configured. Rows are keyed by a SHA-256 hash of the trimmed,
lower-cased email address: the address itself is never stored, and an unknown
address is tracked identically to a real account so the 429 lockout response is
not an account-enumeration oracle.

Break-glass accounts are deliberately exempt (their addresses are random and
their one-time credential is high-entropy and TTL-bounded): locking them would
block emergency recovery. They remain subject to the per-IP dimension.

Callers own the transaction: ``check_account_lockout`` and
``record_account_failure`` run inside the caller's ``session.begin()`` block so
the failure record can be committed before the 401 is raised.
"""

from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import Account
from farna.db.models.login_lockout import LoginLockout
from farna.settings import Settings

#: Maximum stale rows removed in one opportunistic prune sweep.
_PRUNE_BATCH_SIZE = 500
#: Minimum seconds between opportunistic prune sweeps (per process).
_PRUNE_INTERVAL_SECONDS = 3600

_last_prune_monotonic: float | None = None


@dataclass(frozen=True)
class LockoutPolicy:
    """Thresholds and cool-down bounds for the per-account dimension."""

    max_attempts: int
    window_seconds: int
    lockout_seconds: int
    max_lockout_seconds: int


@dataclass(frozen=True)
class LockoutVerdict:
    """Outcome of a per-account lockout check or failure record."""

    locked: bool
    retry_after_seconds: int = 0
    email_hash: str = ""
    strike_count: int = 0
    lockout_triggered: bool = False
    exempt: bool = False
    locked_until: datetime | None = None


def policy_from_settings(settings: Settings) -> LockoutPolicy:
    """Build the lockout policy from application settings."""
    return LockoutPolicy(
        max_attempts=max(1, settings.auth_account_max_attempts),
        window_seconds=max(1, settings.auth_account_window_seconds),
        lockout_seconds=max(1, settings.auth_account_lockout_seconds),
        max_lockout_seconds=max(1, settings.auth_account_max_lockout_seconds),
    )


def normalize_email(email: str) -> str:
    """Normalise an email address for lockout keying."""
    return email.strip().lower()


def email_hash(email: str) -> str:
    """Return the stable lockout key for an email address."""
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()


def compute_lockout_seconds(strike_count: int, policy: LockoutPolicy) -> int:
    """Escalating cool-down: base, doubling per strike, capped at the maximum."""
    seconds = policy.lockout_seconds
    for _ in range(max(0, max(1, strike_count) - 1)):
        if seconds >= policy.max_lockout_seconds:
            break
        seconds *= 2
    return min(seconds, policy.max_lockout_seconds)


def _as_utc(value: datetime) -> datetime:
    """Treat a naive timestamp (SQLite) as UTC; keep an aware one unchanged."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def _is_break_glass_email(session: AsyncSession, email: str) -> bool:
    """Whether *email* belongs to a break-glass account (exempt from lockout)."""
    result = await session.execute(select(Account.is_break_glass).where(Account.email == email))
    return result.scalar_one_or_none() is True


async def check_account_lockout(
    session: AsyncSession,
    email: str,
    *,
    now: datetime,
    policy: LockoutPolicy,
) -> LockoutVerdict:
    """Return whether *email* is currently locked and its remaining cool-down.

    Runs inside the caller's active transaction. Break-glass accounts are
    exempt. The lookup is keyed by the email hash, so it answers identically
    for an existing and a non-existing address.
    """
    key = email_hash(email)
    if await _is_break_glass_email(session, email):
        return LockoutVerdict(locked=False, email_hash=key, exempt=True)

    result = await session.execute(select(LoginLockout).where(LoginLockout.email_hash == key))
    row = result.scalar_one_or_none()
    if row is None or row.locked_until is None:
        return LockoutVerdict(locked=False, email_hash=key)

    now_utc = _as_utc(now)
    locked_until = _as_utc(row.locked_until)
    remaining = (locked_until - now_utc).total_seconds()
    if remaining <= 0:
        return LockoutVerdict(locked=False, email_hash=key)
    return LockoutVerdict(
        locked=True,
        retry_after_seconds=max(1, math.ceil(remaining)),
        email_hash=key,
        strike_count=row.strike_count or 0,
        locked_until=locked_until,
    )


async def record_account_failure(
    session: AsyncSession,
    email: str,
    *,
    now: datetime,
    policy: LockoutPolicy,
) -> LockoutVerdict:
    """Record one failed credential attempt for *email* inside the caller's tx.

    Starts a fresh window when the previous one expired, increments the failure
    counter, and arms an escalating cool-down once the threshold is reached.
    When the lockout is armed the failure counter is reset and the next window
    starts only after the cool-down expires; the strike count is retained so a
    repeat lockout escalates.
    """
    key = email_hash(email)
    if await _is_break_glass_email(session, email):
        return LockoutVerdict(locked=False, email_hash=key, exempt=True)

    now_utc = _as_utc(now)
    row = await _load_for_update(session, key)
    if row is None:
        row = await _create_row(session, key)

    window_expired = row.window_started_at is None or _as_utc(row.window_started_at) + timedelta(seconds=policy.window_seconds) <= now_utc
    if window_expired:
        row.window_started_at = now_utc
        row.failure_count = 0

    row.failure_count = (row.failure_count or 0) + 1
    row.last_failed_at = now_utc

    locked_until: datetime | None = None
    retry_after = 0
    triggered = False
    if row.failure_count >= policy.max_attempts:
        row.strike_count = (row.strike_count or 0) + 1
        retry_after = compute_lockout_seconds(row.strike_count, policy)
        locked_until = now_utc + timedelta(seconds=retry_after)
        row.locked_until = locked_until
        row.failure_count = 0
        row.window_started_at = None
        triggered = True

    await session.flush()
    await _maybe_prune(session, now=now_utc, policy=policy)
    return LockoutVerdict(
        locked=triggered,
        retry_after_seconds=retry_after,
        email_hash=key,
        strike_count=row.strike_count or 0,
        lockout_triggered=triggered,
        locked_until=locked_until,
    )


async def reset_account_failures(session: AsyncSession, email: str) -> None:
    """Clear the per-account failure state after a successful login."""
    await session.execute(delete(LoginLockout).where(LoginLockout.email_hash == email_hash(email)))


async def _load_for_update(session: AsyncSession, key: str) -> LoginLockout | None:
    """Load the lockout row for *key*, serialising concurrent writers."""
    result = await session.execute(select(LoginLockout).where(LoginLockout.email_hash == key).with_for_update())
    return result.scalar_one_or_none()


async def _create_row(session: AsyncSession, key: str) -> LoginLockout:
    """Create the row for *key*, tolerating a concurrent first-failure race."""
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
    """Opportunistically remove stale rows, at most once per interval/process."""
    global _last_prune_monotonic
    monotonic_now = time.monotonic()
    if _last_prune_monotonic is not None and monotonic_now - _last_prune_monotonic < _PRUNE_INTERVAL_SECONDS:
        return
    _last_prune_monotonic = monotonic_now
    retention = policy.max_lockout_seconds + policy.window_seconds
    cutoff = now - timedelta(seconds=retention)
    stale_keys = select(LoginLockout.email_hash).where(LoginLockout.last_failed_at < cutoff).limit(_PRUNE_BATCH_SIZE)
    await session.execute(delete(LoginLockout).where(LoginLockout.email_hash.in_(stale_keys)))
