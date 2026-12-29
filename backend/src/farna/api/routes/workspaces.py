"""Workspace grouping CRUD REST API (ADR 077 §1, FAR-3678).

Phase 1 exposes org-visible workspaces only. Create/update/delete are org-admin
only; list and get return only workspaces open to the caller. Soft delete is
refused while live pipelines reference the workspace (the count is named in the
error). Create/update/delete and their business-rule denials are audited.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    get_db_session,
    require_permission,
    require_permission_any_credential,
    require_team_membership_or_admin,
    require_team_membership_or_admin_any_credential,
)
from farna.api.pagination_params import validate_page
from farna.api.team_scope import resolve_workspace_team_scope, validate_owner_team_for_create
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event, append_audit_event_isolated
from farna.db.crud.workspace import (
    WorkspaceHasPipelinesError,
    create_workspace,
    get_workspace,
    list_workspaces,
    soft_delete_workspace,
    update_workspace_loaded,
    workspace_is_open,
    workspace_name_taken,
)
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_org, set_rls_user_context

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])

_MSG_WORKSPACE_NOT_FOUND = "Workspace not found"
_MSG_NAME_CONFLICT = "A workspace with this name already exists in this organisation"
_MSG_TEAM_PRIVATE_UNAVAILABLE = "Team-private workspaces are not available in this phase"
_CODE_NAME_CONFLICT = "workspace_name_conflict"
_CODE_TEAM_PRIVATE = "team_private_workspace_unavailable"
_CODE_HAS_PIPELINES = "workspace_has_pipelines"


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    visibility: str = Field(default="org", pattern=r"^(org|team)$")
    owner_team_id: uuid.UUID | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Workspace name must not be null")
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("Workspace name must not be empty or whitespace-only")
            return stripped
        return value


class WorkspaceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    visibility: str | None = Field(None, pattern=r"^(org|team)$")
    owner_team_id: uuid.UUID | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Workspace name must not be null")
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("Workspace name must not be empty or whitespace-only")
            return stripped
        return value

    @field_validator("visibility", mode="before")
    @classmethod
    def _reject_null_visibility(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Workspace visibility must not be null")
        return value


class WorkspaceResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    description: str | None
    owner_team_id: uuid.UUID | None
    visibility: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class WorkspaceListResponse(BaseModel):
    items: list[WorkspaceResponse]
    total: int
    page: int
    page_size: int


async def _audit_denial(
    session: AsyncSession,
    principal: TenantPrincipal,
    *,
    event_type: str,
    workspace_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    """Record a workspace business-rule denial in a fresh transaction."""
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="workspace",
        resource_id=workspace_id,
        event_type=event_type,
        payload={"denied": True, **payload},
        log_key=f"routes.workspaces.{event_type}_audit_failed",
    )


@router.get("")
@handle_db_errors("workspaces.list")
async def list_workspaces_endpoint(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential("workspace.list"),
) -> WorkspaceListResponse:
    validate_page(page)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        result = await list_workspaces(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            org_role=principal.org_role,
            page=page,
            page_size=page_size,
        )
    return WorkspaceListResponse(
        items=[WorkspaceResponse.model_validate(w) for w in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("workspace_created", "workspace", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("workspaces.create")
async def create_workspace_endpoint(
    req: WorkspaceCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("workspace.create"),
) -> WorkspaceResponse:
    if req.visibility != "org":
        await _audit_denial(
            session,
            principal,
            event_type="workspace.create_denied",
            workspace_id=None,
            payload={"reason": "team_private_unavailable", "name": req.name},
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEAM_PRIVATE, "detail": _MSG_TEAM_PRIVATE_UNAVAILABLE},
        )
    name_conflict = False
    workspace: Workspace | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            if await workspace_name_taken(session, org_id=principal.organisation_id, name=req.name):
                name_conflict = True
                raise _WorkspaceNameConflictError
            workspace = await create_workspace(
                session,
                org_id=principal.organisation_id,
                name=req.name,
                description=req.description,
                visibility=req.visibility,
                owner_team_id=req.owner_team_id,
                created_by=principal.account_id,
            )
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="workspace.created",
                actor_user_id=principal.account_id,
                resource_type="workspace",
                resource_id=workspace.id,
                payload_json={"name": workspace.name, "visibility": workspace.visibility},
            )
    except _WorkspaceNameConflictError:
        name_conflict = True
    except IntegrityError as exc:
        if "uq_workspaces_org_name" not in str(getattr(exc, "orig", exc)).lower():
            raise
        name_conflict = True
    if name_conflict:
        await _audit_denial(
            session,
            principal,
            event_type="workspace.create_denied",
            workspace_id=None,
            payload={"reason": "name_conflict", "name": req.name},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": _CODE_NAME_CONFLICT, "detail": _MSG_NAME_CONFLICT},
        )
    assert workspace is not None
    return WorkspaceResponse.model_validate(workspace)


class _WorkspaceNameConflictError(Exception):
    """Internal signal that the case-insensitive live-name check lost a race."""


@router.get("/{workspace_id}")
@handle_db_errors("workspaces.get")
async def get_workspace_endpoint(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential("workspace.list"),
    _: TenantPrincipal = require_team_membership_or_admin_any_credential(resolve_workspace_team_scope),
) -> WorkspaceResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        workspace = await get_workspace(session, workspace_id, org_id=principal.organisation_id)
        if workspace is not None and not await workspace_is_open(
            session,
            workspace,
            account_id=principal.account_id,
            org_role=principal.org_role,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": "workspace_access_denied", "detail": "Workspace is not open to this caller"},
            )
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_WORKSPACE_NOT_FOUND)
    return WorkspaceResponse.model_validate(workspace)


@router.patch(
    "/{workspace_id}",
    dependencies=[Depends(audited("workspace_updated", "workspace", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("workspaces.update")
async def update_workspace_endpoint(
    workspace_id: uuid.UUID,
    req: WorkspaceUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("workspace.update"),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_workspace_team_scope),
) -> WorkspaceResponse:
    updates = req.model_dump(exclude_unset=True)
    if updates.get("visibility") not in (None, "org"):
        await _audit_denial(
            session,
            principal,
            event_type="workspace.update_denied",
            workspace_id=workspace_id,
            payload={"reason": "team_private_unavailable"},
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": _CODE_TEAM_PRIVATE, "detail": _MSG_TEAM_PRIVATE_UNAVAILABLE},
        )
    name_conflict = False
    workspace: Workspace | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            workspace = await get_workspace(session, workspace_id, org_id=principal.organisation_id)
            if workspace is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_WORKSPACE_NOT_FOUND)
            if "owner_team_id" in updates:
                await validate_owner_team_for_create(session, principal, updates["owner_team_id"])
            if "name" in updates and await workspace_name_taken(
                session,
                org_id=principal.organisation_id,
                name=updates["name"],
                exclude_id=workspace_id,
            ):
                name_conflict = True
                raise _WorkspaceNameConflictError
            await update_workspace_loaded(session, workspace, updates)
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="workspace.updated",
                actor_user_id=principal.account_id,
                resource_type="workspace",
                resource_id=workspace.id,
                payload_json={"name": workspace.name, "fields": sorted(updates.keys())},
            )
    except _WorkspaceNameConflictError:
        name_conflict = True
    except IntegrityError as exc:
        if "uq_workspaces_org_name" not in str(getattr(exc, "orig", exc)).lower():
            raise
        name_conflict = True
    if name_conflict:
        await _audit_denial(
            session,
            principal,
            event_type="workspace.update_denied",
            workspace_id=workspace_id,
            payload={"reason": "name_conflict"},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": _CODE_NAME_CONFLICT, "detail": _MSG_NAME_CONFLICT},
        )
    assert workspace is not None
    return WorkspaceResponse.model_validate(workspace)


@router.delete(
    "/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("workspace_deleted", "workspace", principal_dep=get_current_tenant_user, fail_closed=True))],
)
@handle_db_errors("workspaces.delete")
async def delete_workspace_endpoint(
    workspace_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("workspace.delete"),
    _: TenantPrincipal = require_team_membership_or_admin(resolve_workspace_team_scope),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            workspace = await get_workspace(session, workspace_id, org_id=principal.organisation_id)
            if workspace is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_WORKSPACE_NOT_FOUND)
            await soft_delete_workspace(session, workspace)
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="workspace.deleted",
                actor_user_id=principal.account_id,
                resource_type="workspace",
                resource_id=workspace.id,
                payload_json={"name": workspace.name},
            )
    except WorkspaceHasPipelinesError as exc:
        await _audit_denial(
            session,
            principal,
            event_type="workspace.delete_denied",
            workspace_id=workspace_id,
            payload={"reason": "referenced_by_pipelines", "pipeline_count": exc.pipeline_count},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": _CODE_HAS_PIPELINES,
                "pipeline_count": exc.pipeline_count,
                "detail": f"Workspace cannot be deleted while {exc.pipeline_count} pipeline(s) reference it",
            },
        ) from None
