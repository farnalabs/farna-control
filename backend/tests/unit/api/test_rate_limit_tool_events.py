"""FAR-3795: HTTP-level rate limiting for runtime tool-event ingest."""

from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from farna.api.middleware.rate_limiter import RateLimitMiddleware
from farna.core.rate_limiter import RateLimiterRegistry
from farna.settings import Settings

_TOOL_EVENT_PATH = "/api/v1/runs/3f2a1b2c-9d4e-4b5c-8a1f-123456789abc/tool-events"


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",  # nosec
        ratelimit_bypass_token="test-bypass",
    )


def _make_app(registry: RateLimiterRegistry | None = None) -> FastAPI:
    app = FastAPI()

    @app.post(_TOOL_EVENT_PATH, include_in_schema=False)
    async def ingest_tool_event() -> dict[str, str]:
        return {"status": "accepted"}

    app.add_middleware(
        RateLimitMiddleware,  # type: ignore[arg-type]
        settings=_make_settings(),
        registry=registry,
    )
    return app


class TestToolEventRateLimit:
    def test_exhausted_budget_returns_429_with_retry_after(self) -> None:
        mock_registry = MagicMock(spec=RateLimiterRegistry)
        mock_registry.check = AsyncMock(return_value=False)
        app = _make_app(registry=mock_registry)

        with TestClient(app) as client:
            response = client.post(_TOOL_EVENT_PATH)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.headers.get("Retry-After") is not None

    def test_within_budget_succeeds_under_dedicated_rule(self) -> None:
        mock_registry = MagicMock(spec=RateLimiterRegistry)
        mock_registry.check = AsyncMock(return_value=(True, 0))
        app = _make_app(registry=mock_registry)

        with TestClient(app) as client:
            response = client.post(_TOOL_EVENT_PATH)

        assert response.status_code == status.HTTP_200_OK
        mock_registry.check.assert_awaited_once()
        args = mock_registry.check.await_args.args
        assert args[1] == 600
        assert args[2] == 60

    def test_bypass_token_skips_tool_event_budget(self) -> None:
        mock_registry = MagicMock(spec=RateLimiterRegistry)
        mock_registry.check = AsyncMock(return_value=False)
        app = _make_app(registry=mock_registry)

        with TestClient(app) as client:
            response = client.post(_TOOL_EVENT_PATH, headers={"FARNA_CONTROL_RATELIMIT_BYPASS_TOKEN": "test-bypass"})

        assert response.status_code == status.HTTP_200_OK
