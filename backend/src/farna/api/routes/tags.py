"""Snippet tag REST API."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.api.routes._agent_api_errors import handle_agent_errors
from farna.auth.dependencies import apply_principal_credential_scope, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import SNIPPET_LIST_PERMISSION, SNIPPET_MANAGE_PERMISSION
from farna.core.agent_snippet_service import create_tag_service, delete_tag_service
from farna.core.audit_coverage import audited
from farna.db.crud.tag import list_tags
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/tags", tags=["tags"])


class TagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class TagResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


@router.get("")
@handle_db_errors("tags.list")
async def list_tags_endpoint(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_LIST_PERMISSION),
) -> list[TagResponse]:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        tags = await list_tags(session, org_id=principal.organisation_id)
    return [TagResponse.model_validate(tag) for tag in tags]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("api_access_post", "tag", principal_dep=get_current_tenant_user_or_api_key))],
)
@handle_db_errors("tags.create")
@handle_agent_errors
async def create_tag_endpoint(
    req: TagCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> TagResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        tag = await create_tag_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            name=req.name,
        )
        await session.refresh(tag)
        return TagResponse.model_validate(tag)


@router.delete(
    "/{tag_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("api_access_delete", "tag", principal_dep=get_current_tenant_user_or_api_key, fail_closed=True))],
)
@handle_db_errors("tags.delete")
@handle_agent_errors
async def delete_tag_endpoint(
    tag_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(SNIPPET_MANAGE_PERMISSION),
) -> None:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        await delete_tag_service(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            tag_id=tag_id,
        )
