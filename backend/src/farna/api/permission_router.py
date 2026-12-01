"""An ``APIRouter`` that applies one dependency to its mutating routes.

A role gate that must cover every write route in a module but leave its reads
open cannot live in the router's ``dependencies=[...]`` (that gates reads too),
and repeating it on every handler signature changes each handler for what is not
a wire-contract change. This router attaches the supplied dependency to routes
whose HTTP method is mutating and whose path matches an optional prefix, so the
gate is declared once, at the router, and stays visible to route introspection:
the tagged ``Depends`` is appended to ``route.dependencies`` exactly as an
``APIRouter(dependencies=[...])`` entry would be.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from fastapi import APIRouter

F = TypeVar("F", bound=Callable[..., Any])

#: The HTTP methods that mutate state. A read gate is a different control; this
#: helper exists so a write gate does not also cover the module's reads.
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def permission_gated_router(
    gate: Any,
    *,
    path_prefix: str = "",
    mutating_methods: frozenset[str] = _MUTATING_METHODS,
    **router_kwargs: Any,
) -> APIRouter:
    """Return an ``APIRouter`` that adds *gate* to matching mutating routes.

    *gate* is a ``Depends`` object (e.g. ``require_permission(...)``). It is
    appended to the route's dependencies when the route's method is in
    *mutating_methods* and its path (relative to the router prefix) starts with
    *path_prefix*. All other arguments are forwarded to ``APIRouter``.
    """
    router = APIRouter(**router_kwargs)
    add_route = router.add_api_route

    def add_api_route(
        path: str,
        endpoint: F,
        *,
        methods: set[str] | list[str] | None = None,
        dependencies: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        effective = {method.upper() for method in (methods or ["GET"])}
        route_dependencies = list(dependencies or [])
        if path.startswith(path_prefix) and effective & mutating_methods:
            route_dependencies.append(gate)
        add_route(path, endpoint, methods=methods, dependencies=route_dependencies, **kwargs)

    router.add_api_route = add_api_route  # type: ignore[method-assign]
    return router
