"""Shared HTTP error mapping for Farna Agents and snippet route modules."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec, TypeVar

from fastapi import HTTPException, status

from farna.auth.permissions import PermissionDenied
from farna.core.agent_bundle import AgentBundleError
from farna.core.agent_composition import AgentCompositionError
from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError

_P = ParamSpec("_P")
_R = TypeVar("_R")


def domain_error_to_http(exc: Exception) -> HTTPException:
    """Map Farna Agents domain failures to their REST status codes."""
    if isinstance(exc, AgentNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, AgentConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (AgentValidationError, AgentCompositionError, AgentBundleError)):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    if isinstance(exc, PermissionDenied):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unexpected agent service error")


def handle_agent_errors(  # noqa: UP047 - Python 3.11 preflight AST cannot parse PEP 695 syntax
    func: Callable[_P, Awaitable[_R]],
) -> Callable[_P, Awaitable[_R]]:
    """Convert Farna Agents domain exceptions into HTTP errors."""

    @wraps(func)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return await func(*args, **kwargs)
        except (AgentNotFoundError, AgentConflictError, AgentValidationError, AgentCompositionError, AgentBundleError, PermissionDenied) as exc:
            raise domain_error_to_http(exc) from None

    return wrapper
