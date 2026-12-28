"""Unit tests for the durable per-account login lockout."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.auth import login_lockout
from farna.auth.login_lockout import (
    LockoutPolicy,
    LockoutVerdict,
    _create_row,
    begin_login_attempt,
    compute_lockout_seconds,
    email_hash,
    normalize_email,
    policy_from_settings,
    reset_account_failures,
)
from farna.db.models.account import Account
from farna.db.models.login_lockout import LoginLockout
from farna.settings import Settings

_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_POLICY = LockoutPolicy(max_attempts=3, window_seconds=60, lockout_seconds=60, max_lockout_seconds=180)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": "a" * 32,
        "fernet_key": "a" * 32,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _reset_prune_throttle() -> Iterator[None]:
    saved = login_lockout._last_prune_monotonic
    login_lockout._last_prune_monotonic = None
    yield
    login_lockout._last_prune_monotonic = saved


async def _make_maker(db_path: Any) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: LoginLockout.__table__.create(sync, checkfirst=True))
        await conn.run_sync(lambda sync: Account.__table__.create(sync, checkfirst=True))
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine, session_maker = await _make_maker(tmp_path / "login_lockout.db")
    try:
        yield session_maker
    finally:
        await engine.dispose()


async def _add_account(
    maker: async_sessionmaker[AsyncSession],
    *,
    email: str,
    break_glass: bool,
    expires_at: datetime | None = None,
) -> None:
    async with maker() as session, session.begin():
        session.add(
            Account(
                id=uuid.uuid4(),
                email=email,
                display_name="Test User",
                active=True,
                is_break_glass=break_glass,
                break_glass_expires_at=expires_at,
            )
        )


async def _lock_rows(maker: async_sessionmaker[AsyncSession]) -> list[LoginLockout]:
    async with maker() as session, session.begin():
        result = await session.execute(select(LoginLockout))
        return list(result.scalars().all())


async def _attempt(maker: async_sessionmaker[AsyncSession], email: str, now: datetime = _NOW) -> LockoutVerdict:
    async with maker() as session, session.begin():
        return await begin_login_attempt(session, email, now=now, policy=_POLICY)


class TestPolicyHelpers:
    def test_normalize_and_hash_are_case_and_whitespace_insensitive(self) -> None:
        assert normalize_email("  User@Example.COM ") == "user@example.com"
        assert email_hash(" User@Example.COM ") == email_hash("user@example.com")

    def test_hash_is_sha256_hex_and_does_not_embed_the_email(self) -> None:
        value = email_hash("user@example.com")
        assert len(value) == 64
        assert "user@example.com" not in value
        assert value == hashlib.sha256(b"user@example.com").hexdigest()

    def test_compute_lockout_seconds_escalates_and_caps(self) -> None:
        assert compute_lockout_seconds(1, _POLICY) == 60
        assert compute_lockout_seconds(2, _POLICY) == 120
        assert compute_lockout_seconds(3, _POLICY) == 180
        assert compute_lockout_seconds(4, _POLICY) == 180

    def test_compute_lockout_seconds_treats_non_positive_strike_as_one(self) -> None:
        assert compute_lockout_seconds(0, _POLICY) == 60
        assert compute_lockout_seconds(-5, _POLICY) == 60

    def test_compute_lockout_seconds_handles_a_huge_strike_without_overflow(self) -> None:
        assert compute_lockout_seconds(10**9, _POLICY) == 180

    def test_policy_from_settings_maps_each_threshold(self) -> None:
        policy = policy_from_settings(
            _settings(
                auth_account_max_attempts=7,
                auth_account_window_seconds=120,
                auth_account_lockout_seconds=300,
                auth_account_max_lockout_seconds=900,
            )
        )
        assert policy.max_attempts == 7
        assert policy.window_seconds == 120
        assert policy.lockout_seconds == 300
        assert policy.max_lockout_seconds == 900

    def test_settings_reject_a_max_lockout_below_the_base(self) -> None:
        with pytest.raises(ValidationError):
            _settings(auth_account_lockout_seconds=120, auth_account_max_lockout_seconds=60)


class TestLockoutLifecycle:
    async def test_first_attempt_without_a_row_is_allowed(self, maker: async_sessionmaker[AsyncSession]) -> None:
        verdict = await _attempt(maker, "nobody@example.com")
        assert verdict.locked is False
        assert verdict.retry_after_seconds == 0

    async def test_threshold_arms_lockout_with_retry_after_and_expiry(self, maker: async_sessionmaker[AsyncSession]) -> None:
        for _ in range(3):
            allowed = await _attempt(maker, "user@example.com")
            assert allowed.locked is False

        triggered = await _attempt(maker, "user@example.com")
        assert triggered.locked is True
        assert triggered.lockout_triggered is True
        assert triggered.retry_after_seconds == 60
        assert triggered.locked_until == _NOW + timedelta(seconds=60)
        assert triggered.strike_count == 1

        at_trigger = await _attempt(maker, "user@example.com")
        mid_lockout = await _attempt(maker, "user@example.com", now=_NOW + timedelta(seconds=30))
        at_expiry = await _attempt(maker, "user@example.com", now=_NOW + timedelta(seconds=60))
        assert at_trigger.locked is True
        assert at_trigger.retry_after_seconds == 60
        assert mid_lockout.locked is True
        assert mid_lockout.retry_after_seconds == 30
        assert at_expiry.locked is False

    async def test_locked_attempts_do_not_extend_the_cool_down(self, maker: async_sessionmaker[AsyncSession]) -> None:
        for _ in range(4):
            await _attempt(maker, "user@example.com")
        async with maker() as session, session.begin():
            row_before = (await session.execute(select(LoginLockout))).scalar_one()
            locked_until_before = row_before.locked_until
            strike_before = row_before.strike_count
        await _attempt(maker, "user@example.com", now=_NOW + timedelta(seconds=10))
        async with maker() as session, session.begin():
            row_after = (await session.execute(select(LoginLockout))).scalar_one()
            assert row_after.locked_until == locked_until_before
            assert row_after.strike_count == strike_before

    async def test_window_expiry_resets_the_attempt_counter(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _attempt(maker, "user@example.com")
        await _attempt(maker, "user@example.com")
        later = _NOW + timedelta(seconds=61)
        for _ in range(3):
            verdict = await _attempt(maker, "user@example.com", now=later)
            assert verdict.locked is False
        triggered = await _attempt(maker, "user@example.com", now=later)
        assert triggered.locked is True

    async def test_repeat_lockouts_escalate_and_cap(self, maker: async_sessionmaker[AsyncSession]) -> None:
        now = _NOW
        retry_afters: list[int] = []
        for _ in range(4):
            for _ in range(4):
                verdict = await _attempt(maker, "user@example.com", now=now)
            retry_afters.append(verdict.retry_after_seconds)
            now = verdict.locked_until + timedelta(seconds=1) if verdict.locked_until is not None else now + timedelta(seconds=1)
        assert retry_afters == [60, 120, 180, 180]

    async def test_reset_clears_attempts_strikes_and_lock(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _attempt(maker, "user@example.com")
        await _attempt(maker, "user@example.com")
        async with maker() as session, session.begin():
            await reset_account_failures(session, "user@example.com")
        assert not await _lock_rows(maker)

        for _ in range(3):
            allowed = await _attempt(maker, "user@example.com")
            assert allowed.locked is False
        triggered = await _attempt(maker, "user@example.com")
        assert triggered.locked is True
        assert triggered.strike_count == 1

    async def test_live_break_glass_account_is_exempt_from_tracking(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(
            maker,
            email="break-glass-abc@farna.dev",
            break_glass=True,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        for _ in range(5):
            verdict = await _attempt(maker, "break-glass-abc@farna.dev")
            assert verdict.exempt is True
            assert verdict.locked is False
        assert not await _lock_rows(maker)

    async def test_expired_break_glass_account_is_not_exempt(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(
            maker,
            email="break-glass-old@farna.dev",
            break_glass=True,
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        verdict = await _attempt(maker, "break-glass-old@farna.dev")
        assert verdict.exempt is False

    async def test_normal_account_is_not_treated_as_break_glass(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(maker, email="user@example.com", break_glass=False)
        verdict = await _attempt(maker, "user@example.com")
        assert verdict.exempt is False

    async def test_unknown_and_existing_emails_lock_identically(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(maker, email="known@example.com", break_glass=False)
        for _ in range(3):
            await _attempt(maker, "known@example.com")
            await _attempt(maker, "unknown@example.com")
        known = await _attempt(maker, "known@example.com")
        unknown = await _attempt(maker, "unknown@example.com")
        assert known.locked is True
        assert unknown.locked is True
        assert known.retry_after_seconds == unknown.retry_after_seconds
        assert known.strike_count == unknown.strike_count
        assert known.email_hash != unknown.email_hash


class TestPersistenceAndMaintenance:
    async def test_lockout_survives_engine_restart(self, tmp_path: Any) -> None:
        db_path = tmp_path / "restart.db"
        engine_one, maker_one = await _make_maker(db_path)
        for _ in range(4):
            await _attempt(maker_one, "user@example.com")
        await engine_one.dispose()

        engine_two, maker_two = await _make_maker(db_path)
        try:
            verdict = await _attempt(maker_two, "user@example.com")
            assert verdict.locked is True
            assert verdict.retry_after_seconds == 60
        finally:
            await engine_two.dispose()

    async def test_create_row_recovers_from_a_concurrent_insert(self, maker: async_sessionmaker[AsyncSession]) -> None:
        key = email_hash("race@example.com")
        async with maker() as session, session.begin():
            session.add(LoginLockout(email_hash=key, failure_count=2, strike_count=1))
        async with maker() as session, session.begin():
            row = await _create_row(session, key)
        assert row.email_hash == key
        assert row.failure_count == 2

    async def test_prune_removes_stale_rows_and_is_throttled(self, maker: async_sessionmaker[AsyncSession]) -> None:
        stale_key = email_hash("stale@example.com")
        fresh_key = email_hash("fresh@example.com")
        old = _NOW - timedelta(seconds=1000)
        async with maker() as session, session.begin():
            session.add(LoginLockout(email_hash=stale_key, failure_count=1, last_failed_at=old))
            session.add(LoginLockout(email_hash=fresh_key, failure_count=1, last_failed_at=_NOW))

        await _attempt(maker, "trigger@example.com")
        remaining = {row.email_hash for row in await _lock_rows(maker)}
        assert stale_key not in remaining
        assert fresh_key in remaining

        throttled_stale_key = email_hash("throttled-stale@example.com")
        async with maker() as session, session.begin():
            session.add(LoginLockout(email_hash=throttled_stale_key, failure_count=1, last_failed_at=old))
        await _attempt(maker, "trigger2@example.com")
        after_throttle = {row.email_hash for row in await _lock_rows(maker)}
        assert throttled_stale_key in after_throttle

    async def test_prune_keeps_a_row_with_an_active_lockout(self, maker: async_sessionmaker[AsyncSession]) -> None:
        locked_key = email_hash("locked@example.com")
        async with maker() as session, session.begin():
            session.add(
                LoginLockout(
                    email_hash=locked_key,
                    failure_count=0,
                    last_failed_at=_NOW - timedelta(seconds=1000),
                    locked_until=_NOW + timedelta(seconds=300),
                )
            )
        await _attempt(maker, "trigger@example.com")
        remaining = {row.email_hash for row in await _lock_rows(maker)}
        assert locked_key in remaining

    async def test_prune_caps_tracked_accounts_and_evicts_oldest(
        self,
        maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(login_lockout, "_MAX_TRACKED_ACCOUNTS", 2)
        oldest = email_hash("oldest@example.com")
        middle = email_hash("middle@example.com")
        newest = email_hash("newest@example.com")
        async with maker() as session, session.begin():
            session.add(LoginLockout(email_hash=oldest, failure_count=1, last_failed_at=_NOW - timedelta(seconds=3)))
            session.add(LoginLockout(email_hash=middle, failure_count=1, last_failed_at=_NOW - timedelta(seconds=2)))
            session.add(LoginLockout(email_hash=newest, failure_count=1, last_failed_at=_NOW - timedelta(seconds=1)))

        await _attempt(maker, "trigger@example.com")
        remaining = {row.email_hash for row in await _lock_rows(maker)}
        assert oldest not in remaining
        assert middle not in remaining
        assert newest in remaining
        assert email_hash("trigger@example.com") in remaining

    async def test_prune_failure_is_isolated_from_the_attempt_record(
        self,
        maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def _boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("prune down")

        monkeypatch.setattr(login_lockout, "_prune_stale_rows", _boom)
        with caplog.at_level("WARNING", logger="farna.auth.login_lockout"):
            verdict = await _attempt(maker, "user@example.com")
        assert verdict.locked is False
        rows = await _lock_rows(maker)
        assert len(rows) == 1
        assert rows[0].failure_count == 1
        assert "auth.login_lockout_prune_failed" in caplog.text

    async def test_prune_cancellation_propagates(
        self,
        maker: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _cancel(*_args: object, **_kwargs: object) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(login_lockout, "_prune_stale_rows", _cancel)
        with pytest.raises(asyncio.CancelledError):
            await _attempt(maker, "user@example.com")
