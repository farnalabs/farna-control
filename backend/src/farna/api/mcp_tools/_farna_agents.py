"""Shared MCP error mapping for Farna Agents and snippet tools."""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, ParamSpec

from fastapi import HTTPException
from sqlalchemy.exc import OperationalError, ProgrammingError

from farna.auth.permissions import PermissionDenied, resolve_required
from farna.core.agent_bundle import AgentBundleError
from farna.core.agent_composition import AgentCompositionError
from farna.core.audit_denials import append_permission_denied_fresh, permission_denied_payload
from farna.core.mcp.scope_validator import TOOL_SCOPE_REQUIREMENTS, MCPAuthorizationError
from farna.core.secret_use import SecretUseActor, SecretUseDenied
from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError

_log = logging.getLogger(__name__)
_P = ParamSpec("_P")


def secret_use_actor_from_mcp() -> SecretUseActor | None:
    """Build the secret-use actor from the live MCP request context."""
    from farna.api.mcp_server import McpAuthContextError
    from farna.api.mcp_tools._patch_surface import (
        _ctx_key_grants_val,
        _ctx_org_id_val,
        _ctx_role_val,
        _ctx_team_id_val,
        _ctx_user_id_val,
    )

    try:
        organisation_id = _ctx_org_id_val()
    except McpAuthContextError:
        return None
    try:
        account_id = _ctx_user_id_val()
    except Exception:
        account_id = None
    return SecretUseActor(
        organisation_id=organisation_id,
        account_id=account_id,
        org_role=_ctx_role_val(),
        key_grants=_ctx_key_grants_val(),
        surface="mcp",
        credential="api_key",
        team_id=_ctx_team_id_val(),
    )


def agent_mcp_error(exc: Exception) -> dict[str, Any] | None:
    """Map a Farna Agents domain failure to a specific MCP error payload."""
    if isinstance(exc, SecretUseDenied):
        return {"error": "secret_use_required", "detail": exc.detail}
    if isinstance(exc, AgentNotFoundError):
        return {"error": "not_found", "detail": str(exc)}
    if isinstance(exc, AgentConflictError):
        return {"error": "conflict", "detail": str(exc)}
    if isinstance(exc, (AgentValidationError, AgentCompositionError, AgentBundleError)):
        return {"error": "validation_failed", "detail": str(exc)}
    if isinstance(exc, PermissionDenied):
        return {"error": "insufficient_scope", "detail": str(exc)}
    if isinstance(exc, HTTPException):
        code = "validation_failed" if exc.status_code < 500 else "server_error"
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return {"error": code, "detail": detail}
    if isinstance(exc, ValueError):
        return {"error": "validation_failed", "detail": str(exc)}
    return None


def _tool_resource_id(func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> uuid.UUID | None:
    try:
        bound = inspect.signature(func).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    for name in ("agent_id", "version_id", "snippet_id", "folder_id", "tag_id"):
        value = bound.arguments.get(name)
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError:
                continue
    return None


async def _record_mcp_permission_denial(
    *,
    tool_name: str,
    detail: str,
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    try:
        from farna.api.mcp_tools._patch_surface import _ctx_org_id_val, _ctx_role_val, _ctx_user_id_val

        try:
            org_id = _ctx_org_id_val()
        except Exception:
            return
        try:
            actor_user_id = _ctx_user_id_val()
        except Exception:
            actor_user_id = None
        org_role = _ctx_role_val()
        permission = TOOL_SCOPE_REQUIREMENTS.get(tool_name)
        resource_id = _tool_resource_id(func, args, kwargs)
        payload = permission_denied_payload(
            permission=permission,
            required_role=resolve_required(permission) if permission else None,
            actual_role=org_role,
            surface="mcp",
            detail=detail,
            tool=tool_name,
            resource_id=resource_id,
        )
        await append_permission_denied_fresh(
            org_id=org_id,
            actor_user_id=actor_user_id,
            org_role=org_role,
            payload=payload,
            resource_id=resource_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("agent_mcp_tool.denial_audit_failed tool=%s", tool_name, exc_info=True)


def agent_mcp_tool(tool_name: str, failure_message: str) -> Callable[[Callable[_P, Awaitable[dict[str, Any]]]], Callable[_P, Awaitable[dict[str, Any]]]]:
    """Enforce auth and map Farna Agents domain failures to specific MCP error payloads."""

    def decorator(func: Callable[_P, Awaitable[dict[str, Any]]]) -> Callable[_P, Awaitable[dict[str, Any]]]:
        @wraps(func)
        async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> dict[str, Any]:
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
                await _record_mcp_permission_denial(
                    tool_name=tool_name,
                    detail=str(exc),
                    func=func,
                    args=tuple(args),
                    kwargs=dict(kwargs),
                )
                return {"error": "insufficient_scope", "detail": str(exc)}
            except OperationalError:
                raise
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
