"""Admin API for rejected SCIM writes.

Always mounted, and not plan gated, so a warning recorded while SCIM was on
stays readable after it is switched off or the plan changes. A warning is only
ever cleared by an administrator: a later successful SCIM request does not
prove that the rejected change was delivered.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission, require_permission_any_credential
from farna.auth.dependencies import apply_principal_credential_scope, get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited, bind_audit_details, bind_audit_resource
from farna.db.crud.scim_rejected_write import (
    acknowledge_rejected_write,
    count_acknowledged,
    kind_of,
    list_rejected_writes,
    purge_expired,
    rejected_write_exists,
    resolve_resource_names,
)
from farna.db.models.scim_rejected_write import ScimRejectedWrite
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/admin/scim/rejected-writes", tags=["admin-scim"])


class ScimRejectedWriteResponse(BaseModel):
    id: uuid.UUID
    resource_type: str
    kind: Literal["resource", "unidentified", "overflow", "throttled", "refused"]
    resource_id: uuid.UUID | None
    resource_name: str | None
    user_name: str | None
    external_id: str | None
    display_name: str | None
    method: str
    status_code: int
    scim_type: str | None
    detail: str
    failure_count: int
    revision: int
    first_failed_at: datetime
    last_failed_at: datetime
    acknowledged_at: datetime | None


class ScimRejectedWriteListResponse(BaseModel):
    items: list[ScimRejectedWriteResponse]
    total: int
    open_count: int
    acknowledged_count: int


class AcknowledgeRequest(BaseModel):
    revision: int = Field(ge=1, description="The revision shown when the warning was read")


class AcknowledgeItem(AcknowledgeRequest):
    id: uuid.UUID


class BulkAcknowledgeRequest(BaseModel):
    items: list[AcknowledgeItem] = Field(min_length=1, max_length=100)


class BulkAcknowledgeResponse(BaseModel):
    acknowledged: int
    skipped: int = Field(description="Warnings that changed, or were already acknowledged, since they were read")


def _response(row: ScimRejectedWrite, name: str | None) -> ScimRejectedWriteResponse:
    return ScimRejectedWriteResponse(
        id=row.id,
        resource_type=row.resource_type,
        kind=kind_of(row.resource_key),
        resource_id=row.resource_id,
        resource_name=name,
        user_name=row.user_name,
        external_id=row.external_id,
        display_name=row.display_name,
        method=row.method,
        status_code=row.status_code,
        scim_type=row.scim_type,
        detail=row.detail,
        failure_count=row.failure_count,
        revision=row.revision,
        first_failed_at=row.first_failed_at,
        last_failed_at=row.last_failed_at,
        acknowledged_at=row.acknowledged_at,
    )


@router.get("")
@handle_db_errors("admin.scim_sync.list")
async def list_scim_rejected_writes(
    current_user: Annotated[TenantPrincipal, require_permission_any_credential("scim_sync.list")],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    include_acknowledged: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
) -> ScimRejectedWriteListResponse:
    org_id = current_user.organisation_id
    async with session.begin():
        await set_rls_org(session, org_id)
        await set_rls_user_context(session, current_user.account_id, current_user.org_role)
        await apply_principal_credential_scope(session, current_user)
        await purge_expired(session, org_id)
        acknowledged_count = await count_acknowledged(session, org_id)
        rows, total, open_count = await list_rejected_writes(session, org_id, include_acknowledged=include_acknowledged, limit=limit, offset=offset)
        names = await resolve_resource_names(session, org_id, rows)
        items = [_response(row, names.get(row.resource_id) if row.resource_id else None) for row in rows]
    return ScimRejectedWriteListResponse(items=items, total=total, open_count=open_count, acknowledged_count=acknowledged_count)


@router.post(
    "/acknowledge",
    dependencies=[
        Depends(
            audited(
                "scim_rejected_writes_acknowledged",
                "scim_rejected_write",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors("admin.scim_sync.acknowledge_many")
async def acknowledge_scim_rejected_writes(
    req: BulkAcknowledgeRequest,
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission("scim_sync.acknowledge")],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> BulkAcknowledgeResponse:
    """Acknowledge exactly the warnings, at the revisions, the administrator was shown."""
    org_id = current_user.organisation_id
    cleared: list[str] = []
    async with session.begin():
        await set_rls_org(session, org_id)
        for item in req.items:
            row = await acknowledge_rejected_write(session, org_id, item.id, revision=item.revision, account_id=current_user.account_id)
            if row is not None:
                cleared.append(str(row.id))
    skipped = len(req.items) - len(cleared)
    bind_audit_details(request, {"acknowledged_ids": cleared, "skipped": skipped})
    return BulkAcknowledgeResponse(acknowledged=len(cleared), skipped=skipped)


@router.post(
    "/{write_id}/acknowledge",
    dependencies=[
        Depends(
            audited(
                "scim_rejected_write_acknowledged",
                "scim_rejected_write",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors("admin.scim_sync.acknowledge")
async def acknowledge_scim_rejected_write(
    write_id: uuid.UUID,
    req: AcknowledgeRequest,
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission("scim_sync.acknowledge")],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ScimRejectedWriteResponse:
    org_id = current_user.organisation_id
    bind_audit_resource(request, write_id)
    async with session.begin():
        await set_rls_org(session, org_id)
        row = await acknowledge_rejected_write(session, org_id, write_id, revision=req.revision, account_id=current_user.account_id)
        if row is None:
            if await rejected_write_exists(session, org_id, write_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This warning changed or was already acknowledged. Reload and check again.",
                )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rejected SCIM write not found")
        names = await resolve_resource_names(session, org_id, [row])
        return _response(row, names.get(row.resource_id) if row.resource_id else None)
