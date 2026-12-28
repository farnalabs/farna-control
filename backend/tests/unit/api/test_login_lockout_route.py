"""Route-level tests for per-account login lockout."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import bcrypt
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import get_db_session
from farna.api.routes.auth import (
    _audit_account_lockout_fail_open,
    _reset_account_failures_fail_open,
)
from farna.api.routes.auth import router as auth_router
from farna.auth.login_lockout import LockoutVerdict
from farna.core.audit_coverage import audit_session
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.login_lockout import LoginLockout
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import SYSTEM_ORG_ID, Organisation
from farna.db.models.token_family import TokenFamily
from farna.settings import Settings, get_settings

_PASSWORD = "correct-horse-battery-staple"
_PASSWORD_HASH = bcrypt.hashpw(_PASSWORD.encode(), bcrypt.gensalt(4)).decode()
_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_EMAIL = "user@example.com"
_BREAK_GLASS_EMAIL = "break-glass-0123456789abcdef@farna.dev"

_TABLES = (
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    TokenFamily.__table__,
    EnvironmentProfile.__table__,
    LoginLockout.__table__,
    AuditEvent.__table__,
    AuditChainHead.__table__,
)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://localhost/test",
        "secret_key": "a" * 32,
        "fernet_key": "a" * 32,
        "csrf_enabled": False,
        "auth_rate_limit_enabled": False,
        "redis_url": "",
        "auth_account_max_attempts": 2,
        "auth_account_window_seconds": 60,
        "auth_account_lockout_seconds": 60,
        "auth_account_max_lockout_seconds": 180,
    }
    base.update(overrides)
    return Settings(**base)


class _RotatingClientIP:
    def __init__(self, app: Any, ips: list[str]) -> None:
        self._app = app
        self._ips = ips
        self._calls = 0

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            ip = self._ips[min(self._calls, len(self._ips) - 1)]
            self._calls += 1
            scope = {**scope, "client": (ip, 40000 + self._calls)}
        await self._app(scope, receive, send)


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'login_lockout_route.db'}")
    async with engine.begin() as conn:
        for table in _TABLES:
            await conn.run_sync(lambda sync, t=table: t.create(sync, checkfirst=True))
    try:
        yield async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    finally:
        await engine.dispose()


@pytest.fixture
def clock() -> dict[str, datetime]:
    return {"now": _NOW}


@pytest.fixture
def app(
    maker: async_sessionmaker[AsyncSession],
    clock: dict[str, datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Settings], FastAPI]:
    monkeypatch.setattr("farna.api.routes.auth.get_clock", lambda: clock["now"])

    def _build(settings: Settings) -> FastAPI:
        application = FastAPI()
        application.include_router(auth_router)

        async def override_session() -> AsyncIterator[AsyncSession]:
            async with maker() as session:
                yield session

        async def override_audit_session() -> AsyncIterator[AsyncSession]:
            async with maker() as session:
                yield session

        application.dependency_overrides[get_settings] = lambda: settings
        application.dependency_overrides[get_db_session] = override_session
        application.dependency_overrides[audit_session] = override_audit_session
        return application

    return _build


def _client(application: FastAPI, ips: list[str] | None = None) -> httpx.AsyncClient:
    asgi = _RotatingClientIP(application, ips) if ips is not None else application
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://test")


async def _seed_account(
    maker: async_sessionmaker[AsyncSession],
    *,
    email: str,
    break_glass: bool = False,
    with_membership: bool = True,
) -> tuple[uuid.UUID, uuid.UUID]:
    account_id = uuid.uuid4()
    org_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(Organisation(id=org_id, name="Test Org", slug=f"org-{org_id.hex[:8]}", settings_json={}))
        session.add(
            Account(
                id=account_id,
                email=email,
                display_name="Test User",
                password_hash=_PASSWORD_HASH,
                active=True,
                is_break_glass=break_glass,
                break_glass_expires_at=datetime.now(UTC) + timedelta(hours=1) if break_glass else None,
            )
        )
        if with_membership:
            session.add(OrgMembership(account_id=account_id, organisation_id=org_id, role="admin"))
    return account_id, org_id


async def _login(client: httpx.AsyncClient, email: str, password: str, *, org_slug: str | None = None) -> httpx.Response:
    body: dict[str, Any] = {"email": email, "password": password}
    if org_slug is not None:
        body["org_slug"] = org_slug
    return await client.post("/api/v1/auth/login", json=body)


async def _lock_rows(maker: async_sessionmaker[AsyncSession]) -> list[LoginLockout]:
    async with maker() as session, session.begin():
        result = await session.execute(select(LoginLockout))
        return list(result.scalars().all())


async def _audit_events(maker: async_sessionmaker[AsyncSession], event_type: str) -> list[AuditEvent]:
    async with maker() as session, session.begin():
        result = await session.execute(select(AuditEvent).where(AuditEvent.event_type == event_type))
        return list(result.scalars().all())


async def test_lockout_blocks_correct_password_after_rotating_ip_failures(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings())
    async with _client(application, ips=["203.0.113.1", "203.0.113.2", "203.0.113.3"]) as client:
        first = await _login(client, _EMAIL, "wrong-1")
        second = await _login(client, _EMAIL, "wrong-2")
        blocked = await _login(client, _EMAIL, _PASSWORD)
    assert first.status_code == 401
    assert second.status_code == 401
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    assert blocked.json()["detail"] == "Too many failed login attempts. Try again later."


async def test_unknown_and_known_emails_lock_with_the_same_response(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings())
    async with _client(application, ips=["198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.4", "198.51.100.5", "198.51.100.6"]) as client:
        for _ in range(2):
            await _login(client, _EMAIL, "wrong")
            await _login(client, "unknown@example.com", "wrong")
        known = await _login(client, _EMAIL, _PASSWORD)
        unknown = await _login(client, "unknown@example.com", "wrong")
    assert known.status_code == 429
    assert unknown.status_code == 429
    assert known.json() == unknown.json()
    assert known.headers["Retry-After"] == unknown.headers["Retry-After"]


async def test_successful_login_resets_the_failure_counter(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings())
    async with _client(application) as client:
        wrong = await _login(client, _EMAIL, "wrong")
        success = await _login(client, _EMAIL, _PASSWORD)
        after_success_one = await _login(client, _EMAIL, "wrong")
        after_success_two = await _login(client, _EMAIL, "wrong")
        locked = await _login(client, _EMAIL, "wrong")
    assert wrong.status_code == 401
    assert success.status_code == 200
    assert after_success_one.status_code == 401
    assert after_success_two.status_code == 401
    assert locked.status_code == 429


async def test_lockout_expires_after_the_cool_down(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    clock: dict[str, datetime],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings())
    async with _client(application) as client:
        await _login(client, _EMAIL, "wrong")
        await _login(client, _EMAIL, "wrong")
        armed = await _login(client, _EMAIL, "wrong")
        during = await _login(client, _EMAIL, _PASSWORD)
        clock["now"] = _NOW + timedelta(seconds=61)
        after = await _login(client, _EMAIL, _PASSWORD)
    assert armed.status_code == 429
    assert during.status_code == 429
    assert after.status_code == 200


async def test_break_glass_account_is_never_locked_out(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_BREAK_GLASS_EMAIL, break_glass=True)
    application = app(_settings())
    async with _client(application) as client:
        responses = [await _login(client, _BREAK_GLASS_EMAIL, "wrong") for _ in range(4)]
    assert [response.status_code for response in responses] == [401, 401, 401, 401]
    assert not await _lock_rows(maker)


async def test_lockout_trigger_emits_an_audit_event_without_the_email(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id, org_id = await _seed_account(maker, email=_EMAIL)
    spy_set_rls = AsyncMock()
    monkeypatch.setattr("farna.api.routes.auth.set_rls_org", spy_set_rls)
    application = app(_settings())
    async with _client(application) as client:
        await _login(client, _EMAIL, "wrong")
        await _login(client, _EMAIL, "wrong")
        await _login(client, _EMAIL, "wrong")
    events = await _audit_events(maker, "login_account_locked")
    assert len(events) == 1
    assert events[0].organisation_id == org_id
    assert events[0].resource_id == account_id
    payload = events[0].payload_json
    assert payload["strike_count"] == 1
    assert payload["retry_after_seconds"] == 60
    assert _EMAIL not in str(payload)
    assert payload["email_hash"]
    assert any(call.args[1] == org_id for call in spy_set_rls.await_args_list)


async def test_audit_failure_does_not_undo_the_lockout(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    monkeypatch.setattr("farna.api.routes.auth.append_audit_event", AsyncMock(side_effect=RuntimeError("audit down")))
    application = app(_settings())
    async with _client(application) as client:
        await _login(client, _EMAIL, "wrong")
        await _login(client, _EMAIL, "wrong")
        with caplog.at_level("WARNING", logger="farna.api.routes.auth"):
            armed = await _login(client, _EMAIL, "wrong")
        blocked = await _login(client, _EMAIL, _PASSWORD)
    assert armed.status_code == 429
    assert blocked.status_code == 429
    assert "auth.account_lockout_audit_failed" in caplog.text


async def test_lockout_can_be_disabled_by_setting(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings(auth_account_lockout_enabled=False))
    async with _client(application) as client:
        responses = [await _login(client, _EMAIL, "wrong") for _ in range(3)]
    assert [response.status_code for response in responses] == [401, 401, 401]
    assert not await _lock_rows(maker)


async def test_lockout_attempt_error_fails_closed(
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "farna.api.routes.auth.begin_login_attempt",
        AsyncMock(side_effect=SQLAlchemyError("lockout store down")),
    )
    application = app(_settings())
    async with _client(application) as client:
        response = await _login(client, _EMAIL, _PASSWORD)
    assert response.status_code == 503


async def test_reset_error_fails_closed(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    monkeypatch.setattr(
        "farna.api.routes.auth.reset_account_failures",
        AsyncMock(side_effect=SQLAlchemyError("lockout store down")),
    )
    application = app(_settings())
    async with _client(application) as client:
        response = await _login(client, _EMAIL, _PASSWORD)
    assert response.status_code == 503


async def test_locked_attempt_charges_the_per_ip_limiter(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    limiter = AsyncMock()
    monkeypatch.setattr("farna.api.routes.auth.get_auth_rate_limiter", lambda _settings: limiter)
    application = app(_settings())
    async with _client(application) as client:
        await _login(client, _EMAIL, "wrong")
        await _login(client, _EMAIL, "wrong")
        locked = await _login(client, _EMAIL, _PASSWORD)
    assert locked.status_code == 429
    assert limiter.record_failure.await_count == 3


async def test_wrong_org_403_does_not_accumulate_attempts(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
) -> None:
    await _seed_account(maker, email=_EMAIL)
    application = app(_settings(multi_org_enabled=True))
    async with _client(application) as client:
        responses = [await _login(client, _EMAIL, _PASSWORD, org_slug="missing") for _ in range(3)]
    assert [response.status_code for response in responses] == [403, 403, 403]


async def test_lockout_audit_propagates_cancelled_error(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    monkeypatch.setattr(
        "farna.api.routes.auth.append_audit_event",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    verdict = LockoutVerdict(locked=True, email_hash="abc", strike_count=1, retry_after_seconds=60)
    async with maker() as session:
        with pytest.raises(asyncio.CancelledError):
            await _audit_account_lockout_fail_open(session, verdict, email=_EMAIL)


async def test_reset_fail_open_propagates_cancelled_error(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "farna.api.routes.auth.reset_account_failures",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    async with maker() as session:
        with pytest.raises(asyncio.CancelledError):
            await _reset_account_failures_fail_open(session, _EMAIL)


async def test_lockout_disabled_successful_login_skips_reset(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    reset_spy = AsyncMock()
    monkeypatch.setattr("farna.api.routes.auth.reset_account_failures", reset_spy)
    application = app(_settings(auth_account_lockout_enabled=False))
    async with _client(application) as client:
        response = await _login(client, _EMAIL, _PASSWORD)
    assert response.status_code == 200
    reset_spy.assert_not_awaited()


async def test_lockout_audit_without_membership_uses_system_org(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    account_id, _ = await _seed_account(maker, email=_EMAIL, with_membership=False)
    marker = "no-membership-marker"
    verdict = LockoutVerdict(locked=True, email_hash=marker, strike_count=1, retry_after_seconds=60, lockout_triggered=True)
    async with maker() as session:
        await _audit_account_lockout_fail_open(session, verdict, email=_EMAIL)
    events = await _audit_events(maker, "login_account_locked")
    assert len(events) == 1
    assert events[0].organisation_id == SYSTEM_ORG_ID
    assert events[0].resource_id == account_id
    assert events[0].payload_json["email_hash"] == marker


async def test_wrong_org_reset_failure_is_fail_open(
    maker: async_sessionmaker[AsyncSession],
    app: Callable[[Settings], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed_account(maker, email=_EMAIL)
    monkeypatch.setattr(
        "farna.api.routes.auth.reset_account_failures",
        AsyncMock(side_effect=[None, SQLAlchemyError("reset down")]),
    )
    application = app(_settings(multi_org_enabled=True))
    async with _client(application) as client:
        with caplog.at_level("WARNING", logger="farna.api.routes.auth"):
            response = await _login(client, _EMAIL, _PASSWORD, org_slug="missing")
    assert response.status_code == 403
    assert "auth.account_lockout_reset_failed" in caplog.text
