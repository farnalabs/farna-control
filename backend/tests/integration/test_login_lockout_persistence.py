"""Integration tests for durable per-account lockout persistence and audit RLS."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from farna.api.routes.auth import _audit_account_lockout_fail_open
from farna.auth.login_lockout import (
    LockoutPolicy,
    LockoutVerdict,
    begin_login_attempt,
    email_hash,
)
from farna.db.models.audit_event import AuditEvent
from farna.db.models.login_lockout import LoginLockout
from farna.db.models.organisation import SYSTEM_ORG_ID
from farna.db.rls import set_rls_org
from tests.integration.conftest import build_farna_control_app_engine

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_POLICY = LockoutPolicy(max_attempts=3, window_seconds=60, lockout_seconds=60, max_lockout_seconds=180)


@pytest.mark.asyncio
async def test_per_account_lockout_persists_across_engine_restart(migrated_db_url: str) -> None:
    email = f"lockout-restart-{uuid.uuid4().hex}@example.com"

    engine_one = build_farna_control_app_engine(migrated_db_url)
    maker_one = async_sessionmaker(engine_one, expire_on_commit=False)
    try:
        async with maker_one() as session, session.begin():
            for _ in range(4):
                await begin_login_attempt(session, email, now=_NOW, policy=_POLICY)
    finally:
        await engine_one.dispose()

    engine_two = build_farna_control_app_engine(migrated_db_url)
    maker_two = async_sessionmaker(engine_two, expire_on_commit=False)
    try:
        async with maker_two() as session, session.begin():
            verdict = await begin_login_attempt(session, email, now=_NOW, policy=_POLICY)
        assert verdict.locked is True
        assert verdict.retry_after_seconds == 60

        async with maker_two() as session, session.begin():
            row = await session.get(LoginLockout, email_hash(email))
            assert row is not None
            await session.delete(row)
    finally:
        await engine_two.dispose()


@pytest.mark.asyncio
async def test_concurrent_attempts_cannot_exceed_threshold(migrated_db_url: str) -> None:
    email = f"lockout-race-{uuid.uuid4().hex}@example.com"
    engine = build_farna_control_app_engine(migrated_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _one() -> LockoutVerdict:
        async with maker() as session, session.begin():
            return await begin_login_attempt(session, email, now=_NOW, policy=_POLICY)

    try:
        verdicts = await asyncio.gather(*(_one() for _ in range(10)))
        allowed = [verdict for verdict in verdicts if not verdict.locked]
        denied = [verdict for verdict in verdicts if verdict.locked]
        assert len(allowed) == 3
        assert len(denied) == 7

        async with maker() as session, session.begin():
            row = await session.get(LoginLockout, email_hash(email))
            assert row is not None
            await session.delete(row)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lockout_audit_event_persists_under_app_role_rls(migrated_db_url: str) -> None:
    marker = f"audit-{uuid.uuid4().hex}"
    verdict = LockoutVerdict(
        locked=True,
        email_hash=marker,
        strike_count=1,
        retry_after_seconds=60,
        lockout_triggered=True,
        locked_until=_NOW,
    )
    engine = build_farna_control_app_engine(migrated_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as session:
            await _audit_account_lockout_fail_open(session, verdict, email="unknown-audit@example.com")

        async with maker() as session, session.begin():
            await set_rls_org(session, SYSTEM_ORG_ID)
            events = (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.organisation_id == SYSTEM_ORG_ID,
                        AuditEvent.event_type == "login_account_locked",
                    )
                )
            ).scalars()
            assert any((event.payload_json or {}).get("email_hash") == marker for event in events)
    finally:
        await engine.dispose()
