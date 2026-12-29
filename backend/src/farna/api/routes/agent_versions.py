"""Farna Agents version REST API: drafts, publish, archive, preview and export."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.pagination_params import invalid_cursor_http_exception
from farna.api.routes._agent_api_errors import handle_agent_errors
from farna.auth.dependencies import apply_principal_credential_scope, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.core.agent_version_service import (
    archive_agent_version_service,
    create_draft_version_service,
    export_agent_version_service,
    mask_resolution_json,
    mask_version_artifacts,
    preview_agent_version_service,
    publish_agent_version_service,
    update_draft_version_service,
)
from farna.core.audit_coverage import audited
from farna.core.secret_use import actor_from_principal
from farna.db.crud.agent_errors import AgentNotFoundError
from farna.db.crud.agent_version import (
    AgentVersionChildren,
    agent_names_by_id,
    children_for_version,
    children_for_versions,
    get_agent_version,
    list_agent_versions,
)
from farna.db.crud.agent_version import require_agent as _require_agent
from farna.db.models.agent_version import AGENT_VERSION_STATUSES, AgentVersion
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])

_PERMISSION_LIST = "agent.list"
_PERMISSION_UPDATE = "agent.update"
_PERMISSION_PUBLISH = "agent.publish"
_PERMISSION_EXPORT = "agent.export"


class AgentVersionSnippetSpec(BaseModel):
    mode: Literal["include", "override", "append", "remove"]
    target_key: str = Field(min_length=1, max_length=255)
    snippet_version_id: uuid.UUID | None = None
    ordinal: int = Field(default=0, ge=0)


class AgentVersionFileSpec(BaseModel):
    path: str = Field(min_length=1)
    mode: Literal["include", "override", "remove"] = "include"
    content: str | None = None
    sha256: str | None = None


class AgentVersionMcpServerSpec(BaseModel):
    mcp_server_id: uuid.UUID
    mode: Literal["include", "override", "repin", "remove"] = "include"
    tools_hash: str | None = None
    allowed_tools: list[str] | None = None


class AgentVersionSecretRefSpec(BaseModel):
    env_var: str = Field(min_length=1, max_length=255)
    mode: Literal["include", "override", "remove"] = "include"
    secret_key: str | None = None
    purpose: str | None = Field(default=None, max_length=255)


class AgentVersionCreate(BaseModel):
    model_config = {"extra": "forbid"}

    kind: str | None = None
    parent_version_id: uuid.UUID | None = None
    harness: str | None = None
    model_class: str | None = None
    model_backend_id: uuid.UUID | None = None
    prompt_template: str | None = None
    agent_commands: list[str] | None = None
    token_budget: int | None = Field(default=None, ge=1)
    parameter_schema_id: uuid.UUID | None = None
    input_schema_id: uuid.UUID | None = None
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID | None = None
    output_schema_version: str | None = None
    schema_profile: str | None = None
    required_environment_capabilities: list[str] = Field(default_factory=list)
    permissions_json: dict[str, Any] = Field(default_factory=dict)
    snippets: list[AgentVersionSnippetSpec] = Field(default_factory=list)
    files: list[AgentVersionFileSpec] = Field(default_factory=list)
    mcp_servers: list[AgentVersionMcpServerSpec] = Field(default_factory=list)
    secret_refs: list[AgentVersionSecretRefSpec] = Field(default_factory=list)


class AgentVersionUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    parent_version_id: uuid.UUID | None = None
    harness: str | None = None
    model_class: str | None = None
    model_backend_id: uuid.UUID | None = None
    prompt_template: str | None = None
    agent_commands: list[str] | None = None
    token_budget: int | None = Field(default=None, ge=1)
    parameter_schema_id: uuid.UUID | None = None
    input_schema_id: uuid.UUID | None = None
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID | None = None
    output_schema_version: str | None = None
    schema_profile: str | None = None
    required_environment_capabilities: list[str] | None = None
    permissions_json: dict[str, Any] | None = None
    snippets: list[AgentVersionSnippetSpec] | None = None
    files: list[AgentVersionFileSpec] | None = None
    mcp_servers: list[AgentVersionMcpServerSpec] | None = None
    secret_refs: list[AgentVersionSecretRefSpec] | None = None


class AgentVersionSnippetResponse(BaseModel):
    snippet_version_id: uuid.UUID
    mode: str
    target_key: str
    ordinal: int


class AgentVersionFileResponse(BaseModel):
    path: str
    mode: str = "include"
    content: str | None = None
    sha256: str | None = None


class AgentVersionMcpServerResponse(BaseModel):
    mcp_server_id: uuid.UUID
    mode: str = "include"
    tools_hash: str | None = None
    allowed_tools: list[str] | None = None


class AgentVersionSecretRefResponse(BaseModel):
    env_var: str
    mode: str = "include"
    secret_key: str | None = None
    purpose: str | None = None


class AgentVersionResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    agent_id: uuid.UUID
    version_no: int
    status: str
    kind: str
    parent_version_id: uuid.UUID | None = None
    parent_version_no: int | None = None
    parent_agent_id: uuid.UUID | None = None
    parent_agent_name: str | None = None
    harness: str | None = None
    model_class: str | None = None
    model_backend_id: uuid.UUID | None = None
    prompt_template: str | None = None
    agent_commands: list[str] | None = None
    token_budget: int | None = None
    parameter_schema_id: uuid.UUID | None = None
    input_schema_id: uuid.UUID | None = None
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID | None = None
    output_schema_version: str | None = None
    schema_profile: str | None = None
    required_environment_capabilities: list[str] = Field(default_factory=list)
    permissions_json: dict[str, Any] = Field(default_factory=dict)
    resolved_json: dict[str, Any] | None = None
    resolved_digest: str | None = None
    bundle_digest: str | None = None
    source: str = "authored"
    created_by: uuid.UUID | None = None
    published_by: uuid.UUID | None = None
    published_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    snippets: list[AgentVersionSnippetResponse] = Field(default_factory=list)
    files: list[AgentVersionFileResponse] = Field(default_factory=list)
    mcp_servers: list[AgentVersionMcpServerResponse] = Field(default_factory=list)
    secret_refs: list[AgentVersionSecretRefResponse] = Field(default_factory=list)


class AgentVersionListResponse(BaseModel):
    items: list[AgentVersionResponse]
    total: int
    next_cursor: str | None = None
    has_more: bool = False


class AgentVersionPreviewResponse(BaseModel):
    resolved_json: dict[str, Any]
    resolved_digest: str
    bundle_digest: str
    provenance: dict[str, Any]


class AgentExportFile(BaseModel):
    path: str
    content: str


class AgentExportSnippet(BaseModel):
    id: uuid.UUID
    slug: str
    kind: str
    version: int
    body: str
    body_sha256: str
    config_json: dict[str, Any]


class AgentExportProvenanceVersion(BaseModel):
    id: uuid.UUID
    version: int


class AgentExportProvenanceSnippet(BaseModel):
    id: uuid.UUID
    version: int


class AgentExportProvenance(BaseModel):
    source: str
    agent_version: AgentExportProvenanceVersion
    snippets: list[AgentExportProvenanceSnippet]


class AgentExportResponse(BaseModel):
    agent_id: uuid.UUID
    agent_version_id: uuid.UUID
    version_no: int
    format: str
    bundle_digest: str
    files: list[AgentExportFile]
    provenance: AgentExportProvenance
    snippets: list[AgentExportSnippet]


async def _parent_version_metadata(
    session: AsyncSession,
    versions: list[AgentVersion],
    *,
    org_id: uuid.UUID,
) -> dict[uuid.UUID, tuple[int, uuid.UUID]]:
    parent_ids = {version.parent_version_id for version in versions if version.parent_version_id is not None}
    if not parent_ids:
        return {}
    rows = (
        await session.execute(
            select(AgentVersion.id, AgentVersion.version_no, AgentVersion.agent_id).where(
                AgentVersion.organisation_id == org_id,
                AgentVersion.id.in_(parent_ids),
            )
        )
    ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


async def _parent_agent_names(
    session: AsyncSession,
    metadata: dict[uuid.UUID, tuple[int, uuid.UUID]],
    *,
    org_id: uuid.UUID,
) -> dict[uuid.UUID, str]:
    agent_ids = {parent_agent_id for _, parent_agent_id in metadata.values()}
    if not agent_ids:
        return {}
    return await agent_names_by_id(session, org_id=org_id, agent_ids=agent_ids)


async def _version_response(
    session: AsyncSession,
    version: AgentVersion,
    children: AgentVersionChildren,
    *,
    org_id: uuid.UUID,
) -> AgentVersionResponse:
    metadata = await _parent_version_metadata(session, [version], org_id=org_id)
    parent_meta = metadata.get(version.parent_version_id) if version.parent_version_id is not None else None
    parent_agent_id = parent_meta[1] if parent_meta is not None else None
    names = await _parent_agent_names(session, metadata, org_id=org_id)
    return _build_version_response(
        version,
        children,
        parent_version_no=parent_meta[0] if parent_meta is not None else None,
        parent_agent_id=parent_agent_id,
        parent_agent_name=names.get(parent_agent_id) if parent_agent_id is not None else None,
    )


def _build_version_response(
    version: AgentVersion,
    children: AgentVersionChildren,
    *,
    parent_version_no: int | None,
    parent_agent_id: uuid.UUID | None = None,
    parent_agent_name: str | None = None,
) -> AgentVersionResponse:
    resolved, secret_rows = mask_version_artifacts(version, children)
    return AgentVersionResponse(
        id=version.id,
        organisation_id=version.organisation_id,
        agent_id=version.agent_id,
        version_no=version.version_no,
        status=version.status,
        kind=version.kind,
        parent_version_id=version.parent_version_id,
        parent_version_no=parent_version_no,
        parent_agent_id=parent_agent_id,
        parent_agent_name=parent_agent_name,
        harness=version.harness,
        model_class=version.model_class,
        model_backend_id=version.model_backend_id,
        prompt_template=version.prompt_template,
        agent_commands=version.agent_commands,
        token_budget=version.token_budget,
        parameter_schema_id=version.parameter_schema_id,
        input_schema_id=version.input_schema_id,
        input_schema_version=version.input_schema_version,
        output_schema_id=version.output_schema_id,
        output_schema_version=version.output_schema_version,
        schema_profile=version.schema_profile,
        required_environment_capabilities=list(version.required_environment_capabilities or []),
        permissions_json=dict(version.permissions_json or {}),
        resolved_json=resolved,
        resolved_digest=version.resolved_digest,
        bundle_digest=version.bundle_digest,
        source=version.source,
        created_by=version.created_by,
        published_by=version.published_by,
        published_at=version.published_at,
        created_at=version.created_at,
        updated_at=version.updated_at,
        snippets=[
            AgentVersionSnippetResponse(
                snippet_version_id=row.snippet_version_id,
                mode=row.mode,
                target_key=row.target_key,
                ordinal=row.ordinal,
            )
            for row in children.snippets
        ],
        files=[AgentVersionFileResponse(path=row.path, mode=row.mode or "include", content=row.content, sha256=row.sha256) for row in children.files],
        mcp_servers=[
            AgentVersionMcpServerResponse(
                mcp_server_id=row.mcp_server_id,
                mode=row.mode or "include",
                tools_hash=row.tools_hash,
                allowed_tools=list(row.allowed_tools_json) if row.allowed_tools_json is not None else None,
            )
            for row in children.mcp_servers
        ],
        secret_refs=[AgentVersionSecretRefResponse(**row) for row in secret_rows],
    )


@router.get("/{agent_id}/versions")
@handle_db_errors("agents.list_versions")
@handle_agent_errors
async def list_agent_versions_endpoint(
    agent_id: uuid.UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_LIST),
) -> AgentVersionListResponse:
    if status_filter is not None and status_filter not in AGENT_VERSION_STATUSES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid version status filter")
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        await _require_agent(session, agent_id, org_id=principal.organisation_id)
        try:
            page = await list_agent_versions(
                session,
                org_id=principal.organisation_id,
                agent_id=agent_id,
                status=status_filter,
                cursor=cursor,
                limit=limit,
            )
        except ValueError as exc:
            mapped_cursor_error = invalid_cursor_http_exception(exc, cursor_supplied=cursor is not None)
            if mapped_cursor_error is None:
                raise
            raise mapped_cursor_error from None
        children = await children_for_versions(
            session,
            org_id=principal.organisation_id,
            version_ids=[item.id for item in page.items],
        )
        parent_metadata = await _parent_version_metadata(session, list(page.items), org_id=principal.organisation_id)
        parent_names = await _parent_agent_names(session, parent_metadata, org_id=principal.organisation_id)
    return AgentVersionListResponse(
        items=[
            _build_version_response(
                item,
                children[item.id],
                parent_version_no=parent_metadata[item.parent_version_id][0] if item.parent_version_id in parent_metadata else None,
                parent_agent_id=parent_metadata[item.parent_version_id][1] if item.parent_version_id in parent_metadata else None,
                parent_agent_name=parent_names.get(parent_metadata[item.parent_version_id][1]) if item.parent_version_id in parent_metadata else None,
            )
            for item in page.items
        ],
        total=page.total,
        next_cursor=page.next_cursor,
        has_more=bool(page.has_more),
    )


@router.post(
    "/{agent_id}/versions",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("api_access_post", "agent_version", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("agents.create_version")
@handle_agent_errors
async def create_agent_version_endpoint(
    agent_id: uuid.UUID,
    req: AgentVersionCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_UPDATE),
) -> AgentVersionResponse:
    payload = req.model_dump(exclude_unset=True)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        version, children = await create_draft_version_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            agent_id=agent_id,
            payload=payload,
            secret_use_actor=actor_from_principal(principal),
        )
        await session.refresh(version)
        return await _version_response(session, version, children, org_id=principal.organisation_id)


@router.get("/{agent_id}/versions/{version_id}")
@handle_db_errors("agents.get_version")
@handle_agent_errors
async def get_agent_version_endpoint(
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_LIST),
) -> AgentVersionResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        version = await get_agent_version(session, version_id, org_id=principal.organisation_id)
        if version is None or version.agent_id != agent_id:
            raise AgentNotFoundError("Agent version not found")
        children = await children_for_version(session, org_id=principal.organisation_id, version_id=version.id)
        return await _version_response(session, version, children, org_id=principal.organisation_id)


@router.patch(
    "/{agent_id}/versions/{version_id}",
    dependencies=[Depends(audited("api_access_patch", "agent_version", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("agents.update_version")
@handle_agent_errors
async def update_agent_version_endpoint(
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    req: AgentVersionUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_UPDATE),
) -> AgentVersionResponse:
    payload = req.model_dump(exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="No fields to update")
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        version, children = await update_draft_version_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            agent_id=agent_id,
            version_id=version_id,
            payload=payload,
            secret_use_actor=actor_from_principal(principal),
        )
        await session.refresh(version)
        return await _version_response(session, version, children, org_id=principal.organisation_id)


@router.post(
    "/{agent_id}/versions/{version_id}/publish",
    dependencies=[Depends(audited("api_access_post", "agent_version", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("agents.publish_version")
@handle_agent_errors
async def publish_agent_version_endpoint(
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_PUBLISH),
) -> AgentVersionResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        version = await publish_agent_version_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            agent_id=agent_id,
            version_id=version_id,
            secret_use_actor=actor_from_principal(principal),
        )
        children = await children_for_version(session, org_id=principal.organisation_id, version_id=version.id)
        await session.refresh(version)
        return await _version_response(session, version, children, org_id=principal.organisation_id)


@router.post(
    "/{agent_id}/versions/{version_id}/archive",
    dependencies=[Depends(audited("api_access_post", "agent_version", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("agents.archive_version")
@handle_agent_errors
async def archive_agent_version_endpoint(
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_PUBLISH),
) -> AgentVersionResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        version = await archive_agent_version_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            agent_id=agent_id,
            version_id=version_id,
        )
        children = await children_for_version(session, org_id=principal.organisation_id, version_id=version.id)
        await session.refresh(version)
        return await _version_response(session, version, children, org_id=principal.organisation_id)


@router.get("/{agent_id}/versions/{version_id}/preview")
@handle_db_errors("agents.preview_version")
@handle_agent_errors
async def preview_agent_version_endpoint(
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_LIST),
) -> AgentVersionPreviewResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        resolution = await preview_agent_version_service(
            session,
            org_id=principal.organisation_id,
            agent_id=agent_id,
            version_id=version_id,
        )
    return AgentVersionPreviewResponse(
        resolved_json=mask_resolution_json(resolution.resolved_json),
        resolved_digest=resolution.resolved_digest,
        bundle_digest=resolution.bundle_digest,
        provenance=dict(resolution.provenance),
    )


@router.get("/{agent_id}/export")
@handle_db_errors("agents.export_version")
@handle_agent_errors
async def export_agent_version_endpoint(
    agent_id: uuid.UUID,
    version: str | None = Query(default=None),
    export_format: str = Query(default="farna", alias="format"),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERMISSION_EXPORT),
) -> AgentExportResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        result = await export_agent_version_service(
            session,
            org_id=principal.organisation_id,
            agent_id=agent_id,
            version_ref=version,
            export_format=export_format,
            account_id=principal.account_id,
            actor_role=principal.org_role,
        )
    return AgentExportResponse.model_validate(result)
