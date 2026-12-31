"""First-run admin setup API (FAR-3038).

Real SQLite (aiosqlite) tables, not a mock session: the endpoint's whole job is
to reuse the ``farna-control users add`` bootstrap path, so the test must
execute that path (default-org resolution, the FARNA_CONTROL_USERS seeder, the
admin escalation audit) and then assert the rows it produced.

The real Postgres advisory lock is replaced by an ``asyncio.Lock`` in the
concurrency test; that is the same guarded re-check the Postgres transaction
lock protects (the lock is held across the count and the commit).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request as StarletteRequest

from farna.api.constants import RETRY_AFTER_HEADER
from farna.api.dependencies import get_db_session
from farna.api.exception_handlers import http_exception_handler
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.api.routes import setup as setup_routes
from farna.api.routes.setup import is_loopback_host
from farna.api.routes.setup import router as setup_router
from farna.core.audit_coverage import audit_session
from farna.core.rate_limiter import AuthRateLimiter
from farna.db.models import Base
from farna.db.models.account import KIND_HUMAN, KIND_SERVICE, Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team
from farna.db.models.workspace import Workspace
from farna.settings import Settings, get_settings
from tests.unit.rate_limiter.helpers import make_redis_client

_VALID_PASSWORD = "C0rr3ct-Horse-Battery"
_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    Workspace.__table__,
    EnvironmentProfile.__table__,
    AuditEvent.__table__,
    AuditChainHead.__table__,
]


class FakeLimiter:
    """Minimal AuthRateLimiter double: records verdicts without Redis."""

    def __init__(self, *, allowed: bool = True, retry_after: int = 0) -> None:
        self.allowed = allowed
        self.retry_after = retry_after
        self.failures = 0
        self.successes = 0

    async def check_login(self, _ip: str) -> tuple[bool, int]:
        return self.allowed, self.retry_after

    async def record_failure(self, _ip: str) -> None:
        self.failures += 1

    async def record_success(self, _ip: str) -> None:
        self.successes += 1


class UnreachableRedisLimiter(FakeLimiter):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self._error = error or RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")

    async def check_login(self, _ip: str) -> tuple[bool, int]:
        raise self._error


def _settings(*, first_run_setup: bool = True) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
        first_run_setup=first_run_setup,
    )


@pytest.fixture
async def engine(tmp_path: Any) -> AsyncIterator[AsyncEngine]:
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'setup.db'}"
    eng = create_async_engine(db_url)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_TABLES)
    yield eng
    await eng.dispose()


@pytest.fixture
def maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def autobegin_disabled_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """The real DI session shape: ``autobegin=False`` (FAR-3043).

    ``dependencies.get_or_create_session_factory`` builds the API session with
    ``autobegin=False`` and leaves transaction management to the caller. The
    default ``maker`` lets SQLAlchemy autobegin on the first statement, which
    masked a route querying outside a transaction; this factory reproduces what
    the app actually serves.
    """
    return async_sessionmaker(engine, expire_on_commit=False, autobegin=False)


@pytest.fixture
def make_app(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., FastAPI]:
    def _make(
        limiter: FakeLimiter | None,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> FastAPI:
        factory = session_factory if session_factory is not None else maker
        app = FastAPI()
        app.include_router(setup_router)

        async def _session() -> AsyncIterator[AsyncSession]:
            async with factory() as session:
                yield session

        async def _audit_session() -> AsyncIterator[AsyncSession]:
            # The audited_system teardown normally opens its own process-wide
            # session; point it at the test database instead.
            async with maker() as session:
                yield session

        app.dependency_overrides[get_db_session] = _session
        app.dependency_overrides[audit_session] = _audit_session
        app.dependency_overrides[get_settings] = _settings
        monkeypatch.setattr(setup_routes, "get_auth_rate_limiter", lambda _settings: limiter)
        return app

    return _make


def _client(app: FastAPI, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 40000)),
        base_url="http://test",
    )


def _admin_payload(email: str = "admin@example.com", **overrides: Any) -> dict[str, Any]:
    return {"email": email, "password": _VALID_PASSWORD, "display_name": "First Admin", **overrides}


class TestIsLoopbackHost:
    @pytest.mark.parametrize("host", ["127.0.0.1", "127.1.2.3", "::1", "::ffff:127.0.0.1"])
    def test_accepts_loopback_addresses(self, host: str) -> None:
        assert is_loopback_host(host) is True

    @pytest.mark.parametrize(
        "host",
        ["10.0.0.5", "192.168.1.10", "::2", "::ffff:10.0.0.5", "example.com", "", None, "not-an-ip"],
        ids=[
            "private-ipv4",
            "lan-ipv4",
            "public-ipv6",
            "mapped-private-ipv4",
            "hostname",
            "empty",
            "none",
            "not-an-ip",
        ],
    )
    def test_fails_closed_on_non_loopback(self, host: str | None) -> None:
        assert is_loopback_host(host) is False


class TestIsPrivateOrLoopbackHost:
    @pytest.mark.parametrize(
        "host",
        ["127.0.0.1", "::1", "::ffff:127.0.0.1", "10.0.0.5", "172.16.0.1", "172.31.255.254", "192.168.1.10", "::ffff:192.168.1.10"],
        ids=["loopback-ipv4", "loopback-ipv6", "mapped-loopback", "private-10", "private-172-low", "private-172-high", "private-192", "mapped-private"],
    )
    def test_accepts_loopback_and_rfc1918(self, host: str) -> None:
        assert setup_routes.is_private_or_loopback_host(host) is True

    @pytest.mark.parametrize(
        "host",
        ["8.8.8.8", "203.0.113.5", "172.15.0.1", "172.32.0.1", "100.64.0.1", "169.254.1.1", "fd00::1", "::ffff:8.8.8.8", "example.com", "", None],
        ids=[
            "public-ipv4",
            "documentation-ipv4",
            "just-below-rfc1918",
            "just-above-rfc1918",
            "cgnat",
            "link-local",
            "ipv6-ula",
            "mapped-public",
            "hostname",
            "empty",
            "none",
        ],
    )
    def test_fails_closed_on_anything_else(self, host: str | None) -> None:
        assert setup_routes.is_private_or_loopback_host(host) is False


class TestSingleForwardedAddress:
    @pytest.mark.parametrize(
        "value",
        [None, "", "   ", ","],
        ids=["none", "empty", "whitespace-only", "empty-entry"],
    )
    def test_empty_or_missing_value_answers_none(self, value: str | None) -> None:
        assert setup_routes._single_forwarded_address(value) is None

    @pytest.mark.parametrize(
        "value",
        ["127.0.0.1, 10.0.0.5", "127.0.0.1,,10.0.0.5"],
        ids=["two-hops", "empty-middle-entry"],
    )
    def test_a_forwarding_chain_or_empty_entry_answers_none(self, value: str) -> None:
        assert setup_routes._single_forwarded_address(value) is None

    def test_a_single_entry_is_returned_stripped(self) -> None:
        assert setup_routes._single_forwarded_address(" 10.0.0.5 ") == "10.0.0.5"


class TestIsAllowedOriginHost:
    @pytest.mark.parametrize("hostname", ["localhost", "LOCALHOST"], ids=["lower", "upper"])
    def test_localhost_is_allowed(self, hostname: str) -> None:
        assert setup_routes._is_allowed_origin_host(hostname) is True

    @pytest.mark.parametrize(
        "hostname",
        ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.20"],
        ids=["loopback-ipv4", "loopback-ipv6", "private-10", "private-192"],
    )
    def test_loopback_and_private_hosts_are_allowed(self, hostname: str) -> None:
        assert setup_routes._is_allowed_origin_host(hostname) is True

    @pytest.mark.parametrize(
        "hostname",
        [None, "8.8.8.8", "example.com"],
        ids=["missing", "public-ip", "hostname"],
    )
    def test_missing_or_public_host_is_refused(self, hostname: str | None) -> None:
        assert setup_routes._is_allowed_origin_host(hostname) is False


class TestFirstAdminHelpers:
    @pytest.mark.parametrize(
        "email",
        ["admin@example.com", "a@b.co", "first.last+tag@sub.example.org"],
    )
    def test_email_shape_accepts_valid_addresses(self, email: str) -> None:
        assert setup_routes._is_valid_email(email) is True

    @pytest.mark.parametrize(
        "email",
        [
            "not-an-email",
            "two@@example.com",
            "local@",
            "@example.com",
            "has space@example.com",
            "local@example",
            "local@.example.com",
            "local@example.com.",
            "colon:in@example.com",
        ],
        ids=[
            "no-at",
            "double-at",
            "missing-domain",
            "missing-local",
            "whitespace",
            "domain-without-dot",
            "domain-leading-dot",
            "domain-trailing-dot",
            "colon",
        ],
    )
    def test_email_shape_rejects_invalid_addresses(self, email: str) -> None:
        assert setup_routes._is_valid_email(email) is False

    async def test_postgres_takes_the_transaction_advisory_lock(self) -> None:
        begin = MagicMock()
        begin.__aenter__ = AsyncMock(return_value=None)
        begin.__aexit__ = AsyncMock(return_value=False)
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        session = MagicMock()
        session.begin = MagicMock(return_value=begin)
        session.get_bind = MagicMock(return_value=bind)
        session.execute = AsyncMock()

        async with setup_routes._first_admin_lock(session):
            pass

        session.execute.assert_awaited_once()
        statement = str(session.execute.await_args.args[0])
        assert "pg_advisory_xact_lock" in statement

    async def test_missing_membership_is_a_loud_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        account = MagicMock()
        account.id = uuid.uuid4()
        account.email = "x@example.com"
        account_result = MagicMock()
        account_result.scalar_one.return_value = account
        missing_membership_result = MagicMock()
        missing_membership_result.scalar_one_or_none.return_value = None

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=[account_result, missing_membership_result])
        org = MagicMock()
        org.id = uuid.uuid4()

        async def _org(_session: AsyncSession) -> tuple[MagicMock, bool]:
            return org, False

        async def _seed(*_args: object) -> None:
            return None

        async def _bind_org(*_args: object) -> None:
            return None

        monkeypatch.setattr(setup_routes, "ensure_default_organisation", _org)
        monkeypatch.setattr(setup_routes, "seed_modulo_user", _seed)
        monkeypatch.setattr(setup_routes, "set_rls_org", _bind_org)

        with pytest.raises(RuntimeError, match="membership"):
            await setup_routes._create_first_admin(
                session,
                email="x@example.com",
                password=_VALID_PASSWORD,
                display_name=None,
            )


class TestBrowserGuard:
    @staticmethod
    def _request(headers: dict[str, str]) -> StarletteRequest:
        return StarletteRequest(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/setup/admin",
                "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            }
        )

    @pytest.mark.parametrize(
        "origin",
        [
            "http://127.0.0.1",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://[::1]:8000",
            "http://10.0.0.5:8080",
            "http://192.168.1.20:8000",
            "http://172.16.4.4",
        ],
    )
    def test_accepts_local_and_private_http_origins(self, origin: str) -> None:
        assert setup_routes._is_allowed_browser_request(self._request({"Origin": origin})) is True

    @pytest.mark.parametrize(
        "origin",
        [
            "https://127.0.0.1",
            "https://192.168.1.20:8000",
            "http://evil.example",
            "http://8.8.8.8",
            "http://user:pass@127.0.0.1",
            "http://user:pass@10.0.0.5",
        ],
        ids=["https-loopback", "https-private", "non-local-host", "public-ip", "userinfo-loopback", "userinfo-private"],
    )
    def test_rejects_other_origins(self, origin: str) -> None:
        assert setup_routes._is_allowed_browser_request(self._request({"Origin": origin})) is False

    @pytest.mark.parametrize("fetch_site", ["same-origin", "none"])
    def test_accepts_first_party_fetch_sites(self, fetch_site: str) -> None:
        assert setup_routes._is_allowed_browser_request(self._request({"Sec-Fetch-Site": fetch_site})) is True

    @pytest.mark.parametrize("fetch_site", ["cross-site", "same-site"])
    def test_rejects_other_fetch_sites(self, fetch_site: str) -> None:
        assert setup_routes._is_allowed_browser_request(self._request({"Sec-Fetch-Site": fetch_site})) is False

    def test_accepts_a_non_browser_request(self) -> None:
        assert setup_routes._is_allowed_browser_request(self._request({})) is True


class TestStatus:
    async def test_status_runs_inside_a_transaction_on_the_apps_autobegin_disabled_session(
        self,
        autobegin_disabled_maker: async_sessionmaker[AsyncSession],
        make_app: Callable[..., FastAPI],
    ) -> None:
        # FAR-3043: the DI session is ``autobegin=False``. A count issued outside
        # ``session.begin()`` raises ``InvalidRequestError``, which the route's
        # ``handle_db_errors`` turned into a 500 that the SPA read as "no setup
        # required" — a fresh install showed the login page instead of setup.
        app = make_app(FakeLimiter(), session_factory=autobegin_disabled_maker)
        async with _client(app) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"requires_setup": True, "setup_allowed": True}

    async def test_requires_setup_when_no_human_account(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.status_code == 200
        assert resp.json() == {"requires_setup": True, "setup_allowed": True}

    async def test_setup_not_allowed_from_a_public_peer(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.status_code == 200
        assert resp.json() == {"requires_setup": True, "setup_allowed": False}

    async def test_setup_allowed_from_a_private_lan_peer(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="192.168.1.50") as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json() == {"requires_setup": True, "setup_allowed": True}

    async def test_setup_allowed_from_an_ipv4_mapped_private_peer(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="::ffff:10.0.0.5") as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json() == {"requires_setup": True, "setup_allowed": True}

    async def test_flag_off_disables_setup_even_from_loopback(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        app = make_app(FakeLimiter())
        app.dependency_overrides[get_settings] = lambda: _settings(first_run_setup=False)
        async with _client(app) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json() == {"requires_setup": True, "setup_allowed": False}

    async def test_forwarded_public_single_entry_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Loopback peer = the bundled nginx; the single forwarded hop is public.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "203.0.113.5"})
        assert resp.status_code == 200
        assert resp.json()["setup_allowed"] is False

    async def test_forwarded_private_single_entry_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # A Compose user on the LAN reaches the bundled nginx, which appends the
        # real remote address: loopback peer + ONE private hop is allowed.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "192.168.1.20"})
        assert resp.json()["setup_allowed"] is True

    async def test_multi_entry_forwarded_chain_is_refused_even_with_a_private_last_hop(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Regression (pre-PR QA Major): an upstream proxy appends its own
        # address after nginx's, so the last entry is a private PROXY, not the
        # real client. Only a single forwarded hop is accepted; any chain fails
        # closed rather than trusting the last (or any) entry.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "203.0.113.5, 192.168.1.20"})
        assert resp.json()["setup_allowed"] is False

    async def test_spoofed_first_forwarded_entry_with_a_public_last_hop_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # A client can prepend its own XFF value; the multi-entry chain fails
        # closed, so a spoofed private first entry cannot launder a public one.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "192.168.1.20, 203.0.113.5"})
        assert resp.json()["setup_allowed"] is False

    async def test_x_real_ip_private_alone_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Real-IP": "10.0.0.7"})
        assert resp.json()["setup_allowed"] is True

    async def test_x_real_ip_public_alone_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Real-IP": "203.0.113.5"})
        assert resp.json()["setup_allowed"] is False

    async def test_matching_forwarded_and_real_ip_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={"X-Forwarded-For": "192.168.1.20", "X-Real-IP": "192.168.1.20"},
            )
        assert resp.json()["setup_allowed"] is True

    async def test_mismatched_forwarded_and_real_ip_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={"X-Forwarded-For": "192.168.1.20", "X-Real-IP": "10.0.0.7"},
            )
        assert resp.json()["setup_allowed"] is False

    async def test_non_loopback_private_peer_with_a_forwarded_header_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Critical: a private-address upstream proxy (Helm frontend nginx to a
        # backend pod, Caddy with BACKEND_HOST=backend:8000, or an exposed
        # Compose frontend) is a NON-loopback peer. A forwarding header must be
        # trusted only from the loopback bundled proxy, so this fails closed
        # even though the single forwarded hop is a private LAN client.
        for host in ("192.168.1.50", "10.244.0.7"):
            async with _client(make_app(FakeLimiter()), host=host) as client:
                resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "192.168.1.20"})
            assert resp.json()["setup_allowed"] is False

    async def test_non_loopback_public_peer_with_a_private_forwarded_header_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Forwarded-For": "192.168.1.20"})
        assert resp.json()["setup_allowed"] is False

    async def test_bundled_proxy_marker_resolves_a_private_client_after_uvicorn_rewrites_the_peer(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # FAR-3166: the all-in-one image runs uvicorn WITH proxy headers, so the
        # bundled nginx's loopback connection is rewritten to the forwarded
        # client - the host browser's private docker-bridge address (172.19.0.1
        # in the FAR-3087 report). Without the marker that non-loopback peer
        # fails closed; the marker nginx itself sets (and OVERWRITES) proves the
        # request passed the bundled proxy, so the single private hop is trusted.
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "172.19.0.1",
                    "X-Real-IP": "172.19.0.1",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.status_code == 200
        assert resp.json() == {"requires_setup": True, "setup_allowed": True}

    async def test_bundled_proxy_marker_still_refuses_a_public_client(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # The marker proves the path, not the client: a genuinely public client
        # resolves to a public address and is refused, exactly as before.
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "203.0.113.5",
                    "X-Real-IP": "203.0.113.5",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.json() == {"requires_setup": True, "setup_allowed": False}

    async def test_bundled_proxy_marker_refuses_a_multi_hop_chain(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # A second proxy in front of the bundled nginx appends another hop; the
        # chain fails closed even with the marker (trust one hop only).
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "203.0.113.5, 172.19.0.1",
                    "X-Real-IP": "172.19.0.1",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.json()["setup_allowed"] is False

    async def test_bundled_proxy_marker_refuses_a_spoofed_private_first_entry(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # A client can prepend its own XFF entry; nginx appends the real remote
        # address, so the result is a chain and fails closed - the spoofed
        # private first entry cannot launder a public client.
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "192.168.1.20, 203.0.113.5",
                    "X-Real-IP": "203.0.113.5",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.json()["setup_allowed"] is False

    async def test_bundled_proxy_marker_refuses_conflicting_forwarding_headers(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "172.19.0.1",
                    "X-Real-IP": "10.0.0.7",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.json()["setup_allowed"] is False

    async def test_a_private_non_loopback_peer_without_the_marker_is_still_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # The exact FAR-3087 peer without the marker: a non-loopback forwarding
        # peer that is not the bundled proxy stays fail-closed (a private
        # upstream proxy must not launder a client). The marker is load-bearing.
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={"X-Forwarded-For": "172.19.0.1", "X-Real-IP": "172.19.0.1"},
            )
        assert resp.json()["setup_allowed"] is False

    async def test_a_marker_without_a_forwarding_header_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # The bundled nginx always forwards XFF/X-Real-IP; a marker alone is
        # malformed and must not make the peer itself trusted.
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get("/api/v1/setup/status", headers={"X-Farna-Bundled-Proxy": "1"})
        assert resp.json()["setup_allowed"] is False

    async def test_a_non_matching_marker_value_is_ignored(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Only the exact value nginx writes is accepted; the marker is matched,
        # not merely "present".
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.get(
                "/api/v1/setup/status",
                headers={
                    "X-Forwarded-For": "172.19.0.1",
                    "X-Real-IP": "172.19.0.1",
                    "X-Farna-Bundled-Proxy": "0",
                },
            )
        assert resp.json()["setup_allowed"] is False

    async def test_unresolved_forwarding_header_is_refused(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # ``Forwarded`` with no XFF/X-Real-IP cannot be resolved to a concrete
        # client, so the loopback peer is not trusted as the client.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"Forwarded": "for=192.168.1.20"})
        assert resp.json()["setup_allowed"] is False

    async def test_cross_site_origin_is_not_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"Origin": "http://evil.example"})
        assert resp.json()["setup_allowed"] is False

    async def test_cross_site_fetch_site_is_not_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"Sec-Fetch-Site": "cross-site"})
        assert resp.json()["setup_allowed"] is False

    async def test_loopback_origin_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status", headers={"Origin": "http://127.0.0.1:5173"})
        assert resp.json()["setup_allowed"] is True

    async def test_non_browser_request_is_allowed_when_the_peer_is_loopback(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json()["setup_allowed"] is True

    async def test_requires_setup_false_once_a_human_exists(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with maker() as session, session.begin():
            session.add(Account(email="someone@example.com", display_name="Someone", kind=KIND_HUMAN, password_hash="x"))
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json()["requires_setup"] is False

    async def test_service_accounts_do_not_suppress_setup(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with maker() as session, session.begin():
            session.add(
                Account(
                    email=None,
                    display_name="service principal",
                    kind=KIND_SERVICE,
                    password_hash=None,
                    auth_provider=None,
                )
            )
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.get("/api/v1/setup/status")
        assert resp.json()["requires_setup"] is True


class TestCreateFirstAdmin:
    async def test_creates_default_org_admin(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        limiter = FakeLimiter()
        async with _client(make_app(limiter)) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["email"] == "admin@example.com"

        async with maker() as session:
            org = (await session.execute(select(Organisation))).scalar_one()
            account = (await session.execute(select(Account).where(Account.email == "admin@example.com"))).scalar_one()
            membership = (
                await session.execute(
                    select(OrgMembership).where(
                        OrgMembership.account_id == account.id,
                        OrgMembership.organisation_id == org.id,
                    )
                )
            ).scalar_one()
            events = (await session.execute(select(AuditEvent.event_type))).scalars().all()

        assert str(org.id) == body["organisation_id"]
        assert str(account.id) == body["account_id"]
        assert org.slug == "default"
        assert account.kind == KIND_HUMAN
        assert account.display_name == "First Admin"
        assert membership.role == "admin"
        # FAR-348: the FIRST human is a system admin, whatever its email.
        assert account.is_system_admin is True
        assert "user_seeded" in events
        # The seeder already granted admin, so the redundant route escalation
        # never fires for the first human.
        assert "user_admin_escalated" not in events
        assert "setup_first_admin_created" in events
        assert limiter.successes == 1

    async def test_service_account_does_not_suppress_first_human_system_admin(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        """FAR-348: service accounts never suppress the first-human grant."""
        async with maker() as session, session.begin():
            session.add(
                Account(
                    email=None,
                    display_name="service principal",
                    kind=KIND_SERVICE,
                    password_hash=None,
                    auth_provider=None,
                )
            )
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload(email="operator@example.com"))
        assert resp.status_code == 201, resp.text
        async with maker() as session:
            account = (await session.execute(select(Account).where(Account.email == "operator@example.com"))).scalar_one()
        assert account.kind == KIND_HUMAN
        assert account.is_system_admin is True

    async def test_second_creation_is_conflict(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            first = await client.post("/api/v1/setup/admin", json=_admin_payload())
            second = await client.post("/api/v1/setup/admin", json=_admin_payload(email="other@example.com"))
        assert first.status_code == 201, first.text
        assert second.status_code == 409

    async def test_display_name_is_optional(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post("/api/v1/setup/admin", json={"email": "nodisplay@example.com", "password": _VALID_PASSWORD})
        assert resp.status_code == 201, resp.text
        async with maker() as session:
            account = (await session.execute(select(Account).where(Account.email == "nodisplay@example.com"))).scalar_one()
        assert account.display_name == "nodisplay"

    async def test_admin_email_keeps_its_seeded_admin_role_without_a_second_grant(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload(email="admin@modulo.run"))
        assert resp.status_code == 201, resp.text
        async with maker() as session:
            membership = (await session.execute(select(OrgMembership))).scalar_one()
            account = (await session.execute(select(Account))).scalar_one()
            events = (await session.execute(select(AuditEvent.event_type))).scalars().all()
        assert membership.role == "admin"
        # The first human is the system admin even when the email is the legacy
        # admin address — the grant comes from "first human", not the email.
        assert account.is_system_admin is True
        assert "user_seeded" in events
        assert "user_admin_escalated" not in events

    async def test_integrity_error_on_insert_is_a_conflict(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        limiter = FakeLimiter()

        async def _conflict(*_args: object, **_kwargs: object) -> None:
            raise IntegrityError("duplicate email", {}, Exception("unique violation"))

        monkeypatch.setattr(setup_routes, "_create_first_admin", _conflict)
        async with _client(make_app(limiter)) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 409
        assert limiter.failures == 1

    async def test_succeeds_without_a_rate_limiter(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(None)) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 201, resp.text

    async def test_validation_without_a_rate_limiter_still_refuses(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(None)) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload(password="short"))
        assert resp.status_code == 400

    async def test_public_peer_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_private_lan_peer_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="192.168.1.50") as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 201, resp.text

    async def test_non_loopback_private_peer_with_a_forwarded_header_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Critical regression: a private-address proxy peer must not be allowed
        # to forward a public caller into first-admin creation. A forwarded
        # request is trusted only from the loopback bundled proxy.
        async with _client(make_app(FakeLimiter()), host="192.168.1.50") as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "203.0.113.5"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_non_loopback_public_peer_with_a_private_forwarded_header_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "192.168.1.20"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_flag_off_is_forbidden_even_from_loopback(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        app = make_app(FakeLimiter())
        app.dependency_overrides[get_settings] = lambda: _settings(first_run_setup=False)
        async with _client(app) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_forwarded_private_single_entry_is_allowed(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "192.168.1.20"},
            )
        assert resp.status_code == 201, resp.text

    async def test_multi_entry_forwarded_chain_is_forbidden_even_with_a_private_last_hop(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # Regression: a two-hop chain whose last entry is a private proxy must
        # not create an admin; only a single forwarded hop is accepted.
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "203.0.113.5, 192.168.1.20"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_spoofed_first_forwarded_entry_does_not_launder_a_public_remote(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "192.168.1.20, 203.0.113.5"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_bundled_proxy_marker_allows_the_first_admin_from_a_private_client(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # FAR-3166: the exact request shape the bundled Compose image produces -
        # uvicorn has rewritten the peer to the private forwarded client, and the
        # bundled nginx set its marker. This must create the first admin.
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={
                    "X-Forwarded-For": "172.19.0.1",
                    "X-Real-IP": "172.19.0.1",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.status_code == 201, resp.text

    async def test_bundled_proxy_marker_refuses_a_public_client(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="203.0.113.5") as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={
                    "X-Forwarded-For": "203.0.113.5",
                    "X-Real-IP": "203.0.113.5",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_bundled_proxy_marker_refuses_a_multi_hop_chain(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter()), host="172.19.0.1") as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={
                    "X-Forwarded-For": "203.0.113.5, 172.19.0.1",
                    "X-Real-IP": "172.19.0.1",
                    "X-Farna-Bundled-Proxy": "1",
                },
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_existing_human_is_a_conflict(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with maker() as session, session.begin():
            session.add(Account(email="someone@example.com", display_name="Someone", kind=KIND_HUMAN, password_hash="x"))
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 409

    async def test_status_allowed_matches_the_create_gate(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        # A public peer is refused by both routes; a private peer is accepted by
        # both. ``setup_allowed`` is the SPA's view of the create 403 gate.
        app = make_app(FakeLimiter())
        async with _client(app, host="203.0.113.5") as client:
            status = await client.get("/api/v1/setup/status")
            create = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert status.json()["setup_allowed"] is False
        assert create.status_code == 403

    async def test_proxied_loopback_request_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"X-Forwarded-For": "203.0.113.5"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_cross_site_origin_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload(), headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_cross_site_fetch_site_is_forbidden(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"Sec-Fetch-Site": "cross-site"},
            )
        assert resp.status_code == 403
        async with maker() as session:
            accounts = (await session.execute(select(Account))).scalars().all()
        assert not accounts

    async def test_loopback_origin_is_accepted(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        async with _client(make_app(FakeLimiter())) as client:
            resp = await client.post(
                "/api/v1/setup/admin",
                json=_admin_payload(),
                headers={"Origin": "http://127.0.0.1:5173"},
            )
        assert resp.status_code == 201, resp.text

    @pytest.mark.parametrize(
        ("payload", "detail_fragment"),
        [
            (_admin_payload(password="short"), "at least 8"),
            (_admin_payload(password="$2b$12$not-a-real-hash"), "$2"),
            ({"email": "not-an-email", "password": _VALID_PASSWORD, "display_name": None}, "valid email"),
        ],
    )
    async def test_validation_is_a_400(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
        payload: dict[str, Any],
        detail_fragment: str,
    ) -> None:
        limiter = FakeLimiter()
        async with _client(make_app(limiter)) as client:
            resp = await client.post("/api/v1/setup/admin", json=payload)
        assert resp.status_code == 400
        assert detail_fragment in resp.json()["detail"]
        assert limiter.failures >= 1

    async def test_rate_limited(
        self,
        make_app: Callable[[FakeLimiter | None], FastAPI],
    ) -> None:
        limiter = FakeLimiter(allowed=False, retry_after=42)
        async with _client(make_app(limiter)) as client:
            resp = await client.post("/api/v1/setup/admin", json=_admin_payload())
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "42"

    @pytest.mark.parametrize("error_type", [RedisConnectionError, RedisTimeoutError, OSError])
    async def test_rate_limit_redis_unavailable_returns_503_without_creating_account(
        self,
        error_type: type[Exception],
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        limiter = UnreachableRedisLimiter(error_type("Redis transport failure"))
        create_spy = AsyncMock()
        validate_spy = MagicMock()
        monkeypatch.setattr(setup_routes, "_create_first_admin", create_spy)
        monkeypatch.setattr(setup_routes, "_validate_admin_request", validate_spy)
        app = make_app(limiter)
        app.add_exception_handler(StarletteHTTPException, http_exception_handler)
        with caplog.at_level(logging.INFO, logger="farna.api.routes.setup"):
            async with _client(app) as client:
                resp = await client.post("/api/v1/setup/admin", json=_admin_payload())

        assert resp.status_code == 503
        assert resp.json()["type"] == ProblemDetail.from_type(ProblemType.SERVICE_UNAVAILABLE, detail="probe").type
        assert resp.headers[RETRY_AFTER_HEADER] == "15"
        create_spy.assert_not_awaited()
        validate_spy.assert_not_called()
        assert limiter.failures == 0
        assert limiter.successes == 0
        async with maker() as session:
            humans = (await session.execute(select(Account).where(Account.kind == KIND_HUMAN))).scalars().all()
        assert not humans
        unavailable = [record for record in caplog.records if record.getMessage() == "auth_ratelimit.unavailable"]
        assert len(unavailable) == 1
        assert unavailable[0].dependency == "redis"
        assert unavailable[0].operation == "check_login"
        assert unavailable[0].ip == "127.0.0.1"
        assert unavailable[0].levelno == logging.ERROR
        assert unavailable[0].exc_info is not None

    @pytest.mark.parametrize("error_type", [RedisConnectionError, RedisTimeoutError, OSError])
    async def test_bookkeeping_redis_outage_still_returns_validation_400(
        self,
        error_type: type[Exception],
        make_app: Callable[[FakeLimiter | None], FastAPI],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        redis_client = make_redis_client(auth=True)
        redis_client.zadd = AsyncMock(side_effect=error_type("Redis transport failure"))
        limiter = AuthRateLimiter(redis_client=redis_client, max_attempts=10, window_s=60)
        with caplog.at_level(logging.INFO, logger="farna.core.rate_limiter"):
            async with _client(make_app(limiter)) as client:
                resp = await client.post("/api/v1/setup/admin", json=_admin_payload(password="short"))

        assert resp.status_code == 400
        unavailable = [record for record in caplog.records if record.getMessage() == "auth_ratelimit.unavailable"]
        assert len(unavailable) == 1
        assert unavailable[0].dependency == "redis"
        assert unavailable[0].operation == "record_failure"
        assert unavailable[0].ip == "127.0.0.1"
        assert unavailable[0].levelno == logging.WARNING
        assert unavailable[0].exc_info is not None

    async def test_concurrent_creations_yield_one_success_and_one_conflict(
        self,
        maker: async_sessionmaker[AsyncSession],
        make_app: Callable[[FakeLimiter | None], FastAPI],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        serial = asyncio.Lock()

        @asynccontextmanager
        async def _locked(session: AsyncSession) -> AsyncIterator[None]:
            # Models the Postgres xact advisory lock: held across the count
            # re-check AND the commit, so the loser sees the winner's row.
            async with serial, session.begin():
                yield

        monkeypatch.setattr(setup_routes, "_first_admin_lock", _locked)

        app = make_app(FakeLimiter())
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first, second = await asyncio.gather(
                client.post("/api/v1/setup/admin", json=_admin_payload(email="one@example.com")),
                client.post("/api/v1/setup/admin", json=_admin_payload(email="two@example.com")),
            )

        assert sorted([first.status_code, second.status_code]) == [201, 409]
        async with maker() as session:
            humans = (await session.execute(select(Account).where(Account.kind == KIND_HUMAN))).scalars().all()
        assert len(humans) == 1
