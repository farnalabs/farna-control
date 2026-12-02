"""Unit tests for /api/v1/admin/tiers — admin tiers catalog listing.

FAR-880: the listing now carries ``require_permission("org.config")``
(viewer minimum) so all tenant roles keep reading the plan tier catalog
(the frontend plan store calls this for every logged-in user).
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, ProgrammingError

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.api.routes import admin_tiers as admin_tiers_module
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        redis_url="",
    )


def _make_mock_session() -> AsyncMock:
    # Contract-correct double: the permission dependency's authz-enforce read
    # calls ``result.scalar_one_or_none()`` (SYNC on a real Result) and the RLS
    # preamble reads ``in_transaction()``/``get_bind()``/``add()`` synchronously;
    # a bare AsyncMock turns each into a never-awaited coroutine.
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    yield TestClient(app)
    app.dependency_overrides.clear()


def _set_tenant_principal(role: str) -> None:
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="tenantuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role=role,
    )


class TestListTiers:
    def test_viewer_allowed(self, client: TestClient) -> None:
        _set_tenant_principal("viewer")
        with patch("farna.api.routes.admin_tiers.list_tiers", new=AsyncMock()) as mock_list:
            mock_list.return_value = [{"name": "Alpha", "display_name": "Alpha"}]
            resp = client.get("/api/v1/admin/tiers")
        assert resp.status_code == 200
        assert resp.json() == {"tiers": [{"name": "Alpha", "display_name": "Alpha"}]}
        mock_list.assert_awaited_once()

    def test_admin_allowed(self, client: TestClient) -> None:
        _set_tenant_principal("admin")
        with patch("farna.api.routes.admin_tiers.list_tiers", new=AsyncMock()) as mock_list:
            mock_list.return_value = []
            resp = client.get("/api/v1/admin/tiers")
        assert resp.status_code == 200
        assert resp.json() == {"tiers": []}

    def test_unauthenticated_returns_4xx(self, client: TestClient) -> None:
        resp = client.get("/api/v1/admin/tiers")
        assert resp.status_code in (401, 403)

    def test_endpoint_carries_org_config_permission(self) -> None:
        import inspect

        from farna.api.routes.admin_tiers import list_tiers_endpoint

        params = inspect.signature(list_tiers_endpoint).parameters
        dep = params["current_user"].default
        assert getattr(dep, "permission", None) == "org.config"
        assert getattr(dep, "permission_kind", None) == "tenant"


# ---------------------------------------------------------------------------
# Cache branches and the route's own error arms.
#
# Every case calls the real endpoint coroutine (the ``@handle_db_errors``
# wrapper included) so the cache read, the DB read, the best-effort cache write
# and each translated failure all run through the shipped code path.
# ---------------------------------------------------------------------------

_TIERS = [{"name": "Alpha", "display_name": "Alpha"}]


def _principal() -> TenantPrincipal:
    return TenantPrincipal(username="tenantuser", organisation_id=_ORG_ID, account_id=_USER_ID, org_role="viewer")


def _redis_double(*, cached: str | None = None, get_error: Exception | None = None, setex_error: Exception | None = None) -> MagicMock:
    """A Redis double whose get/setex/aclose behaviours are chosen per test."""
    redis = MagicMock()
    redis.get = AsyncMock(side_effect=get_error) if get_error is not None else AsyncMock(return_value=cached)
    redis.setex = AsyncMock(side_effect=setex_error) if setex_error is not None else AsyncMock()
    redis.aclose = AsyncMock()
    return redis


async def _call_endpoint(*, tiers: list[dict[str, str]] | None = None, error: BaseException | None = None) -> dict[str, object]:
    """Call list_tiers_endpoint with list_tiers stubbed to *tiers* or to raise *error*."""
    list_tiers = AsyncMock(side_effect=error) if error is not None else AsyncMock(return_value=tiers)
    with patch.object(admin_tiers_module, "list_tiers", new=list_tiers):
        return await admin_tiers_module.list_tiers_endpoint(
            settings=_make_settings(),
            session=_make_mock_session(),
            current_user=_principal(),
        )


class TestListTiersCache:
    async def test_a_cached_payload_short_circuits_the_database(self) -> None:
        redis = _redis_double(cached=json.dumps({"tiers": _TIERS}))
        list_tiers = AsyncMock()
        with (
            patch.object(admin_tiers_module.Redis, "from_url", return_value=redis),
            patch.object(admin_tiers_module, "list_tiers", new=list_tiers),
        ):
            result = await admin_tiers_module.list_tiers_endpoint(
                settings=_make_settings(),
                session=_make_mock_session(),
                current_user=_principal(),
            )

        assert result == {"tiers": _TIERS}
        list_tiers.assert_not_awaited()
        redis.aclose.assert_awaited_once()

    async def test_a_cache_read_failure_falls_through_to_the_database(self) -> None:
        redis = _redis_double(get_error=ConnectionError("redis down"))
        with (
            patch.object(admin_tiers_module.Redis, "from_url", return_value=redis),
            patch.object(admin_tiers_module, "list_tiers", new=AsyncMock(return_value=_TIERS)),
        ):
            result = await admin_tiers_module.list_tiers_endpoint(
                settings=_make_settings(),
                session=_make_mock_session(),
                current_user=_principal(),
            )

        assert result == {"tiers": _TIERS}
        # Read-finally and write-finally each close their own client handle.
        assert redis.aclose.await_count == 2

    async def test_a_successful_lookup_is_written_to_the_cache_with_the_org_key(self) -> None:
        redis = _redis_double(cached=None)
        with (
            patch.object(admin_tiers_module.Redis, "from_url", return_value=redis),
            patch.object(admin_tiers_module, "list_tiers", new=AsyncMock(return_value=_TIERS)),
        ):
            result = await admin_tiers_module.list_tiers_endpoint(
                settings=_make_settings(),
                session=_make_mock_session(),
                current_user=_principal(),
            )

        assert result == {"tiers": _TIERS}
        redis.setex.assert_awaited_once()
        key, ttl, payload = redis.setex.await_args.args
        assert key == f"tiers:{_ORG_ID}"
        assert ttl == 300
        assert json.loads(payload) == {"tiers": _TIERS}

    async def test_a_cache_write_failure_still_returns_the_tiers(self) -> None:
        redis = _redis_double(cached=None, setex_error=ConnectionError("redis down"))
        with (
            patch.object(admin_tiers_module.Redis, "from_url", return_value=redis),
            patch.object(admin_tiers_module, "list_tiers", new=AsyncMock(return_value=_TIERS)),
        ):
            result = await admin_tiers_module.list_tiers_endpoint(
                settings=_make_settings(),
                session=_make_mock_session(),
                current_user=_principal(),
            )

        assert result == {"tiers": _TIERS}

    async def test_an_unreachable_redis_never_blocks_the_lookup(self) -> None:
        # ``Redis.from_url`` itself failing leaves ``redis`` None, so neither
        # finally block attempts an ``aclose`` on a non-existent client.
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            patch.object(admin_tiers_module, "list_tiers", new=AsyncMock(return_value=_TIERS)),
        ):
            result = await admin_tiers_module.list_tiers_endpoint(
                settings=_make_settings(),
                session=_make_mock_session(),
                current_user=_principal(),
            )

        assert result == {"tiers": _TIERS}


class TestListTiersErrorArms:
    async def test_a_cancelled_error_is_reraised(self) -> None:
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            pytest.raises(asyncio.CancelledError),
        ):
            await _call_endpoint(error=asyncio.CancelledError())

    async def test_an_http_exception_is_reraised_unchanged(self) -> None:
        error = HTTPException(status_code=409, detail="conflict")
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            pytest.raises(HTTPException) as caught,
        ):
            await _call_endpoint(error=error)

        assert caught.value is error

    async def test_a_programming_error_maps_to_501(self) -> None:
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            pytest.raises(HTTPException) as caught,
        ):
            await _call_endpoint(error=ProgrammingError("stmt", {}, Exception("missing column")))

        assert caught.value.status_code == 501
        assert "Run migrations" in caught.value.detail

    async def test_a_sqlalchemy_error_maps_to_503(self) -> None:
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            pytest.raises(HTTPException) as caught,
        ):
            await _call_endpoint(error=OperationalError("stmt", {}, Exception("connection reset")))

        assert caught.value.status_code == 503

    async def test_an_unexpected_error_maps_to_500(self) -> None:
        with (
            patch.object(admin_tiers_module.Redis, "from_url", side_effect=ConnectionError("no redis")),
            pytest.raises(HTTPException) as caught,
        ):
            await _call_endpoint(error=RuntimeError("boom"))

        assert caught.value.status_code == 500
