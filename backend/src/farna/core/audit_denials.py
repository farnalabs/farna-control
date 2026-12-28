"""Shared audit records for permission denials on REST and MCP read surfaces."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.audit_logger import append_audit_event
from farna.db.rls import set_rls_org, set_rls_user_context

_log = logging.getLogger(__name__)
PERMISSION_DENIED_EVENT = "permission_denied"
_LOG_KEY = "audit_denials.permission_denied.append_failed"


def permission_denied_payload(
    *,
    permission: str | None,
    required_role: str | None,
    actual_role: str | None,
    surface: str,
    detail: str | None = None,
    tool: str | None = None,
    method: str | None = None,
    path: str | None = None,
    resource_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Build the shared denial event payload."""
    payload: dict[str, Any] = {
        "permission": permission,
        "required_role": required_role,
        "actual_role": actual_role,
        "surface": surface,
        "resource_id": str(resource_id) if resource_id is not None else None,
    }
    if detail is not None:
        payload["detail"] = detail
    if tool is not None:
        payload["tool"] = tool
    if method is not None:
        payload["method"] = method
    if path is not None:
        payload["path"] = path
    return payload


async def append_permission_denied_with_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    org_role: str | None,
    payload: Mapping[str, Any],
    resource_id: uuid.UUID | None,
) -> None:
    """Append a permission denial through an existing request session (fail-open)."""
    if not isinstance(session, AsyncSession):
        _log.debug("audit_denials.permission_denied.skipped_non_session")
        return
    try:
        async with session.begin():
            await set_rls_org(session, org_id)
            if actor_user_id is not None:
                await set_rls_user_context(session, actor_user_id, org_role or "")
            await append_audit_event(
                session,
                org_id=org_id,
                event_type=PERMISSION_DENIED_EVENT,
                actor_user_id=actor_user_id,
                resource_type="authorization",
                resource_id=resource_id,
                payload_json=dict(payload),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(_LOG_KEY, extra={"org_id": str(org_id), "permission": payload.get("permission")}, exc_info=True)


async def append_permission_denied_fresh(
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    org_role: str | None,
    payload: Mapping[str, Any],
    resource_id: uuid.UUID | None,
) -> None:
    """Append an MCP permission denial on a fresh process-shared audit session (fail-open)."""
    try:
        from farna.core.audit_coverage import audit_session

        async with asynccontextmanager(audit_session)() as session, session.begin():
            await set_rls_org(session, org_id)
            if actor_user_id is not None:
                await set_rls_user_context(session, actor_user_id, org_role or "")
            await append_audit_event(
                session,
                org_id=org_id,
                event_type=PERMISSION_DENIED_EVENT,
                actor_user_id=actor_user_id,
                resource_type="authorization",
                resource_id=resource_id,
                payload_json=dict(payload),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(_LOG_KEY, extra={"org_id": str(org_id), "permission": payload.get("permission")}, exc_info=True)
