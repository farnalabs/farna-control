"""Admin API for report-only directory membership checks.

The stored credential is write-only: no response ever carries it. Nothing here
changes a team, a membership or an account.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    get_db_session,
    require_feature,
    require_feature_any_credential,
    require_permission,
    require_permission_any_credential,
)
from farna.auth.dependencies import get_current_tenant_user, set_rls_credential_scope_for_principal
from farna.auth.jwt import TenantPrincipal
from farna.auth.secret_storage import encrypt_stored_secret
from farna.core.audit_coverage import audited, bind_audit_details, bind_audit_resource
from farna.core.directory_check import runner
from farna.core.directory_check.base import MATCH_ID, PROVIDER_ENTRA, PROVIDER_OKTA
from farna.core.directory_check.entra import is_tenant_id
from farna.core.directory_check.okta import is_okta_domain
from farna.db.crud import directory_check as crud
from farna.db.models.directory_check import DirectoryCheckRun, DirectoryConnection
from farna.db.models.team import Team
from farna.db.rls import set_rls_org
from farna.settings import get_settings

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/directory-check", tags=["admin-directory-check"])

_CLIENT_ID_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,255}")
_GROUP_ID_PATTERN: Final[str] = r"^[A-Za-z0-9-]{1,100}$"
PERMISSION_READ: Final[str] = "directory_check.read"
PERMISSION_MANAGE: Final[str] = "directory_check.manage"


class DirectoryConnectionRequest(BaseModel):
    provider: Literal["okta", "entra"]
    domain: str | None = Field(default=None, max_length=253, description="Okta only: the organisation's Okta host name")
    tenant_id: str | None = Field(default=None, max_length=36, description="Entra only: the tenant id")
    client_id: str = Field(max_length=255)
    key_id: str | None = Field(default=None, max_length=255, description="Okta only: the key id (kid) of the public key")
    credential: SecretStr | None = Field(default=None, description="Okta private key (PEM) or Entra client secret. Omit to keep the stored one.")
    match_attribute: Literal["id", "mail_nickname"] = "id"


class DirectoryConnectionResponse(BaseModel):
    configured: bool
    provider: Literal["okta", "entra"] | None = None
    domain: str | None = None
    tenant_id: str | None = None
    client_id: str | None = None
    key_id: str | None = None
    match_attribute: Literal["id", "mail_nickname"] | None = None
    updated_at: datetime | None = None


class DirectoryGroupLinkItem(BaseModel):
    team_id: uuid.UUID
    group_id: str = Field(pattern=_GROUP_ID_PATTERN)


class DirectoryGroupLinksRequest(BaseModel):
    items: list[DirectoryGroupLinkItem] = Field(max_length=200)


class DirectoryGroupLinksResponse(BaseModel):
    items: list[DirectoryGroupLinkItem]


class DirectoryFinding(BaseModel):
    type: Literal[
        "scim_missing_from_group",
        "local_missing_from_group",
        "group_member_not_in_team",
        "group_member_without_account",
        "disabled_in_directory",
        "not_found_in_directory",
        "unmatched_user",
    ]
    team_id: uuid.UUID | None = None
    team_name: str | None = None
    account_id: uuid.UUID | None = None
    email: str | None = None
    display_name: str | None = None
    directory_user_id: str | None = None


class DirectoryCheckRunResponse(BaseModel):
    id: uuid.UUID
    status: Literal["running", "succeeded", "failed"]
    error_code: str | None
    started_at: datetime
    finished_at: datetime | None
    counts: dict[str, int]
    findings: list[DirectoryFinding]
    truncated: bool


class DirectoryCheckLatestResponse(BaseModel):
    run: DirectoryCheckRunResponse | None


def _connection_response(connection: DirectoryConnection | None) -> DirectoryConnectionResponse:
    if connection is None:
        return DirectoryConnectionResponse(configured=False)
    fields: dict[str, Any] = {name: getattr(connection, name) for name in ("provider", "domain", "tenant_id", "client_id", "key_id", "match_attribute", "updated_at")}
    return DirectoryConnectionResponse(configured=True, **fields)


def _run_response(run: DirectoryCheckRun) -> DirectoryCheckRunResponse:
    return DirectoryCheckRunResponse(
        id=run.id,
        status=run.status,
        error_code=run.error_code,
        started_at=run.started_at,
        finished_at=run.finished_at,
        counts=run.counts_json,
        findings=run.findings_json,
        truncated=run.truncated,
    )


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _is_rsa_private_key(pem: str) -> bool:
    try:
        return isinstance(load_pem_private_key(pem.encode(), password=None), RSAPrivateKey)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return False


def _normalised(req: DirectoryConnectionRequest) -> dict[str, str | None]:
    """Validate the provider-specific fields and drop the other provider's."""
    okta = req.provider == PROVIDER_OKTA
    domain = (req.domain or "").strip().lower() if okta else None
    tenant_id = None if okta else (req.tenant_id or "").strip().lower()
    if domain is not None and not is_okta_domain(domain):
        raise _unprocessable("Enter the Okta host name only, ending in .okta.com, .oktapreview.com or .okta-emea.com.")
    if tenant_id is not None and not is_tenant_id(tenant_id):
        raise _unprocessable("The tenant id must be a UUID.")
    if not _CLIENT_ID_RE.fullmatch(req.client_id):
        raise _unprocessable("The client id is not valid.")
    if okta and req.match_attribute != MATCH_ID:
        raise _unprocessable("Okta users can only be matched by id.")
    return {"provider": req.provider, "domain": domain, "tenant_id": tenant_id, "client_id": req.client_id}


def _new_credential(req: DirectoryConnectionRequest) -> str | None:
    credential = req.credential.get_secret_value().strip() if req.credential else ""
    if not credential:
        return None
    if len(credential) > 16_384:
        raise _unprocessable("The credential is too long.")
    if req.provider != PROVIDER_ENTRA and not _is_rsa_private_key(credential):
        raise _unprocessable("The Okta credential must be an unencrypted RSA private key in PEM format.")
    return credential


@router.get("/connection", dependencies=[require_feature_any_credential("scim")])
@handle_db_errors("admin.directory_check.get_connection")
async def get_directory_connection(
    current_user: Annotated[TenantPrincipal, require_permission_any_credential(PERMISSION_READ)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryConnectionResponse:
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        await set_rls_credential_scope_for_principal(session, current_user)
        return _connection_response(await crud.get_connection(session, current_user.organisation_id))


@router.put(
    "/connection",
    dependencies=[
        require_feature("scim"),
        Depends(
            audited(
                "directory_connection_saved",
                "directory_connection",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin.directory_check.save_connection")
async def save_directory_connection(
    req: DirectoryConnectionRequest,
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission(PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryConnectionResponse:
    org_id = current_user.organisation_id
    target = _normalised(req)
    credential = _new_credential(req)
    async with session.begin():
        await set_rls_org(session, org_id)
        connection = await crud.get_connection(session, org_id)
        changed = connection is None or any(getattr(connection, name) != value for name, value in target.items())
        # A stored credential is never sent to a different provider or application.
        if changed and credential is None:
            raise _unprocessable("Enter the credential again when the provider, address or client id changes.")
        if connection is None:
            connection = DirectoryConnection(organisation_id=org_id, credential_ciphertext=b"")
            session.add(connection)
        elif connection.provider != req.provider:
            # Group ids belong to one directory.
            await crud.delete_group_links(session, org_id)
        for name, value in target.items():
            setattr(connection, name, value)
        connection.key_id = (req.key_id or None) if req.provider == PROVIDER_OKTA else None
        connection.match_attribute = req.match_attribute
        if credential is not None:
            connection.credential_ciphertext = encrypt_stored_secret(credential, get_settings().fernet_key)
        await session.flush()
        await session.refresh(connection)
        response = _connection_response(connection)
        bind_audit_resource(request, connection.id)
    bind_audit_details(request, {"provider": req.provider, "credential_replaced": credential is not None})
    return response


@router.delete(
    "/connection",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        require_feature("scim"),
        Depends(
            audited(
                "directory_connection_deleted",
                "directory_connection",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin.directory_check.delete_connection")
async def delete_directory_connection(
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission(PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> None:
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        connection = await crud.get_connection(session, current_user.organisation_id)
        if connection is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No directory connection is configured")
        bind_audit_resource(request, connection.id)
        await crud.delete_connection(session, current_user.organisation_id)


@router.get("/group-links", dependencies=[require_feature_any_credential("scim")])
@handle_db_errors("admin.directory_check.list_group_links")
async def list_directory_group_links(
    current_user: Annotated[TenantPrincipal, require_permission_any_credential(PERMISSION_READ)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryGroupLinksResponse:
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        await set_rls_credential_scope_for_principal(session, current_user)
        links = await crud.list_group_links(session, current_user.organisation_id)
        return DirectoryGroupLinksResponse(items=[DirectoryGroupLinkItem(team_id=link.team_id, group_id=link.group_id) for link in links])


@router.put(
    "/group-links",
    dependencies=[
        require_feature("scim"),
        Depends(
            audited(
                "directory_group_links_saved",
                "directory_group_link",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin.directory_check.save_group_links")
async def save_directory_group_links(
    req: DirectoryGroupLinksRequest,
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission(PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryGroupLinksResponse:
    """Replace every team-to-group link with the ones given."""
    org_id = current_user.organisation_id
    links = list(dict.fromkeys((item.team_id, item.group_id) for item in req.items))
    team_ids = {team_id for team_id, _ in links}
    async with session.begin():
        await set_rls_org(session, org_id)
        found = (await session.execute(select(Team.id).where(Team.organisation_id == org_id, Team.id.in_(team_ids), Team.deleted_at.is_(None)))).scalars().all()
        if len(found) != len(team_ids):
            raise _unprocessable("A linked team does not exist.")
        await crud.replace_group_links(session, org_id, links)
    bind_audit_details(request, {"links": [{"team_id": str(team_id), "group_id": group_id} for team_id, group_id in links]})
    return DirectoryGroupLinksResponse(items=[DirectoryGroupLinkItem(team_id=team_id, group_id=group_id) for team_id, group_id in links])


@router.get("/runs/latest", dependencies=[require_feature_any_credential("scim")])
@handle_db_errors("admin.directory_check.latest_run")
async def get_latest_directory_check(
    current_user: Annotated[TenantPrincipal, require_permission_any_credential(PERMISSION_READ)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryCheckLatestResponse:
    org_id = current_user.organisation_id
    async with session.begin():
        await set_rls_org(session, org_id)
        await set_rls_credential_scope_for_principal(session, current_user)
        await crud.fail_stale_runs(session, org_id)
        await crud.purge_expired_runs(session, org_id)
        run = await crud.latest_run(session, org_id)
        return DirectoryCheckLatestResponse(run=_run_response(run) if run else None)


@router.post(
    "/runs",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        require_feature("scim"),
        Depends(
            audited(
                "directory_check_started",
                "directory_check_run",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("admin.directory_check.start_run")
async def start_directory_check(
    request: Request,
    current_user: Annotated[TenantPrincipal, require_permission(PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DirectoryCheckRunResponse:
    """Queue a check. It only reports; poll the latest run for the result."""
    org_id = current_user.organisation_id
    async with session.begin():
        await set_rls_org(session, org_id)
        await crud.fail_stale_runs(session, org_id)
        await crud.purge_expired_runs(session, org_id)
        if await crud.get_connection(session, org_id) is None or not await crud.list_group_links(session, org_id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Save a directory connection and link at least one team first.")
        latest = await crud.latest_run(session, org_id)
        if latest is not None and latest.status == "running":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A check is already running.")
        run = await crud.create_run(session, org_id, current_user.account_id)
        response = _run_response(run)
    bind_audit_resource(request, response.id)
    try:
        await runner.enqueue_check(response.id, org_id)
    except Exception as exc:
        _log.exception("admin.directory_check.enqueue_failed")
        async with session.begin():
            await set_rls_org(session, org_id)
            await crud.fail_run(session, org_id, response.id, "enqueue_failed")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The check could not be queued.") from exc
    return response
