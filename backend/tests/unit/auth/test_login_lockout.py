"""Unit tests for the durable per-account login lockout (FAR-3496).

Exercised against a REAL SQLite database so the window arithmetic, escalation,
reset, expiry, pruning and the insert-race recovery run through real SQL.
"""

from __future__ import annotations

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
    _create_row,
    check_account_lockout,
    compute_lockout_seconds,
    email_hash,
    normalize_email,
    policy_from_settings,
    record_account_failure,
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


async def _add_account(maker: async_sessionmaker[AsyncSession], *, email: str, break_glass: bool) -> None:
    async with maker() as session, session.begin():
        session.add(
            Account(
                id=uuid.uuid4(),
                email=email,
                display_name="Test User",
                is_break_glass=break_glass,
                break_glass_expires_at=_NOW + timedelta(hours=1) if break_glass else None,
            )
        )


async def _lock_rows(maker: async_sessionmaker[AsyncSession]) -> list[LoginLockout]:
    async with maker() as session:
        result = await session.execute(select(LoginLockout))
        return list(result.scalars().all())


class TestPolicyHelpers:
    def test_normalize_and_hash_are_case_and_whitespace_insensitive(self) -> None:
        assert normalize_email("  User@Example.COM ") == "user@example.com"
        assert email_hash(" User@Example.COM ") == email_hash("user@example.com")

    def test_hash_is_sha256_hex_and_does_not_embed_the_email(self) -> None:
        value = email_hash("user@example.com")
        assert len(value) == 64
        assert "user@example.com" not in value
        assert int(value, 16) >= 0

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
    async def test_check_without_a_row_is_unlocked(self, maker: async_sessionmaker[AsyncSession]) -> None:
        async with maker() as session, session.begin():
            verdict = await check_account_lockout(session, "nobody@example.com", now=_NOW, policy=_POLICY)
        assert verdict.locked is False
        assert verdict.retry_after_seconds == 0

    async def test_failures_below_threshold_do_not_lock(self, maker: async_sessionmaker[AsyncSession]) -> None:
        async with maker() as session, session.begin():
            first = await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
            second = await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
        assert first.lockout_triggered is False
        assert second.lockout_triggered is False
        async with maker() as session, session.begin():
            verdict = await check_account_lockout(session, "user@example.com", now=_NOW, policy=_POLICY)
        assert verdict.locked is False

    async def test_threshold_arms_lockout_with_retry_after_and_expiry(self, maker: async_sessionmaker[AsyncSession]) -> None:
        async with maker() as session, session.begin():
            for _ in range(3):
                verdict = await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
        assert verdict.lockout_triggered is True
        assert verdict.retry_after_seconds == 60
        assert verdict.locked_until == _NOW + timedelta(seconds=60)
        assert verdict.strike_count == 1

        async with maker() as session, session.begin():
            at_trigger = await check_account_lockout(session, "user@example.com", now=_NOW, policy=_POLICY)
            mid_lockout = await check_account_lockout(session, "user@example.com", now=_NOW + timedelta(seconds=30), policy=_POLICY)
            at_expiry = await check_account_lockout(session, "user@example.com", now=_NOW + timedelta(seconds=60), policy=_POLICY)
        assert at_trigger.locked is True
        assert at_trigger.retry_after_seconds == 60
        assert mid_lockout.locked is True
        assert mid_lockout.retry_after_seconds == 30
        assert at_expiry.locked is False

    async def test_window_expiry_resets_the_failure_counter(self, maker: async_sessionmaker[AsyncSession]) -> None:
        async with maker() as session, session.begin():
            await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
            await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
        later = _NOW + timedelta(seconds=61)
        async with maker() as session, session.begin():
            after_window = await record_account_failure(session, "user@example.com", now=later, policy=_POLICY)
        assert after_window.lockout_triggered is False

        async with maker() as session, session.begin():
            second = await record_account_failure(session, "user@example.com", now=later, policy=_POLICY)
            third = await record_account_failure(session, "user@example.com", now=later, policy=_POLICY)
        assert second.lockout_triggered is False
        assert third.lockout_triggered is True

    async def test_repeat_lockouts_escalate_and_cap(self, maker: async_sessionmaker[AsyncSession]) -> None:
        now = _NOW
        retry_afters: list[int] = []
        for _ in range(4):
            async with maker() as session, session.begin():
                for _ in range(3):
                    verdict = await record_account_failure(session, "user@example.com", now=now, policy=_POLICY)
            retry_afters.append(verdict.retry_after_seconds)
            now = verdict.locked_until + timedelta(seconds=1) if verdict.locked_until is not None else now + timedelta(seconds=1)
        assert retry_afters == [60, 120, 180, 180]

    async def test_reset_clears_failures_strikes_and_lock(self, maker: async_sessionmaker[AsyncSession]) -> None:
        async with maker() as session, session.begin():
            await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
            await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
            await reset_account_failures(session, "user@example.com")
        assert not await _lock_rows(maker)

        async with maker() as session, session.begin():
            verdict = await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
            state = await check_account_lockout(session, "user@example.com", now=_NOW, policy=_POLICY)
        assert verdict.lockout_triggered is False
        assert verdict.strike_count == 0
        assert state.locked is False

    async def test_break_glass_account_is_exempt_from_tracking(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(maker, email="break-glass-abc@farna.dev", break_glass=True)
        async with maker() as session, session.begin():
            for _ in range(5):
                verdict = await record_account_failure(session, "break-glass-abc@farna.dev", now=_NOW, policy=_POLICY)
            check = await check_account_lockout(session, "break-glass-abc@farna.dev", now=_NOW, policy=_POLICY)
        assert verdict.exempt is True
        assert verdict.lockout_triggered is False
        assert check.exempt is True
        assert check.locked is False
        assert not await _lock_rows(maker)

    async def test_normal_account_is_not_treated_as_break_glass(self, maker: async_sessionmaker[AsyncSession]) -> None:
        await _add_account(maker, email="user@example.com", break_glass=False)
        async with maker() as session, session.begin():
            verdict = await check_account_lockout(session, "user@example.com", now=_NOW, policy=_POLICY)
        assert verdict.exempt is False

    async def test_unknown_and_existing_emails_lock_identically(self, maker: async_sessionmaker[AsyncSession]) -> None:
        """The lockout response must not distinguish an existing account from an unknown one."""
        await _add_account(maker, email="known@example.com", break_glass=False)
        async with maker() as session, session.begin():
            for _ in range(3):
                await record_account_failure(session, "known@example.com", now=_NOW, policy=_POLICY)
                await record_account_failure(session, "unknown@example.com", now=_NOW, policy=_POLICY)
        async with maker() as session, session.begin():
            known = await check_account_lockout(session, "known@example.com", now=_NOW, policy=_POLICY)
            unknown = await check_account_lockout(session, "unknown@example.com", now=_NOW, policy=_POLICY)
        assert known.locked is True
        assert unknown.locked is True
        assert known.retry_after_seconds == unknown.retry_after_seconds
        assert known.strike_count == unknown.strike_count
        assert known.email_hash != unknown.email_hash


class TestPersistenceAndMaintenance:
    async def test_lockout_survives_engine_restart(self, tmp_path: Any) -> None:
        """A fresh engine (process restart) still observes the lockout row."""
        db_path = tmp_path / "restart.db"
        engine_one, maker_one = await _make_maker(db_path)
        async with maker_one() as session, session.begin():
            for _ in range(3):
                await record_account_failure(session, "user@example.com", now=_NOW, policy=_POLICY)
        await engine_one.dispose()

        engine_two, maker_two = await _make_maker(db_path)
        try:
            async with maker_two() as session, session.begin():
                verdict = await check_account_lockout(session, "user@example.com", now=_NOW, policy=_POLICY)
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

        async with maker() as session, session.begin():
            await record_account_failure(session, "trigger@example.com", now=_NOW, policy=_POLICY)
        remaining = {row.email_hash for row in await _lock_rows(maker)}
        assert stale_key not in remaining
        assert fresh_key in remaining

        throttled_stale_key = email_hash("throttled-stale@example.com")
        async with maker() as session, session.begin():
            session.add(LoginLockout(email_hash=throttled_stale_key, failure_count=1, last_failed_at=old))
        async with maker() as session, session.begin():
            await record_account_failure(session, "trigger2@example.com", now=_NOW, policy=_POLICY)
        after_throttle = {row.email_hash for row in await _lock_rows(maker)}
        assert throttled_stale_key in after_throttle
