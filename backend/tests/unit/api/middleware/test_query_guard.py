"""Unit tests for farna.api.middleware.query_guard (FAR-2800).

The guard exists because a NUL byte in a query parameter reached Postgres and
surfaced as a 503 "database operation failed" on the RC fuzz leg. These tests pin
both directions: a NUL (in either spelling) is refused with the same 422 problem
shape the validation handler uses, and every ordinary query string is untouched.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from farna.api.middleware.correlation_id import CorrelationIdMiddleware
from farna.api.middleware.query_guard import (
    RejectNullByteQueryMiddleware,
    _carries_null_byte,
    query_guard_would_reject,
)
from farna.api.models.problem import ProblemDetail, ProblemType

# ---------------------------------------------------------------------------
# The predicate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_query",
    [b"a=%00b", b"a=%00", b"%00", b"x=1&a=%00", b"a=%00%00", b"a=\x00b"],
)
def test_a_nul_byte_is_detected(raw_query: bytes) -> None:
    assert _carries_null_byte(raw_query) is True


@pytest.mark.parametrize(
    "raw_query",
    [b"", b"a=b", b"a=%20b", b"a=%2500", b"cursor=2026-01-01T00:00:00%2B00:00_uuid", b"limit=100&page=2"],
)
def test_ordinary_query_strings_are_not_flagged(raw_query: bytes) -> None:
    assert _carries_null_byte(raw_query) is False


def test_a_double_encoded_nul_is_not_a_nul() -> None:
    # %2500 decodes to the literal text "%00", not a NUL byte, so rejecting it
    # would reject a legitimate (if odd) value.
    assert _carries_null_byte(b"a=%2500b") is False


# ---------------------------------------------------------------------------
# The middleware, through a real ASGI stack
# ---------------------------------------------------------------------------


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/probe")
    async def probe(trigger_type: str | None = None) -> dict[str, str | None]:
        return {"trigger_type": trigger_type}

    # Registration order mirrors main.py: Starlette wraps in reverse registration
    # order, so the guard is registered FIRST to sit INSIDE the correlation-id
    # middleware (which then supplies the request id and header).
    app.add_middleware(RejectNullByteQueryMiddleware)
    app.add_middleware(CorrelationIdMiddleware)
    return app


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=_app())
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_a_nul_query_answers_422_with_the_problem_shape() -> None:
    async with _client() as client:
        response = await client.get("/probe", params={"trigger_type": "a\x00b"})

    assert response.status_code == 422
    payload = response.json()
    assert payload["type"] == ProblemDetail.from_type(ProblemType.VALIDATION_ERROR, detail="").type
    assert payload["status"] == 422
    assert "NUL byte" in payload["detail"]
    # The correlation id middleware is outside the guard, so the problem response
    # carries the same request id (and header) as every other error.
    assert payload["request_id"]
    assert response.headers["X-Request-ID"] == payload["request_id"]


async def test_an_ordinary_query_passes_through() -> None:
    async with _client() as client:
        response = await client.get("/probe", params={"trigger_type": "cron"})

    assert response.status_code == 200
    assert response.json() == {"trigger_type": "cron"}


async def test_a_request_without_a_query_string_passes_through() -> None:
    async with _client() as client:
        response = await client.get("/probe")

    assert response.status_code == 200
    assert response.json() == {"trigger_type": None}


async def test_a_non_http_scope_is_passed_through_untouched() -> None:
    # Lifespan (and websocket) scopes carry no query string, and the guard must
    # hand them to the wrapped app unchanged rather than inspect or answer them.
    seen: list[dict[str, object]] = []

    async def downstream(scope: dict[str, object], _receive: object, _send: object) -> None:
        seen.append(scope)

    async def _receive() -> dict[str, object]:
        return {}

    async def _send(_message: dict[str, object]) -> None:
        return None

    middleware = RejectNullByteQueryMiddleware(downstream)  # type: ignore[arg-type]
    scope: dict[str, object] = {"type": "lifespan"}

    await middleware(scope, _receive, _send)  # type: ignore[arg-type]

    assert seen == [scope]


async def test_the_body_is_never_inspected() -> None:
    # The guard is about the QUERY STRING; a NUL in a request body is the body
    # model's business. Observed on the ASGI stack: the middleware does not read
    # or buffer the body, so a POST carrying one still reaches the route.
    app = FastAPI()

    @app.post("/probe")
    async def probe(payload: dict[str, str]) -> dict[str, int]:
        return {"length": len(payload.get("value", ""))}

    app.add_middleware(RejectNullByteQueryMiddleware)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/probe", content=json.dumps({"value": "a\x00b"}), headers={"Content-Type": "application/json"})

    assert response.status_code == 200
    assert response.json() == {"length": 3}


# ---------------------------------------------------------------------------
# The shared predicate the auth-ordering guard consumes (FAR-2952)
# ---------------------------------------------------------------------------


def test_query_guard_would_reject_mirrors_the_middleware_predicate() -> None:
    # Non-HTTP scopes (lifespan/websocket) never carry a query string to judge.
    assert query_guard_would_reject({"type": "lifespan"}) is False
    # HTTP: reject exactly when the raw query carries a NUL (either spelling).
    assert query_guard_would_reject({"type": "http", "query_string": b"a=%00"}) is True
    assert query_guard_would_reject({"type": "http", "query_string": b"a=\x00b"}) is True
    assert query_guard_would_reject({"type": "http", "query_string": b"a=b"}) is False
    assert query_guard_would_reject({"type": "http", "query_string": b""}) is False
