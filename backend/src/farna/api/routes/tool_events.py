"""Authenticated runtime tool-event ingest route.

``POST /api/v1/runs/{run_id}/tool-events`` accepts reported tool events from a
sandbox runtime plugin over the existing Modulo API, authenticated by the
per-run runner credential (``FARNA_CONTROL_API_KEY``). There is no listener on
the app host, no ephemeral port and no per-run shared secret.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.api.dependencies import (
    RunScopedToolEventCredential,
    _get_engine,
    get_db_session,
    require_run_scoped_tool_event_credential,
)
from farna.api.models.tool_event import ToolEventIngestResponse, ToolEventRequest
from farna.core.audit_coverage import audited_system, bind_audit_actor_source, bind_audit_org
from farna.core.guardrails.tool_event_ingest import dispatch_stream_unavailable_alert, ingest_tool_event
from farna.db.rls import set_rls_org

router = APIRouter(prefix="/api/v1/runs", tags=["tool-events"])


@router.post(
    "/{run_id}/tool-events",
    response_model=ToolEventIngestResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(audited_system("api_access_post", "run", actor_source="unauthenticated", success_event_inline=True)),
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
