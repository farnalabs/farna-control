"""Snippet folder REST API."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.routes._agent_api_errors import handle_agent_errors
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import SNIPPET_LIST_PERMISSION, SNIPPET_MANAGE_PERMISSION
from farna.core.agent_snippet_service import create_folder_service, delete_folder_service, update_folder_service
from farna.core.audit_coverage import audited
from farna.db.crud.agent_errors import AgentNotFoundError
from farna.db.crud.snippet_folder import get_snippet_folder, list_snippet_folders
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/snippet-folders", tags=["snippet-folders"])


class SnippetFolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None


class SnippetFolderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    parent_id: uuid.UUID | None = None


class SnippetFolderResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


@router.get("")
@handle_db_errors("snippet_folders.list")
async def list_snippet_folders_endpoint(
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> list[SnippetFolderResponse]:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        if workspace_id is not None:
            await require_workspace_open(
                session,
                workspace_id=workspace_id,
                org_id=principal.organisation_id,
                account_id=principal.account_id,
                org_role=principal.org_role,
            )
        folders = await list_snippet_folders(session, org_id=principal.organisation_id, workspace_id=workspace_id)
    return [SnippetFolderResponse.model_validate(folder) for folder in folders]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("api_access_post", "snippet_folder", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippet_folders.create")
@handle_agent_errors
async def create_snippet_folder_endpoint(
    req: SnippetFolderCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetFolderResponse:
    workspace_id = require_workspace_id(req.workspace_id)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await require_workspace_open(
            session,
            workspace_id=workspace_id,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            org_role=principal.org_role,
        )
        folder = await create_folder_service(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace_id,
            account_id=principal.account_id,
            name=req.name,
            parent_id=req.parent_id,
        )
        await session.refresh(folder)
        return SnippetFolderResponse.model_validate(folder)


@router.get("/{folder_id}")
@handle_db_errors("snippet_folders.get")
@handle_agent_errors
async def get_snippet_folder_endpoint(
    folder_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> SnippetFolderResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        folder = await get_snippet_folder(session, folder_id, org_id=principal.organisation_id)
        if folder is None:
            raise AgentNotFoundError("Snippet folder not found")
        return SnippetFolderResponse.model_validate(folder)


@router.patch(
    "/{folder_id}",
    dependencies=[Depends(audited("api_access_patch", "snippet_folder", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippet_folders.update")
@handle_agent_errors
async def update_snippet_folder_endpoint(
    folder_id: uuid.UUID,
    req: SnippetFolderUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetFolderResponse:
    updates = req.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="No fields to update")
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        folder = await update_folder_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            folder_id=folder_id,
            updates=updates,
        )
        await session.refresh(folder)
        return SnippetFolderResponse.model_validate(folder)


@router.delete(
    "/{folder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("api_access_delete", "snippet_folder", principal_dep=get_current_tenant_user_or_api_key, fail_closed=True))],
)
@handle_db_errors("snippet_folders.delete")
@handle_agent_errors
async def delete_snippet_folder_endpoint(
    folder_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> None:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await delete_folder_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            folder_id=folder_id,
        )
