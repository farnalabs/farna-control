"""Integration tests for durable per-account lockout persistence and audit RLS."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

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


@pytest.mark.asyncio
async def test_lockout_audit_event_lands_in_the_accounts_org(
    db_engine: AsyncEngine,
    migrated_db_url: str,
) -> None:
    marker = f"audit-known-{uuid.uuid4().hex}"
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    email = f"known-audit-{uuid.uuid4().hex}@example.com"
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Audit Org {org_id.hex[:8]}", "slug": f"audit-org-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": email, "name": f"Audit User {account_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:id, :aid, :oid, 'admin')"),
            {"id": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )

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
            await _audit_account_lockout_fail_open(session, verdict, email=email)

        async with maker() as session, session.begin():
            await set_rls_org(session, org_id)
            events = (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.organisation_id == org_id,
                        AuditEvent.event_type == "login_account_locked",
                        AuditEvent.resource_id == account_id,
                    )
                )
            ).scalars()
            assert any((event.payload_json or {}).get("email_hash") == marker for event in events)
    finally:
        await engine.dispose()
