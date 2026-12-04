"""Reject query strings that carry a NUL byte (FAR-2800).

WHY THIS EXISTS
A NUL byte (``%00`` in the URI) is not a valid URI character, but Starlette
decodes it happily into a query parameter value. Any handler that passes such a
value to Postgres then fails at the driver ("invalid byte sequence for encoding
UTF8: 0x00"), which the route-level database error mapping reports as a 503
"Database operation failed" - a client input error surfaced as a server outage.
Measured on ``v0.3.333-rc1``: ``GET /api/v1/admin/trigger-events?trigger_type=a%00b``
and ``...&validation_result=a%00b`` both answered 503, while the same request
with any other text answered 200.

Answering 422 here is one convention for request-shape validation and fixes the
whole class at once: no endpoint has to remember to sanitise a free-text query
parameter, and the client gets the same status the schema itself uses for a value
it cannot accept. A NUL in a query string is never a legitimate request, so this
guard cannot reject real traffic.

Scope: the query string only. A NUL in a request BODY is a different question
(pydantic models decide what their own string fields accept) and is not touched
here.
"""

from __future__ import annotations

from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from farna.api.models.problem import ProblemDetail, ProblemType

__all__ = ["RejectNullByteQueryMiddleware", "query_guard_would_reject"]

_NULL_BYTE_DETAIL = "The request query string contains a NUL byte, which is not a valid URI character."


def _carries_null_byte(raw_query: bytes) -> bool:
    """Whether the RAW query string encodes a NUL byte.

    Both spellings are checked because the raw bytes are what arrive: a literal
    ``0x00`` and the percent-encoded ``%00`` (case-insensitive). A double-encoded
    ``%2500`` decodes to the literal text ``%00``, not a NUL, and is left alone.
    """
    return b"\x00" in raw_query or b"%00" in raw_query.lower()


def _null_byte_response(scope: Scope) -> Any:
    state = scope.get("state")
    request_id = state.get("request_id") if isinstance(state, dict) else None
    return ProblemDetail.from_type(
        problem_type=ProblemType.VALIDATION_ERROR,
        detail=_NULL_BYTE_DETAIL,
        instance=str(scope.get("path", "")),
        request_id=request_id if isinstance(request_id, str) else None,
    ).to_response()


def query_guard_would_reject(scope: Scope) -> bool:
    """Whether THIS middleware will answer the request itself (FAR-2952).

    Exported so :class:`farna.api.middleware.auth_ordering.AuthenticationOrderMiddleware`
    can ask "will a request-shape guard answer before the route's auth
    dependency?" without duplicating the predicate. A second, independently
    written copy of the rule could drift and quietly reopen the hole this
    predicate exists to let the auth guard see.

    ``False`` for a non-HTTP scope, for an empty query string and for any query
    string that carries no NUL byte.
    """
    if scope.get("type") != "http":
        return False
    raw_query = scope.get("query_string") or b""
    return bool(raw_query and _carries_null_byte(raw_query))


class RejectNullByteQueryMiddleware:
    """Answer 422 for any request whose query string encodes a NUL byte.

    A plain ASGI middleware (not ``BaseHTTPMiddleware``): it neither buffers the
    response nor touches the body, so it cannot interfere with streaming routes.
    It sits inside ``CorrelationIdMiddleware``, so the problem response carries
    the same ``request_id`` (and ``X-Request-ID`` header) as every other error.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            raw_query = scope.get("query_string") or b""
            if raw_query and _carries_null_byte(raw_query):
                response = _null_byte_response(scope)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
