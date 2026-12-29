"""Admin management of SCIM OAuth client credentials.

GET    /api/v1/admin/scim/clients              — Connection details and clients
POST   /api/v1/admin/scim/clients              — Create a client (secret shown once)
POST   /api/v1/admin/scim/clients/{id}/rotate  — New secret, old tokens die
DELETE /api/v1/admin/scim/clients/{id}         — Revoke, tokens die

Org admins only, gated on the ``scim`` entitlement. A client belongs to the
organisation that created it, and only the organisation SCIM is configured to
provision (``FARNA_CONTROL_SCIM_DEFAULT_ORG_ID``) may mint one: SCIM writes
global account fields, so a second organisation must not gain a SCIM credential.
"""

import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    deny_break_glass_mint,
    get_db_session,
    require_feature,
    require_feature_any_credential,
    require_permission,
    require_permission_any_credential,
    require_system_permission,
)
from farna.auth.dependencies import get_current_tenant_user, set_rls_credential_scope_for_principal
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_oauth import RESOURCE_TYPE
from farna.core.audit_coverage import audited, bind_audit_resource
from farna.core.audit_logger import append_audit_event
from farna.core.runtime_config.key_bridge import get_public_url, override_or
from farna.db.crud.scim_oauth import (
    create_scim_client,
    get_accounts,
    has_minting_authority,
    list_scim_clients,
    minting_authorised,
    revoke_scim_client,
    rotate_scim_client,
)
from farna.db.models.account import Account
from farna.db.models.scim_oauth_client import ScimOAuthClient
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/scim", tags=["admin-scim"])

_PERMISSION = "scim_oauth_client.manage"
_EVENT_CREATED = "scim_oauth_client_created"
_EVENT_ROTATED = "scim_oauth_client_secret_rotated"
_EVENT_REVOKED = "scim_oauth_client_revoked"
_MSG_NOT_FOUND = "SCIM client not found"
_MSG_SCIM_DISABLED = "SCIM is not enabled on this install — set FARNA_CONTROL_SCIM_ENABLED"
_MSG_NOT_SYSTEM_ADMIN = "Only a system administrator who is an admin of this organisation can create or rotate SCIM clients"
_MSG_NOT_TARGET_ORG = "SCIM does not provision this organisation — set FARNA_CONTROL_SCIM_DEFAULT_ORG_ID to it"


class CreateScimClientRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value.strip()


class ScimClientItem(BaseModel):
    id: uuid.UUID
    client_id: str
    name: str
    created_at: datetime
    secret_rotated_at: datetime | None
    last_token_issued_at: datetime | None
    revoked_at: datetime | None
    #: Who minted the current secret. The client only works while they remain
    #: an active system administrator.
    minted_by_email: str | None
    minted_by_authorised: bool


class ScimClientSecretResponse(BaseModel):
    client: ScimClientItem
    client_secret: str


class ScimClientsResponse(BaseModel):
    scim_enabled: bool
    is_target_organisation: bool
    can_mint: bool
    token_endpoint: str
    scim_base_url: str
    clients: list[ScimClientItem]


def _item(client: ScimOAuthClient, minter: Account | None, authorised: set[uuid.UUID]) -> ScimClientItem:
    return ScimClientItem(
        id=client.id,
        client_id=client.client_id,
        name=client.name,
        created_at=client.created_at,
        secret_rotated_at=client.secret_rotated_at,
        last_token_issued_at=client.last_token_issued_at,
        revoked_at=client.revoked_at,
        minted_by_email=None if minter is None else minter.email,
        minted_by_authorised=client.account_id in authorised,
    )


async def _items(session: AsyncSession, org_id: uuid.UUID, clients: list[ScimOAuthClient]) -> list[ScimClientItem]:
    ids = {client.account_id for client in clients if client.account_id is not None}
    minters = await get_accounts(session, ids)
    authorised = await minting_authorised(session, org_id, ids)
    return [_item(client, None if client.account_id is None else minters.get(client.account_id), authorised) for client in clients]


async def _require_live_authority(session: AsyncSession, principal: TenantPrincipal) -> None:
    # The dependency trusts the token's claim; the account row is the truth.
    if not await has_minting_authority(session, principal.organisation_id, principal.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_MSG_NOT_SYSTEM_ADMIN)


def _is_target_org(settings: Settings, org_id: uuid.UUID) -> bool:
    configured = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    try:
        return uuid.UUID(configured) == org_id
    except ValueError:
        return False


def _require_mintable(settings: Settings, org_id: uuid.UUID) -> None:
    if not settings.scim_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_MSG_SCIM_DISABLED)
    if not _is_target_org(settings, org_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_MSG_NOT_TARGET_ORG)


async def _record_success(session: AsyncSession, request: Request, principal: TenantPrincipal, event_type: str, client: ScimOAuthClient) -> None:
    """Append the success event inside the mutation's transaction (fail closed)."""
    await append_audit_event(
        session,
        org_id=principal.organisation_id,
        event_type=event_type,
        actor_user_id=principal.account_id,
        resource_type=RESOURCE_TYPE,
        resource_id=client.id,
        payload_json={"http_method": request.method, "path": request.url.path, "outcome": "success", "client_id": client.client_id},
    )


@router.get("/clients", dependencies=[require_feature_any_credential("scim")])
@handle_db_errors("admin_scim_clients.list")
async def list_clients(
    principal: Annotated[TenantPrincipal, require_permission_any_credential(_PERMISSION)],
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ScimClientsResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_credential_scope_for_principal(session, principal)
        clients = await _items(session, principal.organisation_id, await list_scim_clients(session, principal.organisation_id))
        can_mint = principal.is_system_admin and await has_minting_authority(session, principal.organisation_id, principal.account_id)
    base = get_public_url(settings).rstrip("/")
    return ScimClientsResponse(
        scim_enabled=settings.scim_enabled,
        is_target_organisation=_is_target_org(settings, principal.organisation_id),
        can_mint=can_mint,
        token_endpoint=f"{base}/scim/oauth/token",
        scim_base_url=f"{base}/scim/v2",
        clients=clients,
    )


@router.post(
    "/clients",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        require_system_permission(_PERMISSION),
        Depends(deny_break_glass_mint),
        require_feature("scim"),
        Depends(
            audited("api_access_post", RESOURCE_TYPE, principal_dep=get_current_tenant_user, success_event_inline=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin_scim_clients.create")
async def create_client(
    req: CreateScimClientRequest,
    request: Request,
    principal: Annotated[TenantPrincipal, require_permission(_PERMISSION)],
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ScimClientSecretResponse:
    _require_mintable(settings, principal.organisation_id)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await _require_live_authority(session, principal)
        client, secret = await create_scim_client(session, org_id=principal.organisation_id, name=req.name, created_by=principal.account_id)
        bind_audit_resource(request, client.id)
        await _record_success(session, request, principal, _EVENT_CREATED, client)
        [item] = await _items(session, principal.organisation_id, [client])
    return ScimClientSecretResponse(client=item, client_secret=secret)


@router.post(
    "/clients/{client_row_id}/rotate",
    dependencies=[
        require_system_permission(_PERMISSION),
        Depends(deny_break_glass_mint),
        require_feature("scim"),
        Depends(
            audited("api_access_post", RESOURCE_TYPE, principal_dep=get_current_tenant_user, success_event_inline=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin_scim_clients.rotate")
async def rotate_client(
    client_row_id: uuid.UUID,
    request: Request,
    principal: Annotated[TenantPrincipal, require_permission(_PERMISSION)],
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ScimClientSecretResponse:
    bind_audit_resource(request, client_row_id)
    _require_mintable(settings, principal.organisation_id)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await _require_live_authority(session, principal)
        rotated = await rotate_scim_client(session, org_id=principal.organisation_id, row_id=client_row_id, rotated_by=principal.account_id)
        if rotated is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        client, secret = rotated
        await _record_success(session, request, principal, _EVENT_ROTATED, client)
        [item] = await _items(session, principal.organisation_id, [client])
    return ScimClientSecretResponse(client=item, client_secret=secret)


# Revocation only removes access, so it stays available whatever the SCIM
# switch or target organisation now says.
@router.delete(
    "/clients/{client_row_id}",
    dependencies=[
        Depends(deny_break_glass_mint),
        require_feature("scim"),
        Depends(
            audited("api_access_delete", RESOURCE_TYPE, principal_dep=get_current_tenant_user, success_event_inline=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin_scim_clients.revoke")
async def revoke_client(
    client_row_id: uuid.UUID,
    request: Request,
    principal: Annotated[TenantPrincipal, require_permission(_PERMISSION)],
    session: AsyncSession = Depends(get_db_session),
) -> ScimClientItem:
    bind_audit_resource(request, client_row_id)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        client = await revoke_scim_client(session, org_id=principal.organisation_id, row_id=client_row_id)
        if client is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_NOT_FOUND)
        await _record_success(session, request, principal, _EVENT_REVOKED, client)
        [item] = await _items(session, principal.organisation_id, [client])
        return item
