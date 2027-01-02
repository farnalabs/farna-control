"""Snippet library REST API."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.pagination_params import invalid_cursor_http_exception
from farna.api.routes._agent_api_errors import handle_agent_errors
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import SNIPPET_LIST_PERMISSION, SNIPPET_MANAGE_PERMISSION
from farna.core.agent_snippet_service import (
    create_snippet_service,
    create_snippet_version_service,
    delete_snippet_service,
    get_snippet_or_404,
    set_snippet_tags_service,
    update_snippet_service,
)
from farna.core.audit_coverage import audited
from farna.core.secret_use import actor_from_principal
from farna.db.crud.snippet import (
    get_snippet_version,
    get_snippet_version_by_id,
    latest_versions_for_snippets,
    list_snippet_versions,
    list_snippets,
)
from farna.db.crud.tag import tags_for_snippet, tags_for_snippets
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.models.snippet import Snippet, SnippetVersion
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/snippets", tags=["snippets"])


class SnippetVersionResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    snippet_id: uuid.UUID
    version_no: int
    body: str
    body_sha256: str
    config_json: dict[str, Any]
    created_by: uuid.UUID | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class SnippetResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    folder_id: uuid.UUID | None = None
    name: str
    slug: str
    kind: str
    visibility: str = "org"
    owner_team_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    tags: list[str] = Field(default_factory=list)
    latest_version: SnippetVersionResponse | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class SnippetListResponse(BaseModel):
    items: list[SnippetResponse]
    total: int
    next_cursor: str | None = None
    has_more: bool = False


class SnippetVersionListResponse(BaseModel):
    items: list[SnippetVersionResponse]
    total: int
    next_cursor: str | None = None
    has_more: bool = False


class SnippetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=255)
    workspace_id: uuid.UUID | None = None
    kind: Literal["role", "guidance"]
    folder_id: uuid.UUID | None = None
    body: str | None = None
    config_json: dict[str, Any] | None = None
    tags: list[str] | None = None


class SnippetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    folder_id: uuid.UUID | None = None


class SnippetVersionCreate(BaseModel):
    body: str
    config_json: dict[str, Any] | None = None


class SnippetTagsRequest(BaseModel):
    tags: list[str] = Field(default_factory=list)


class SnippetTagsResponse(BaseModel):
    snippet_id: uuid.UUID
    tags: list[str]


def _snippet_response(
    snippet: Snippet,
    *,
    tags: list[str],
    latest: SnippetVersion | None,
) -> SnippetResponse:
    return SnippetResponse(
        id=snippet.id,
        organisation_id=snippet.organisation_id,
        folder_id=snippet.folder_id,
        name=snippet.name,
        slug=snippet.slug,
        kind=snippet.kind,
        visibility=snippet.visibility,
        owner_team_id=snippet.owner_team_id,
        workspace_id=snippet.workspace_id,
        tags=tags,
        latest_version=SnippetVersionResponse.model_validate(latest) if latest is not None else None,
        created_at=snippet.created_at,
        updated_at=snippet.updated_at,
    )


async def _single_snippet_response(session: AsyncSession, snippet: Snippet, *, org_id: uuid.UUID) -> SnippetResponse:
    tag_rows = await tags_for_snippet(session, org_id=org_id, snippet_id=snippet.id)
    latest = await latest_versions_for_snippets(session, org_id=org_id, snippet_ids=[snippet.id])
    return _snippet_response(
        snippet,
        tags=[tag.name for tag in tag_rows],
        latest=latest.get(snippet.id),
    )


@router.get("")
@handle_db_errors("snippets.list")
@handle_agent_errors
async def list_snippets_endpoint(
    folder_id: uuid.UUID | None = Query(default=None),
    tag: str | None = Query(default=None, max_length=255),
    search: str | None = Query(default=None, max_length=100),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> SnippetListResponse:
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
        try:
            page = await list_snippets(
                session,
                org_id=principal.organisation_id,
                folder_id=folder_id,
                tag_name=tag,
                search=search,
                cursor=cursor,
                limit=limit,
                workspace_id=workspace_id,
            )
        except ValueError as exc:
            mapped_cursor_error = invalid_cursor_http_exception(exc, cursor_supplied=cursor is not None)
            if mapped_cursor_error is None:
                raise
            raise mapped_cursor_error from None
        ids = [item.id for item in page.items]
        tags = await tags_for_snippets(session, org_id=principal.organisation_id, snippet_ids=ids)
        latest = await latest_versions_for_snippets(session, org_id=principal.organisation_id, snippet_ids=ids)
    return SnippetListResponse(
        items=[_snippet_response(item, tags=tags.get(item.id, []), latest=latest.get(item.id)) for item in page.items],
        total=page.total,
        next_cursor=page.next_cursor,
        has_more=bool(page.has_more),
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("api_access_post", "snippet", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippets.create")
@handle_agent_errors
async def create_snippet_endpoint(
    req: SnippetCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetResponse:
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
        snippet, version, tags = await create_snippet_service(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace_id,
            account_id=principal.account_id,
            name=req.name,
            slug=req.slug,
            kind=req.kind,
            folder_id=req.folder_id,
            body=req.body,
            config_json=req.config_json,
            tags=req.tags,
            secret_use_actor=actor_from_principal(principal),
        )
        await session.refresh(snippet)
        if version is not None:
            await session.refresh(version)
        return _snippet_response(
            snippet,
            tags=[tag.name for tag in tags],
            latest=version,
        )


@router.get("/{snippet_id}")
@handle_db_errors("snippets.get")
@handle_agent_errors
async def get_snippet_endpoint(
    snippet_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> SnippetResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        snippet = await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        return await _single_snippet_response(session, snippet, org_id=principal.organisation_id)


@router.patch(
    "/{snippet_id}",
    dependencies=[Depends(audited("api_access_patch", "snippet", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippets.update")
@handle_agent_errors
async def update_snippet_endpoint(
    snippet_id: uuid.UUID,
    req: SnippetUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetResponse:
    updates = req.model_dump(exclude_unset=True)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        snippet = await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        updated = await update_snippet_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            snippet=snippet,
            updates=updates,
        )
        await session.refresh(updated)
        return await _single_snippet_response(session, updated, org_id=principal.organisation_id)


@router.delete(
    "/{snippet_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("api_access_delete", "snippet", principal_dep=get_current_tenant_user_or_api_key, fail_closed=True))],
)
@handle_db_errors("snippets.delete")
@handle_agent_errors
async def delete_snippet_endpoint(
    snippet_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> None:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        snippet = await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        await delete_snippet_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            snippet=snippet,
        )


@router.get("/{snippet_id}/versions")
@handle_db_errors("snippets.list_versions")
@handle_agent_errors
async def list_snippet_versions_endpoint(
    snippet_id: uuid.UUID,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> SnippetVersionListResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        try:
            page = await list_snippet_versions(
                session,
                org_id=principal.organisation_id,
                snippet_id=snippet_id,
                cursor=cursor,
                limit=limit,
            )
        except ValueError as exc:
            mapped_cursor_error = invalid_cursor_http_exception(exc, cursor_supplied=cursor is not None)
            if mapped_cursor_error is None:
                raise
            raise mapped_cursor_error from None
    return SnippetVersionListResponse(
        items=[SnippetVersionResponse.model_validate(item) for item in page.items],
        total=page.total,
        next_cursor=page.next_cursor,
        has_more=bool(page.has_more),
    )


@router.post(
    "/{snippet_id}/versions",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("api_access_post", "snippet_version", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippets.create_version")
@handle_agent_errors
async def create_snippet_version_endpoint(
    snippet_id: uuid.UUID,
    req: SnippetVersionCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetVersionResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        snippet = await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        version = await create_snippet_version_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            snippet=snippet,
            body=req.body,
            config_json=req.config_json,
            secret_use_actor=actor_from_principal(principal),
        )
        await session.refresh(version)
        return SnippetVersionResponse.model_validate(version)


@router.get("/{snippet_id}/versions/{version}")
@handle_db_errors("snippets.get_version")
@handle_agent_errors
async def get_snippet_version_endpoint(
    snippet_id: uuid.UUID,
    version: str,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> SnippetVersionResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        row = await _lookup_version(session, snippet_id=snippet_id, version=version, org_id=principal.organisation_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snippet version not found")
        return SnippetVersionResponse.model_validate(row)


async def _lookup_version(
    session: AsyncSession,
    *,
    snippet_id: uuid.UUID,
    version: str,
    org_id: uuid.UUID,
) -> SnippetVersion | None:
    if version.isdigit():
        return await get_snippet_version(session, snippet_id, int(version), org_id=org_id)
    try:
        version_id = uuid.UUID(version)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="version must be a number or UUID") from None
    row = await get_snippet_version_by_id(session, version_id, org_id=org_id)
    if row is None or row.snippet_id != snippet_id:
        return None
    return row


@router.put(
    "/{snippet_id}/tags",
    dependencies=[Depends(audited("api_access_put", "snippet", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("snippets.set_tags")
@handle_agent_errors
async def set_snippet_tags_endpoint(
    snippet_id: uuid.UUID,
    req: SnippetTagsRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> SnippetTagsResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        snippet = await get_snippet_or_404(session, snippet_id, org_id=principal.organisation_id)
        tags = await set_snippet_tags_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            snippet=snippet,
            names=list(req.tags),
        )
        return SnippetTagsResponse(snippet_id=snippet_id, tags=[tag.name for tag in tags])
