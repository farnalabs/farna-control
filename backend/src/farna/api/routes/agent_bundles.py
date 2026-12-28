"""Runner-facing canonical agent bundle endpoint.

Serves the exact immutable ``bundle_text`` bytes stored on a published
``agent_versions`` row to a caller presenting ONLY the dedicated per-attempt
agent bundle-fetch grant.  Generic org API keys, runner-role keys, run-scoped
runner keys and user JWTs are refused; operators use the separate export path.
The endpoint never resolves ``latest``, never regenerates the bundle, and
returns no secret references or values.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_shared_session_factory
from farna.core.agent_bundle_grants import (
    AgentBundleGrantDeniedError,
    audit_agent_bundle_refusal,
    bundle_token_prefix,
    fetch_agent_bundle_with_grant,
    resolve_agent_bundle_grant_org,
    resolve_generic_api_key_org,
)

_log = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)

router = APIRouter(prefix="/api/v1/agent-versions", tags=["agent-versions"])

_DETAIL_NOT_AUTHENTICATED = "Not authenticated"
_DETAIL_INVALID_GRANT = "Invalid or expired agent bundle grant"
_DETAIL_GRANT_REQUIRED = "agent_bundle_grant_required: dedicated agent bundle-fetch grant required; generic API keys, runner-role keys and user tokens are refused"
_DETAIL_FETCH_DENIED = "agent_bundle_fetch_denied: {reason}"
_BEARER_HEADERS = {"WWW-Authenticate": "Bearer"}
_FETCH_DENIED_EVENT = "agent_bundle.fetch_denied"
_REASON_FIELD = "reason"


async def require_agent_bundle_grant(
    token: str,
    *,
    version_id: uuid.UUID,
    factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """Accept only the dedicated abg_ grant credential; refuse broad/generic keys."""
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_DETAIL_NOT_AUTHENTICATED, headers=_BEARER_HEADERS)
    if token.startswith("mk_") or not token.startswith("abg_"):
        if token.startswith("mk_"):
            try:
                key_org = await resolve_generic_api_key_org(factory, token)
            except Exception:
                key_org = None
            if key_org is not None:
                await audit_agent_bundle_refusal(factory, org_id=key_org, version_id=version_id, reason="generic_api_key_refused")
        _log.warning(_FETCH_DENIED_EVENT, extra={_REASON_FIELD: "credential_type_refused"})
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_DETAIL_GRANT_REQUIRED)
    if bundle_token_prefix(token) is None:
        _log.info(_FETCH_DENIED_EVENT, extra={_REASON_FIELD: "grant_invalid"})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_DETAIL_INVALID_GRANT, headers=_BEARER_HEADERS)
    org_id: uuid.UUID | None = None
    try:
        org_id = await resolve_agent_bundle_grant_org(factory, token)
    except Exception:
        _log.warning("agent_bundle.grant_lookup_failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent bundle grant lookup temporarily unavailable.",
        ) from None
    if org_id is None:
        _log.info(_FETCH_DENIED_EVENT, extra={_REASON_FIELD: "grant_invalid"})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_DETAIL_INVALID_GRANT, headers=_BEARER_HEADERS)
    return org_id


@router.get("/{version_id}/bundle")
@handle_db_errors("agent_bundles.fetch")
async def get_agent_version_bundle(
    version_id: uuid.UUID,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_shared_session_factory)],
) -> Response:
    """Return the exact stored canonical bundle bytes for the grant's version."""
    token = credentials.credentials if credentials is not None else ""
    org_id = await require_agent_bundle_grant(token, version_id=version_id, factory=factory)
    try:
        result = await fetch_agent_bundle_with_grant(factory, org_id=org_id, token=token, version_id=version_id)
    except AgentBundleGrantDeniedError as exc:
        _log.info(_FETCH_DENIED_EVENT, extra={_REASON_FIELD: exc.reason, "agent_version_id": str(version_id)})
        http_status = status.HTTP_401_UNAUTHORIZED if exc.http_status == 401 else status.HTTP_403_FORBIDDEN
        headers: dict[str, str] | None = _BEARER_HEADERS if http_status == status.HTTP_401_UNAUTHORIZED else None
        raise HTTPException(
            status_code=http_status,
            detail=_DETAIL_FETCH_DENIED.format(reason=exc.reason),
            headers=headers,
        ) from None
    return Response(
        content=result.bundle_bytes,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Farna-Bundle-Digest": result.bundle_digest,
        },
    )
