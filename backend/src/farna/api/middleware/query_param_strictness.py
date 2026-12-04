"""Reject query parameters the OpenAPI document does not declare (FAR-2957).

WHY THIS EXISTS
---------------
The document is the contract: an operation lists exactly the query parameters it
accepts, and FastAPI silently ignores every other one. So ``GET
/api/v1/pipelines?page_size=20&nonsense=1`` answers exactly as if ``nonsense``
had not been sent, while the document promises a closed parameter set. The RC
fuzz leg reports that gap as "API accepted schema-violating request".

This middleware enforces the document on the request path: for an operation the
document declares, any query parameter name not declared for that operation is
answered ``422`` with a typed problem that names it (``query.nonsense: Extra
inputs are not permitted``), the same shape and field-naming convention a
Pydantic validation error uses.

WHAT IT IS DERIVED FROM
-----------------------
The allowed set is READ FROM ``app.openapi()`` - the document itself, the thing
the ticket says disagrees with behaviour. It is not a second hand-maintained
list, so the promise and the enforcement cannot drift, and a parameter added to
a route's signature is permitted automatically (after the generated
``schema.ts`` is regenerated, which the schema-freshness gate enforces).

ORDERING
--------
It is registered INSIDE ``AuthenticationOrderMiddleware``, so an
unauthenticated caller is answered ``401`` first and never reaches this check
(FAR-2952's contract). It sits OUTSIDE the NUL-byte query guard so an unknown
parameter is named before the coarser shape refusal, and it is a plain ASGI
middleware that never reads the body, so SSE streams are unaffected.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
* An operation absent from the document (``include_in_schema=False``) has no
  published parameter set, so nothing is enforced for it.
* A path that matches no documented operation (an unknown path, or a path param
  value the router would not match) passes straight through: the router owns the
  404/405 answer.
* Only the FIRST matching operation is used, in document order, which is the
  order FastAPI registered the routes and therefore mirrors router matching for
  the overlapping templates this API has.
"""

from __future__ import annotations

import logging
import re
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import parse_qsl

from starlette.types import ASGIApp, Receive, Scope, Send

from farna.api.constants import API_PATH_PREFIX
from farna.api.models.problem import ProblemDetail, ProblemType

__all__ = [
    "StrictQueryParameterMiddleware",
    "build_query_contracts",
    "undeclared_query_parameters",
]

_log = logging.getLogger(__name__)

_HTTP_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"})
_TEMPLATE_PARAM = re.compile(r"\{([^{}]+)\}")
_EXTRA_INPUT_DETAIL = "Extra inputs are not permitted"


@dataclass(frozen=True, slots=True)
class _OperationQueryContract:
    """The declared query parameter names of ONE documented operation."""

    pattern: re.Pattern[str]
    allowed: frozenset[str]


def _compile_path_template(template: str) -> re.Pattern[str]:
    """Compile an OpenAPI path template into an anchored path regex."""
    parts = _TEMPLATE_PARAM.split(template)
    compiled: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 0:
            compiled.append(re.escape(part))
        else:
            compiled.append(".+" if part.endswith(":path") else "[^/]+")
    return re.compile("^" + "".join(compiled) + "$")


def _declared_query_names(operation: Mapping[str, Any], path_item_parameters: Any) -> frozenset[str]:
    """Every query parameter declared on one operation (plus path-item level).

    FastAPI emits parameters per operation; the path-item list is merged when a
    document hand-written or post-processed one carries it, so the rule is the
    same either way.
    """
    names: set[str] = set()
    for source in (path_item_parameters, operation.get("parameters")):
        if not isinstance(source, list):
            continue
        for parameter in source:
            if not isinstance(parameter, Mapping) or parameter.get("in") != "query":
                continue
            name = parameter.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return frozenset(names)


def build_query_contracts(schema: Mapping[str, Any]) -> dict[str, tuple[_OperationQueryContract, ...]]:
    """Build ``method -> ordered contracts`` from an OpenAPI document.

    Document (and therefore registration) order is preserved: the middleware
    takes the first matching contract, mirroring router matching.
    """
    paths = schema.get("paths")
    if not isinstance(paths, Mapping):
        return {}
    per_method: dict[str, list[_OperationQueryContract]] = {}
    for template, path_item in paths.items():
        if not isinstance(template, str) or not isinstance(path_item, Mapping):
            continue
        if template in _EXEMPT_TEMPLATES:
            continue
        path_item_parameters = path_item.get("parameters")
        pattern = _compile_path_template(template)
        for method, operation in path_item.items():
            if not isinstance(method, str) or method.upper() not in _HTTP_METHODS or not isinstance(operation, Mapping):
                continue
            per_method.setdefault(method.upper(), []).append(
                _OperationQueryContract(
                    pattern=pattern,
                    allowed=_declared_query_names(operation, path_item_parameters),
                )
            )
    return {method: tuple(contracts) for method, contracts in per_method.items()}


#: Documented operations whose query string is composed by a THIRD PARTY at a
#: browser navigation, not by our API client, so the closed-parameter-set
#: contract cannot apply. The OIDC authorization-server callback is the concrete
#: case: per RFC 6749 the authorisation server appends ``code``/``state`` on
#: success and ``error``/``error_description``/``error_uri``/``iss``/
#: ``session_state`` (and provider-specific extras) on failure, and the route
#: reads them from ``request.query_params`` because the set is not ours to
#: enumerate. Rejecting an undeclared name there would answer the browser 422
#: instead of completing (or redirecting) the SSO flow.
_EXEMPT_TEMPLATES: Final[frozenset[str]] = frozenset(
    {
        "/api/v1/auth/oidc/{provider}/callback",
    }
)


#: Per-app contract cache. Keyed weakly so a test app can be collected.
_INDEX_CACHE: Final[weakref.WeakKeyDictionary[Any, dict[str, tuple[_OperationQueryContract, ...]]]] = weakref.WeakKeyDictionary()


def _contracts_for(app: Any) -> dict[str, tuple[_OperationQueryContract, ...]]:
    cached = _INDEX_CACHE.get(app)
    if cached is not None:
        return cached
    openapi = getattr(app, "openapi", None)
    contracts: dict[str, tuple[_OperationQueryContract, ...]] = {}
    if openapi is not None:
        try:
            contracts = build_query_contracts(openapi())
        except Exception:  # a schema failure must not become a request failure
            _log.warning("api.query_contract_build_failed", exc_info=True)
            contracts = {}
    _INDEX_CACHE[app] = contracts
    return contracts


def _query_names(scope: Scope) -> list[str]:
    """Decoded query parameter names, in request order (duplicates preserved)."""
    raw_query = scope.get("query_string") or b""
    if not raw_query:
        return []
    return [name for name, _value in parse_qsl(raw_query.decode("latin-1"), keep_blank_values=True)]


def undeclared_query_parameters(scope: Scope, app: Any) -> tuple[str, ...]:
    """Unknown query parameter names for this request, in request order.

    Empty when the path is outside :data:`API_PATH_PREFIX`, matches no documented
    operation (the router owns that answer), or when every name is declared. A
    ``HEAD`` request is matched against the ``GET`` operation Starlette serves it
    from.

    The API prefix is the deliberate scope: the contract complaint is about the
    API surface, and /healthz is an operational liveness probe whose contract is
    the status code - refusing an extra cache-buster parameter there would turn
    a probe into an alarm with no fidelity gained.
    """
    path = str(scope.get("path", ""))
    if not (path == API_PATH_PREFIX or path.startswith(API_PATH_PREFIX + "/")):
        return ()
    method = str(scope.get("method", "")).upper()
    if method == "HEAD":
        method = "GET"
    contracts = _contracts_for(app).get(method)
    if not contracts:
        return ()
    matched = next((contract for contract in contracts if contract.pattern.match(path)), None)
    if matched is None:
        return ()
    return tuple(dict.fromkeys(name for name in _query_names(scope) if name not in matched.allowed))


def _request_id(scope: Scope) -> str | None:
    state = scope.get("state")
    value = state.get("request_id") if isinstance(state, Mapping) else None
    return value if isinstance(value, str) else None


def _unknown_parameter_response(scope: Scope, names: tuple[str, ...]) -> Any:
    detail = "; ".join(f"query.{name}: {_EXTRA_INPUT_DETAIL}" for name in names)
    return ProblemDetail.from_type(
        problem_type=ProblemType.VALIDATION_ERROR,
        detail=detail,
        instance=str(scope.get("path", "")),
        request_id=_request_id(scope),
    ).to_response()


class StrictQueryParameterMiddleware:
    """Answer 422 for a query parameter the document does not declare.

    Plain ASGI middleware (no request/response buffering). Registered inside the
    authentication-ordering guard, so the authenticated contract for a declared
    parameter is untouched and an unauthenticated caller still gets 401 first.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            names = undeclared_query_parameters(scope, scope.get("app"))
            if names:
                _log.info(
                    "api.undeclared_query_parameters",
                    extra={"path": scope.get("path", ""), "method": scope.get("method", ""), "parameters": list(names)},
                )
                response = _unknown_parameter_response(scope, names)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
