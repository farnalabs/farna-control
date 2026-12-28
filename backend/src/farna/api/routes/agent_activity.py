"""Metadata-only Agent activity read surface (RUN-02).

The Agent activity view is a redacted operator view over allowlisted capture
metadata and configuration: configuration snapshots, governance events,
tool-call and model-call metadata, approvals, policy decisions, capability
deltas and capture-degraded state. It never returns non-allowlisted fields and
there is no raw store.

Endpoints
---------
GET /api/v1/runs/{run_id}/agent-activity
    Return the run's allowlisted capture records, capability deltas and
    capture-degraded state.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import status as http_status  # nosemgrep: loopvar-shadows-import
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_RUN_NOT_FOUND
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.routes.runs import _capability_delta_display_rows
from farna.api.run_scope import load_run_in_scope
from farna.auth.dependencies import apply_principal_credential_scope, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import RUNS_AGENT_ACTIVITY_PERMISSION
from farna.capture.activity import (
    AGENT_ACTIVITY_CAPTURE_SCOPE,
    AGENT_ACTIVITY_SCOPE_NOTE,
    AgentActivityProjection,
    project_capture_rows,
)
from farna.core.audit_coverage import audited, bind_audit_resource
from farna.db.crud.observation_capture import list_observation_captures
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1", tags=["agent-activity"])

_log = logging.getLogger(__name__)
_CODE_AGENT_ACTIVITY = "runs.agent_activity"


class AgentActivityCaptureRecord(BaseModel):
    """One allowlisted capture record rendered in the Agent activity view."""

    capture_class: str
    captured_at: datetime | None = None
    schema_version: str
    capture_degraded: bool = False
    provenance: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)


class AgentActivityResponse(BaseModel):
    """The run's metadata-only Agent activity, grouped by allowlisted class."""

    run_id: uuid.UUID
    capture_scope: Literal["metadata_and_configuration"] = "metadata_and_configuration"
    scope_note: str = AGENT_ACTIVITY_SCOPE_NOTE
    capture_degraded: bool = False
    degraded_capture_count: int = 0
    degraded_capture_classes: list[str] = Field(default_factory=list)
    configuration_snapshots: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    governance_events: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    tool_calls: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    model_calls: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    approvals: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    policy_decisions: list[AgentActivityCaptureRecord] = Field(default_factory=list)
    capability_deltas: list[dict[str, str]] = Field(default_factory=list)
    capability_deltas_unavailable: bool = False


def _section_records(projection: AgentActivityProjection, section: str) -> list[AgentActivityCaptureRecord]:
    return [AgentActivityCaptureRecord.model_validate(item) for item in projection.sections[section]]


async def _load_binding_snapshot_rows(session: AsyncSession, run_id: uuid.UUID) -> list[RunBindingSnapshot]:
    result = await session.execute(select(RunBindingSnapshot).where(RunBindingSnapshot.run_id == run_id).order_by(RunBindingSnapshot.slot.asc()))
    return list(result.scalars().all())


def _bind_agent_activity_audit_resource(request: Request) -> None:
    run_id = request.path_params.get("run_id")
    if run_id is not None:
        bind_audit_resource(request, str(run_id))


@router.get(
    "/runs/{run_id}/agent-activity",
    dependencies=[
        Depends(_bind_agent_activity_audit_resource),
        Depends(
            audited(
                "run_agent_activity_viewed",
                "run",
                principal_dep=get_current_tenant_user_or_api_key,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930
        ),
    ],
)
@handle_db_errors(_CODE_AGENT_ACTIVITY)
async def get_run_agent_activity_endpoint(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential(RUNS_AGENT_ACTIVITY_PERMISSION)],
) -> AgentActivityResponse:
    """Return the run's allowlisted metadata and configuration activity.

    The run is resolved through the shared org-scoped loader (team boundary
    included), so a missing or out-of-scope run answers 404 and never an empty
    view. Stored capture rows are re-validated through the closed allowlist on
    read; a non-allowlisted or degraded record is withheld and reported as
    capture-degraded. Capability deltas come from the run's frozen binding
    snapshot rows, never from live configuration. A failed capability-delta read
    is reported as unavailable, distinct from a run with no deltas. Every
    authorized access records an attributable ``run_agent_activity_viewed``
    audit event naming the acting principal and the run; an audit append failure
    refuses the view (fail-closed) instead of returning it unaudited.
    """
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        run = await load_run_in_scope(session, principal, run_id)
        if run is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=MSG_RUN_NOT_FOUND)
        rows = await list_observation_captures(session, run_id=run_id)
    projection = project_capture_rows(rows)
    capability_deltas: list[dict[str, str]] = []
    capability_deltas_unavailable = False
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await apply_principal_credential_scope(session, principal)
            snapshot_rows = await _load_binding_snapshot_rows(session, run_id)
        capability_deltas = _capability_delta_display_rows(snapshot_rows) if snapshot_rows else []
    except Exception:
        _log.warning(
            "runs.agent_activity.capability_deltas_unavailable",
            extra={"run_id": str(run_id)},
            exc_info=True,
        )
        capability_deltas = []
        capability_deltas_unavailable = True
    return AgentActivityResponse(
        run_id=run_id,
        capture_scope=AGENT_ACTIVITY_CAPTURE_SCOPE,
        scope_note=AGENT_ACTIVITY_SCOPE_NOTE,
        capture_degraded=projection.capture_degraded,
        degraded_capture_count=projection.degraded_capture_count,
        degraded_capture_classes=list(projection.degraded_capture_classes),
        configuration_snapshots=_section_records(projection, "configuration_snapshots"),
        governance_events=_section_records(projection, "governance_events"),
        tool_calls=_section_records(projection, "tool_calls"),
        model_calls=_section_records(projection, "model_calls"),
        approvals=_section_records(projection, "approvals"),
        policy_decisions=_section_records(projection, "policy_decisions"),
        capability_deltas=capability_deltas,
        capability_deltas_unavailable=capability_deltas_unavailable,
    )


__all__ = [
    "AgentActivityCaptureRecord",
    "AgentActivityResponse",
    "get_run_agent_activity_endpoint",
    "router",
]
