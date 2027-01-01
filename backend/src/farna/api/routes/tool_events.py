"""Authenticated runtime tool-event ingest route.

``POST /api/v1/runs/{run_id}/tool-events`` accepts reported tool events from a
sandbox runtime plugin over the existing Farna Control API, authenticated by the
per-run runner credential (``FARNA_CONTROL_API_KEY``). There is no listener on
the app host, no ephemeral port and no per-run shared secret.
"""

from __future__ import annotations

import logging
import math
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.api.constants import RETRY_AFTER_HEADER
from farna.api.dependencies import (
    RunScopedToolEventCredential,
    _get_engine,
    get_db_session,
    require_run_scoped_tool_event_credential,
)
from farna.api.models.tool_event import ToolEventIngestResponse, ToolEventRequest
from farna.core.audit_coverage import audited_system, bind_audit_actor_source, bind_audit_org
from farna.core.guardrails.tool_event_ingest import dispatch_stream_unavailable_alert, ingest_tool_event
from farna.core.rate_limiter import TokenBucketRegistry
from farna.db.rls import set_rls_org

router = APIRouter(prefix="/api/v1/runs", tags=["tool-events"])
_log = logging.getLogger(__name__)

_TOOL_EVENT_INGEST_PER_MINUTE = 120
_TOOL_EVENT_INGEST_MAX_KEYS = 1024
_tool_event_ingest_limiter = TokenBucketRegistry(
    rate=_TOOL_EVENT_INGEST_PER_MINUTE / 60.0,
    burst=_TOOL_EVENT_INGEST_PER_MINUTE,
    max_keys=_TOOL_EVENT_INGEST_MAX_KEYS,
)
MAX_TOOL_EVENT_REQUEST_BYTES = 262_144


async def _guard_tool_event_request(request: Request) -> None:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isascii() and content_length.isdigit() and int(content_length) > MAX_TOOL_EVENT_REQUEST_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Tool event request body is too large",
        )
    body = await request.body()
    if len(body) > MAX_TOOL_EVENT_REQUEST_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Tool event request body is too large",
        )


@router.post(
    "/{run_id}/tool-events",
    response_model=ToolEventIngestResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(_guard_tool_event_request),
        Depends(audited_system("api_access_post", "run", actor_source="unauthenticated")),
    ],
)
async def ingest_run_tool_event(
    run_id: uuid.UUID,
    event: ToolEventRequest,
    request: Request,
    credential: RunScopedToolEventCredential = require_run_scoped_tool_event_credential(),
    session: AsyncSession = Depends(get_db_session),
    engine: AsyncEngine = Depends(_get_engine),
) -> ToolEventIngestResponse:
    """Ingest one reported runtime tool event for the run bound to the credential."""
    bind_audit_org(request, credential.organisation_id)
    bind_audit_actor_source(request, "authenticated")
    ingest_key = f"tool-event-ingest:{credential.organisation_id}:{credential.run_id}"
    if not await _tool_event_ingest_limiter.consume(ingest_key):
        rejected_run_id = str(credential.run_id)
        rejected_org_id = str(credential.organisation_id)
        _log.warning(
            "tool_event.ingest.rate_limited",
            extra={"run_id": rejected_run_id, "organisation_id": rejected_org_id},
        )
        retry_after = max(1, math.ceil(1 / _tool_event_ingest_limiter.rate))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many tool events for this run. Try again later.",
            headers={RETRY_AFTER_HEADER: str(retry_after)},
        )
    descriptor = event.to_descriptor()
    async with session.begin():
        await set_rls_org(session, credential.organisation_id)
        outcome = await ingest_tool_event(
            session,
            org_id=credential.organisation_id,
            run_id=run_id,
            descriptor=descriptor,
            call_id=event.call_id,
            seq=event.seq,
            plugin_hash=event.plugin_hash,
        )
    if outcome.unavailable_transitioned:
        await dispatch_stream_unavailable_alert(
            engine=engine,
            org_id=credential.organisation_id,
            run_id=run_id,
            reason=outcome.unavailable_reason or "unavailable",
            rejected_count=outcome.rejected_count,
        )
    if outcome.status == "rejected":
        raise HTTPException(
            status_code=outcome.http_status,
            detail=f"Tool event rejected: {outcome.reason}",
        )
    return ToolEventIngestResponse(
        status=outcome.status,
        call_id=outcome.call_id,
        seq=outcome.seq,
        provenance="reported",
        witnessed_via=outcome.witnessed_via,
        stream_unavailable=outcome.stream_unavailable,
    )
