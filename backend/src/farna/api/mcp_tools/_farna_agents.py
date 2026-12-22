"""Shared MCP error mapping for Farna Agents and snippet tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError

from farna.core.agent_bundle import AgentBundleError
from farna.core.agent_composition import AgentCompositionError
from farna.core.mcp.scope_validator import MCPAuthorizationError
from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError


def agent_mcp_error(exc: Exception) -> dict[str, Any] | None:
    """Map a Farna Agents domain failure to a specific MCP error payload."""
    if isinstance(exc, AgentNotFoundError):
        return {"error": "not_found", "detail": str(exc)}
    if isinstance(exc, AgentConflictError):
        return {"error": "conflict", "detail": str(exc)}
    if isinstance(exc, (AgentValidationError, AgentCompositionError, AgentBundleError)):
        return {"error": "validation_failed", "detail": str(exc)}
    if isinstance(exc, HTTPException):
        code = "validation_failed" if exc.status_code < 500 else "server_error"
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return {"error": code, "detail": detail}
    return None


def agent_mcp_tool[**P](tool_name: str, failure_message: str) -> Callable[[Callable[P, Awaitable[dict[str, Any]]]], Callable[P, Awaitable[dict[str, Any]]]]:
    """Enforce auth and map Farna Agents domain failures to specific MCP error payloads."""

    def decorator(func: Callable[P, Awaitable[dict[str, Any]]]) -> Callable[P, Awaitable[dict[str, Any]]]:
        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> dict[str, Any]:
            from farna.api.mcp_server import (
                _MSG_DB_MIGRATION_REQUIRED,
                _MSG_TOKEN_REVOKED,
                _tool_auth_error,
                _tool_exception_error,
            )
            from farna.api.mcp_tools._patch_surface import _check_agent_tool_scope, _log, validate_current_auth

            try:
                if not await validate_current_auth():
                    return _tool_auth_error(_MSG_TOKEN_REVOKED)
                _check_agent_tool_scope(tool_name)
                return await func(*args, **kwargs)
            except MCPAuthorizationError as exc:
                return {"error": "insufficient_scope", "detail": str(exc)}
            except ProgrammingError:
                _log.exception(f"{tool_name} failed")
                return {"error": "migration_required", "detail": _MSG_DB_MIGRATION_REQUIRED}
            except Exception as exc:
                mapped = agent_mcp_error(exc)
                if mapped is not None:
                    return mapped
                _log.exception(f"{tool_name} failed")
                return _tool_exception_error(failure_message, exc, f"mcp.{tool_name}")

        return wrapper

    return decorator
