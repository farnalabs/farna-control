"""Period activity reports and their scheduled exports."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import (
    get_db_session,
    require_permission,
    require_permission_any_credential,
)
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.reports.activity_report import (
    format_activity_report,
    generate_activity_report,
)
from farna.core.reports.scheduler import compute_next_send
from farna.db.crud.scheduled_report import create_activity_scheduled_report
from farna.db.rls import set_rls_org

router = APIRouter(prefix="/api/v1/activity-reports", tags=["activity-reports"])


class ActivityReportScheduleRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    cron_expression: str = Field(min_length=1, max_length=100)
    start: datetime | None = None
    end: datetime | None = None
    format: str = "json"
    recipients: list[str] = Field(min_length=1)


class ActivityReportFactResponse(BaseModel):
    value: Any
    provenance: str
    source: str


class ActivityReportPeriodResponse(BaseModel):
    start: str
    end: str


class ActivityReportResponse(BaseModel):
    report: str
    organisation_id: str
    generated_at: str
    period: ActivityReportPeriodResponse
    summary: dict[str, ActivityReportFactResponse]
    runs: list[dict[str, Any]]
    changes: list[dict[str, Any]]
    failures: list[dict[str, Any]]
    refusals: list[dict[str, Any]]
    policy_stops: list[dict[str, Any]]
    escalations: list[dict[str, Any]]
    approvals: list[dict[str, Any]]
    gaps: list[dict[str, Any]]


class ActivityReportScheduleResponse(BaseModel):
    id: str
    name: str
    report_type: str
    cron_expression: str
    next_send_at: str | None
    active: bool


def _normalise_dt(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@router.get(
    "",
    response_model=ActivityReportResponse,
    responses={422: {"description": "Invalid report parameters"}},
)
async def get_activity_report(
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    format: str = Query("json", pattern="^(json|csv)$"),
    principal: TenantPrincipal = require_permission_any_credential("analytics.query"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any] | Response:
    """Return a provenance-graded activity report for the requested period."""
    now = datetime.now(UTC)
    end = _normalise_dt(date_to) or now
    start = _normalise_dt(date_from)
    config: dict[str, Any] = {"format": format, "start": start.isoformat() if start else None, "end": end.isoformat()}
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        try:
            report = await generate_activity_report(session, principal.organisation_id, config)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    if format == "csv":
        payload = format_activity_report(report)
        return Response(content=payload["body_text"], media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="activity-report.csv"'})
    return report


@router.post(
    "/schedules",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("activity_report_scheduled", "activity_report", principal_dep=get_current_tenant_user))],
    responses={422: {"description": "Invalid schedule parameters"}},
)
async def create_activity_report_schedule(
    request: ActivityReportScheduleRequest,
    principal: TenantPrincipal = require_permission("cost.manage"),
    session: AsyncSession = Depends(get_db_session),
) -> ActivityReportScheduleResponse:
    """Schedule the same report generator used by the on-demand view."""
    if request.format not in {"json", "csv"}:
        raise HTTPException(status_code=422, detail="format must be json or csv")
    recipients = [email for email in request.recipients if email]
    if len(recipients) != len(request.recipients):
        raise HTTPException(status_code=422, detail="recipients must be non-empty strings")
    try:
        first_send = compute_next_send(request.cron_expression)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid cron expression: {exc}") from None
    start = _normalise_dt(request.start)
    end = _normalise_dt(request.end)
    if start is not None and end is not None and start >= end:
        raise HTTPException(status_code=422, detail="start must be before end")
    config: dict[str, Any] = {
        "format": request.format,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "schedule_type": "recurring",
    }
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        report = await create_activity_scheduled_report(
            session,
            organisation_id=principal.organisation_id,
            name=request.name,
            cron_expression=request.cron_expression,
            config=config,
            recipients=recipients,
            account_id=principal.account_id,
            next_run_at=first_send,
        )
    return ActivityReportScheduleResponse(
        id=str(report.id),
        name=report.name,
        report_type=report.report_type,
        cron_expression=report.cron_expression,
        next_send_at=report.next_send_at.isoformat() if report.next_send_at else None,
        active=report.active,
    )
