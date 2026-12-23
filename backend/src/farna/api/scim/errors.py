"""SCIM 2.0 media type, error envelope and route wrapper.

RFC 7644 section 3.12 defines a single error document for the whole protocol::

    {
      "schemas": [ERROR_SCHEMA_URN],
      "detail": "...",
      "status": "400",
      "scimType": "invalidValue"
    }

A provisioning client (Okta, Entra) keys on that document and its ``scimType``;
the application-wide Problem Details body and FastAPI's ``{"detail": ...}`` are
not SCIM. This module is the one place that:

* owns the response media type (``application/scim+json``) for every success
  and every error on the ``/scim`` surface;
* renders the error document, carrying ``scimType`` where the status maps to
  one; and
* wraps a route so an exception raised by the handler *or any of its
  dependencies* (authentication, the plan gate, request validation) is rendered
  as the same document instead of escaping to the global handlers.

Route-level rendering lives on the SCIM router
(:func:`install_scim_error_rendering`); framework-level errors on a SCIM path
(an unknown path or a wrong method) are delegated to the same renderer from the
application's HTTP exception handler, so no other surface's error contract
changes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from farna.api.models.problem import ProblemException
from farna.scim.schema import ERROR_SCHEMA_URN, SCIM_PATH_PREFIX

_log = logging.getLogger(__name__)

#: The scope key Starlette's exception middleware publishes its handler map on.
_EXCEPTION_HANDLERS_SCOPE_KEY = "starlette.exception_handlers"

#: The RFC 7644 media type every SCIM response carries.
SCIM_MEDIA_TYPE = "application/scim+json"

#: RFC 7644 section 3.12 ``scimType`` vocabulary used by this surface.
SCIM_TYPE_INVALID_FILTER = "invalidFilter"
SCIM_TYPE_INVALID_PATH = "invalidPath"
SCIM_TYPE_INVALID_SYNTAX = "invalidSyntax"
SCIM_TYPE_INVALID_VALUE = "invalidValue"
SCIM_TYPE_MUTABILITY = "mutability"
SCIM_TYPE_NO_TARGET = "noTarget"
SCIM_TYPE_TOO_MANY = "tooMany"
SCIM_TYPE_UNIQUENESS = "uniqueness"

#: Status codes whose default SCIM error carries a ``scimType``. A caller may
#: override it (a 400 can also be invalidFilter or invalidPath; a 404 from a
#: PATCH is noTarget).
_SCIM_TYPE_BY_STATUS: Mapping[int, str] = {
    400: SCIM_TYPE_INVALID_VALUE,
    404: SCIM_TYPE_NO_TARGET,
    409: SCIM_TYPE_UNIQUENESS,
    429: SCIM_TYPE_TOO_MANY,
}

#: Non-body locations FastAPI puts at the head of a validation error's ``loc``.
_LOCATION_PREFIXES = frozenset({"body", "query", "path"})


def is_scim_path(path: str) -> bool:
    """Whether *path* belongs to the ``/scim/v2`` surface."""
    return path == SCIM_PATH_PREFIX or path.startswith(f"{SCIM_PATH_PREFIX}/")


class ScimJSONResponse(JSONResponse):
    """JSON response carrying the SCIM media type."""

    media_type = SCIM_MEDIA_TYPE


def scim_error_body(status_code: int, detail: str, scim_type: str | None = None) -> dict[str, object]:
    """Build the RFC 7644 error document.

    ``status`` is a STRING as the RFC requires (a JSON number is a common
    connector-breaking mistake); ``scimType`` is present only where a keyword
    applies.
    """
    body: dict[str, object] = {
        "schemas": [ERROR_SCHEMA_URN],
        "detail": detail,
        "status": str(status_code),
    }
    if scim_type:
        body["scimType"] = scim_type
    return body


def scim_error_response(
    status_code: int,
    detail: str,
    *,
    scim_type: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> ScimJSONResponse:
    """Render one SCIM error document (media type, body and caller headers)."""
    return ScimJSONResponse(
        status_code=status_code,
        content=scim_error_body(status_code, detail, scim_type),
        headers=dict(headers or {}),
    )


async def _handle_with_scim_errors(
    handle: Callable[[Scope, Receive, Send], Awaitable[None]],
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    """Run *handle*, swapping the scope's exception-handler map to the SCIM one.

    The swap keeps function-scoped ``yield`` dependencies (the SCIM
    ``audited()`` deps, closed by an exit stack that wraps the handler) ahead of
    rendering: a refused mutation still records its error event, and the
    failure is then rendered as SCIM instead of reaching the application-wide
    Problem Details handlers.
    """
    if scope.get("type") != "http":
        await handle(scope, receive, send)
        return
    installed = scope.get(_EXCEPTION_HANDLERS_SCOPE_KEY)
    scope[_EXCEPTION_HANDLERS_SCOPE_KEY] = ({Exception: _scim_exception_response}, {})
    try:
        await handle(scope, receive, send)
    finally:
        if installed is None:
            scope.pop(_EXCEPTION_HANDLERS_SCOPE_KEY, None)
        else:
            scope[_EXCEPTION_HANDLERS_SCOPE_KEY] = installed


def install_scim_error_rendering(routes: Iterable[object]) -> None:
    """Install the SCIM exception rendering on every ``APIRoute`` in *routes*.

    It wraps ``route.handle`` rather than subclassing ``APIRoute``: the
    route-introspection guard keys on the exact route class name, so a subclass
    would hide every SCIM route from it.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            _wrap_route_handle(route)


def _wrap_route_handle(route: APIRoute) -> None:
    original_handle = route.handle

    async def scim_handle(scope: Scope, receive: Receive, send: Send) -> None:
        await _handle_with_scim_errors(original_handle, scope, receive, send)

    route.handle = scim_handle  # type: ignore[method-assign]


def _scim_exception_response(request: Request, exc: Exception) -> Response:
    """Render any exception raised by a SCIM route as the RFC 7644 error document."""
    if isinstance(exc, ProblemException):
        return scim_error_response(
            exc.status_code,
            exc.problem.detail,
            scim_type=_scim_type_for(exc.status_code, request, exc.detail),
            headers=exc.headers,
        )
    if isinstance(exc, RequestValidationError):
        # RFC 7644 has no "unprocessable entity": a request FastAPI would
        # answer 422 is a 400 SCIM error. JSON decoding is syntax failure,
        # while validation of a decoded document is an invalid value.
        scim_type = SCIM_TYPE_INVALID_SYNTAX if _is_json_decode_error(exc) else SCIM_TYPE_INVALID_VALUE
        return scim_error_response(
            status_code=400,
            detail=_validation_detail(exc),
            scim_type=scim_type,
        )
    if isinstance(exc, StarletteHTTPException):
        return _http_exception_response(request, exc)
    _log.exception(
        "scim.unhandled_error",
        exc_info=exc,
        extra={"method": request.method, "path": request.url.path},
    )
    return scim_error_response(500, "The SCIM request failed due to an unexpected error")


def _http_exception_response(request: Request, exc: StarletteHTTPException) -> ScimJSONResponse:
    """Map a plain HTTPException, preserving its headers (WWW-Authenticate, Retry-After)."""
    return scim_http_exception_response(request, exc)


def scim_http_exception_response(
    request: Request,
    exc: StarletteHTTPException,
    *,
    headers: Mapping[str, str] | None = None,
) -> ScimJSONResponse:
    """Render a framework-level HTTPException (unknown path, wrong method) as SCIM."""
    return scim_error_response(
        status_code=exc.status_code,
        detail=_detail_text(exc.detail),
        scim_type=_scim_type_for(exc.status_code, request, exc.detail),
        headers=headers if headers is not None else exc.headers,
    )


def _scim_type_for(status_code: int, request: Request, raw_detail: object) -> str | None:
    """Choose the ``scimType``: an explicit one wins, then the request shape, then the status."""
    explicit = raw_detail.get("scimType") if isinstance(raw_detail, dict) else None
    if isinstance(explicit, str):
        return explicit
    if status_code == 400 and "filter" in request.query_params:
        return SCIM_TYPE_INVALID_FILTER
    return _SCIM_TYPE_BY_STATUS.get(status_code)


def _detail_text(raw_detail: object) -> str:
    """Reduce any FastAPI detail shape to the SCIM ``detail`` string."""
    if isinstance(raw_detail, str):
        return raw_detail
    if isinstance(raw_detail, Mapping):
        for key in ("detail", "error"):
            value = raw_detail.get(key)
            if isinstance(value, str):
                return value
        return _join_values(raw_detail.values())
    if isinstance(raw_detail, Iterable) and not isinstance(raw_detail, (bytes, bytearray)):
        return _join_values(raw_detail)
    if raw_detail is None:
        return "The SCIM request failed"
    return str(raw_detail)


def _join_values(values: Iterable[object]) -> str:
    parts = [str(value) for value in values if isinstance(value, (str, int, float))]
    return "; ".join(parts) if parts else "The SCIM request is invalid"


def _is_json_decode_error(exc: RequestValidationError) -> bool:
    """Return whether FastAPI rejected the request body as malformed JSON."""
    return any(error.get("type") in {"json_invalid", "json_decode"} for error in exc.errors())


def _validation_detail(exc: RequestValidationError) -> str:
    """Render FastAPI's first validation error as a SCIM ``detail`` sentence."""
    errors = exc.errors()
    if not errors:
        return "The request is invalid"
    first = errors[0]
    location = [part for part in first.get("loc", ()) if part not in _LOCATION_PREFIXES]
    message = first.get("msg", "invalid value")
    where = ".".join(str(part) for part in location)
    return f"{where}: {message}" if where else str(message)
