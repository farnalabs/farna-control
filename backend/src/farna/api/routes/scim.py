"""SCIM 2.0 provisioning endpoints.

Requires FARNA_CONTROL_SCIM_TOKEN env var for auth. Gated behind the "scim"
feature flag (require_feature). Maps SCIM Users → internal User, SCIM
Groups → internal Team + TeamMembership.

ADR 047: SCIM is EXEMPT from the org-role sweep at phase 1 — every route
authenticates via the shared-secret ``FARNA_CONTROL_SCIM_TOKEN`` (an enumerated
channel with a dedicated non-role auth mechanism). No SCIM route passes
``org_role`` to the CRUD layer: ``scim_create_user`` defaults to the
``runner`` grant and ``scim_update_user`` has a *functional* role-UPDATE
that is intentionally left unwired. Do not wire a role-update path without
an ADR 047 follow-up (Phase 3 documents the runner-default grant).
"""

import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_RESOURCE_ALREADY_EXISTS
from farna.api.db_error_handling import raise_session_contract_error
from farna.api.dependencies import get_db_session
from farna.api.routes.admin import _raise_bg_pgcode
from farna.api.scim.errors import SCIM_TYPE_INVALID_SYNTAX, ScimJSONResponse, install_scim_error_rendering
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import ScimPrincipal, get_scim_principal, require_scim_feature
from farna.core.audit_coverage import (
    append_machine_audit_event,
    audited,
    bind_audit_reason,
    bind_audit_resource,
)
from farna.core.principals import KIND_MACHINE, is_service_account
from farna.core.runtime_config.key_bridge import get_public_url
from farna.db.crud.account import get_account_by_email
from farna.db.crud.last_admin_guard import (
    LastAdminLockoutError,
    LastAdminLockoutUnavailableError,
    assert_not_last_admin,
)
from farna.db.crud.org_membership import get_membership_by_account_and_org
from farna.db.crud.scim import (
    scim_add_group_member,
    scim_create_group,
    scim_create_user,
    scim_deactivate_user,
    scim_delete_group_by_id,
    scim_delete_user_by_id,
    scim_get_group,
    scim_get_user,
    scim_list_group_members,
    scim_list_groups,
    scim_list_users,
    scim_remove_group_member,
    scim_update_group,
    scim_update_user,
    scim_user_active,
    scim_user_active_map,
)
from farna.db.models.account import Account
from farna.db.models.team import Team
from farna.db.rls import set_rls_org
from farna.scim.schema import (
    ERROR_SCHEMA_URN,
    GROUP_SCHEMA,
    LIST_RESPONSE_SCHEMA_URN,
    SERVICE_PROVIDER_CONFIG_SCHEMA_URN,
    USER_SCHEMA,
    ScimSchema,
    assert_renderers,
    group_member_ref,
)
from farna.settings import Settings, get_settings

_CODE_SCIM_LIST_USERS = "scim.list_users"
_MSG_SCIM_ENDPOINT_FAILED_DATABASE = "SCIM endpoint failed: database migration required"
_MSG_SCIM_PROVISIONING_NOT_AVAILABLE = "SCIM provisioning is not available. Run database migrations to enable it."
_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE = "SCIM provisioning is temporarily unavailable due to a database error"
_CODE_SCIM_CREATE_USER = "scim.create_user"
_CODE_SCIM_GET_USER = "scim.get_user"
_MSG_NO_ACTIVE_ADMIN_EXISTS = "No active admin exists in this org; provision a replacement admin first"
_MSG_COULD_NOT_VERIFY_LAST = "Could not verify the last-admin invariant. Please try again."
_CODE_SCIM_REPLACE_USER = "scim.replace_user"
_CODE_SCIM_PATCH_USER = "scim.patch_user"
_CODE_SCIM_DELETE_USER = "scim.delete_user"
_CODE_SCIM_LIST_GROUPS = "scim.list_groups"
_CODE_SCIM_CREATE_GROUP = "scim.create_group"
_CODE_SCIM_GET_GROUP = "scim.get_group"
_CODE_SCIM_REPLACE_GROUP = "scim.replace_group"
_CODE_SCIM_PATCH_GROUP = "scim.patch_group"
_CODE_SCIM_DELETE_GROUP = "scim.delete_group"

#: FAR-3232: the audit channel marker stamped on every SCIM machine event.
_SCIM_AUDIT_CHANNEL = "scim"
#: FAR-3232: the ``client_kind`` a SCIM machine principal carries. A non-browser
#: kind marks the credential as automation-minted (human_only gates fail closed),
#: and the audit stamp reads it as the machine's channel marker.
_SCIM_CLIENT_KIND = "scim"
#: A machine principal has no account row; this sentinel is never persisted as
#: an actor (``append_audit_event`` receives ``actor_user_id=None``).
_SCIM_MACHINE_ACCOUNT_ID = uuid.UUID(int=0)
#: FAR-3232: recorded on a refused event so the trail says WHY it was refused.
_REASON_BREAK_GLASS_PROTECTED = "break_glass_protected"


# Every SCIM route renders success and failure as ``application/scim+json``;
# each route's handler is wrapped (at the bottom of this module) so an
# exception raised by the handler or any dependency (auth, plan gate, request
# validation) becomes the one SCIM error document.
router = APIRouter(
    prefix="/scim/v2",
    tags=["scim"],
    default_response_class=ScimJSONResponse,
)


# ── Helpers ──────────────────────────────────────────────────────────


_log = logging.getLogger(__name__)


def _scim_error(status_code: int, detail: str, scim_type: str | None = None) -> HTTPException:
    """Build the one SCIM error exception the route wrapper renders.

    ``scim_type`` is the RFC 7644 keyword (``invalidFilter``, ``noTarget`` ...)
    where the failure names one; the wrapper fills a status-appropriate default
    when it is omitted. The detail dict is kept so a direct call (and the
    pre-wrapper tests) can inspect the envelope without an HTTP round trip.
    """
    body: dict[str, object] = {
        "schemas": [ERROR_SCHEMA_URN],
        "detail": detail,
        "status": str(status_code),
    }
    if scim_type:
        body["scimType"] = scim_type
    return HTTPException(status_code=status_code, detail=body)


def _user_create_collision_error(user_name: str) -> HTTPException:
    """The ONE 409 every SCIM user-create collision returns.

    A break-glass collision, a live-membership collision and a duplicate-key
    race must be indistinguishable: any branch-specific wording would let a
    provisioning client identify a break-glass account. The single definition
    here is what keeps them identical — a duplicated literal can drift. The
    message may name the userName and nothing else about the colliding
    account.
    """
    return _scim_error(status.HTTP_409_CONFLICT, f"User with userName {user_name} already exists")


def _is_break_glass(account: Account | None) -> bool:
    """True only for a real break-glass row (FALSE for a stub without the flag)."""
    return account is not None and getattr(account, "is_break_glass", False) is True


def _require_human_scim_user(account: Account | None, user_id: uuid.UUID, request: Request | None = None) -> Account:
    """Refuse a missing, service-principal OR break-glass SCIM user.

    A service principal has no human identity and is excluded from every SCIM
    flow (ADR 058). A break-glass account is human and listed, but the SCIM
    channel must never address it: SCIM DELETE / PUT active=false / PATCH
    active=false reach ``deactivate_break_glass``, whose break-glass branch
    nulls the expiry and re-randomises the password. The admin API forbids that
    on every path, and so does SCIM.

    Both are answered as a 404 — exactly as an unknown user id — so a
    provisioning client cannot enumerate them. When a ``request`` is supplied
    the refusal is published for the audit trail.
    """
    if account is None or is_service_account(account) or _is_break_glass(account):
        if request is not None:
            bind_audit_resource(request, user_id)
            if _is_break_glass(account):
                bind_audit_reason(request, _REASON_BREAK_GLASS_PROTECTED)
        raise _scim_error(status.HTTP_404_NOT_FOUND, f"User {user_id} not found")
    return account


def _skip_undisclosable_member(user: Account | None) -> bool:
    """True when a group member reference must be skipped.

    Mirrors the existing foreign-org skip: a service principal or a break-glass
    account is not added to a SCIM group. The reference is simply not applied —
    the group mutation succeeds for its other members, exactly as for a
    foreign-org id.
    """
    if user is None:
        return True
    if is_service_account(user) or _is_break_glass(user):
        _log.warning("SCIM group member reference not applied: principal is not provisionable")
        return True
    return False


async def _assert_user_create_allowed(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    user_name: str,
) -> None:
    """Refuse a SCIM user create that collides with a protected existing account.

    A break-glass collision must neither re-activate nor disclose the account:
    it gets the same 409 an ordinary existing account gets, with no mutation.
    A live (non-deactivated) membership in this org is also a 409. Both use the
    identical message (:func:`_user_create_collision_error`), so the response
    never reveals which kind of collision occurred. Read-only: no row is
    written here.
    """
    existing = await get_account_by_email(session, user_name)
    if existing is None:
        return
    if _is_break_glass(existing):
        # Server-side audit only: the reason and target never reach the client.
        bind_audit_resource(request, existing.id)
        bind_audit_reason(request, _REASON_BREAK_GLASS_PROTECTED)
        raise _user_create_collision_error(user_name)
    membership = await get_membership_by_account_and_org(session, existing.id, org_id)
    if membership is not None and membership.deactivated_at is None:
        raise _user_create_collision_error(user_name)


_SCIM_ADMIN_CALLER_SQL = text("SELECT a.id FROM org_memberships om JOIN accounts a ON a.id = om.account_id WHERE om.organisation_id = :org AND om.role = 'admin' AND om.deactivated_at IS NULL AND a.active IS TRUE AND a.is_break_glass IS FALSE ORDER BY om.joined_at, a.id LIMIT 1")


async def _resolve_scim_admin_caller(session: AsyncSession, org_id: uuid.UUID) -> uuid.UUID | None:
    """Deterministically resolve the SCIM caller for a deactivation.

    SCIM authenticates via the shared FARNA_CONTROL_SCIM_TOKEN (no per-user identity),
    so the caller is resolved to the org's first active non-break-glass admin
    (deterministic incl. the ``joined_at, a.id`` tiebreaker). Break-glass
    accounts are excluded; if none exists the deactivation is rejected 409.

    This is the DEACTIVATION authority (the SECURITY DEFINER needs a real caller
    account). The audit actor is a machine principal and never uses this — a
    provisioning write must not be attributed to a fabricated human admin.
    """
    result = await session.execute(_SCIM_ADMIN_CALLER_SQL, {"org": org_id})
    row = result.first()
    return row[0] if row is not None else None


def get_scim_audit_principal(
    scim: ScimPrincipal = Depends(get_scim_principal),
) -> TenantPrincipal:
    """Acting principal for ``audited(...)`` on the SCIM mutation routes.

    SCIM authenticates with the shared ``FARNA_CONTROL_SCIM_TOKEN``, so there is
    no per-user identity to attribute a provisioning write to. The event is a
    MACHINE principal: actor-less (``actor_user_id=NULL``), stamped
    ``principal_kind="machine"`` with the ``scim`` channel marker. It is never
    resolved to the org's first admin — naming a human who did not act was the
    fabricated provenance this replaces.

    This resolver feeds the FAILURE path only. A successful mutation writes its
    event inside its own transaction (:func:`append_machine_audit_event`), so a
    forced append failure rolls the mutation back.
    """
    return TenantPrincipal(
        username="scim",
        organisation_id=scim.organisation_id,
        account_id=_SCIM_MACHINE_ACCOUNT_ID,
        org_role="admin",
        client_kind=_SCIM_CLIENT_KIND,
        principal_kind=KIND_MACHINE,
    )


async def _deactivate_scim_user(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Account:
    """Deactivate a SCIM user, resolving the caller and enforcing last-admin.

    Raises ``_scim_error`` on conflict or not-found, mirroring the route-level
    behaviour so callers (replace/patch/delete) share one implementation.
    """
    caller = await _resolve_scim_admin_caller(session, org_id)
    if caller is None:
        raise _scim_error(
            status.HTTP_409_CONFLICT,
            _MSG_NO_ACTIVE_ADMIN_EXISTS,
        )
    await assert_not_last_admin(
        session,
        org_id=org_id,
        target_account_id=user_id,
        target_role_after=None,
        target_active_after=False,
    )
    account = await scim_deactivate_user(
        session,
        org_id,
        user_id,
        caller_account_id=caller,
    )
    if account is None:
        raise _scim_error(status.HTTP_404_NOT_FOUND, f"User {user_id} not found")
    return account


@dataclass(frozen=True, slots=True)
class _UserContext:
    """Everything a User attribute renderer may read (no I/O)."""

    schema: ScimSchema
    account: Account
    base_url: str
    active: bool


@dataclass(frozen=True, slots=True)
class _GroupContext:
    """Everything a Group attribute renderer may read (no I/O)."""

    schema: ScimSchema
    group: Team
    members: list[dict[str, str]]
    base_url: str


def _render_meta(schema: ScimSchema, base_url: str, resource: Account | Team) -> dict[str, object]:
    """Render ``meta`` from the schema's own declared sub-attributes."""
    values: dict[str, object] = {
        "resourceType": schema.resource_type,
        "created": resource.created_at.isoformat() if resource.created_at else "",
        "lastModified": resource.updated_at.isoformat() if resource.updated_at else "",
        "location": f"{base_url}{schema.endpoint}/{resource.id}",
    }
    return {sub.name: values[sub.name] for sub in schema.find("meta").sub_attributes if sub.implemented}


def _render_name(context: _UserContext) -> dict[str, str | None]:
    """Render ``name``: the account stores one display name, split on spaces."""
    display_name = context.account.display_name
    parts = (display_name or "").split(" ")
    values: dict[str, str | None] = {
        "formatted": display_name,
        "givenName": parts[0] if display_name else "",
        "familyName": " ".join(parts[1:]) if len(parts) > 1 else "",
    }
    return {sub.name: values[sub.name] for sub in context.schema.find("name").sub_attributes if sub.implemented}


def _render_emails(context: _UserContext) -> list[dict[str, object]]:
    """Render ``emails``: the single work/primary address derived from userName."""
    values: dict[str, object] = {"value": context.account.email, "type": "work", "primary": True}
    emails = context.schema.find("emails")
    return [{sub.name: values[sub.name] for sub in emails.sub_attributes if sub.implemented}]


#: One renderer per User attribute the registry marks implemented. The
#: coverage check below fails at import if the two ever disagree, so a
#: registry change cannot silently drop an attribute from every response.
_USER_VALUE_RENDERERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        "id": lambda context: str(context.account.id),
        "externalId": lambda context: str(context.account.id),
        "meta": lambda context: _render_meta(context.schema, context.base_url, context.account),
        "userName": lambda context: context.account.email,
        "name": _render_name,
        "emails": _render_emails,
        "active": lambda context: context.active,
    }
)

_GROUP_VALUE_RENDERERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        "id": lambda context: str(context.group.id),
        "externalId": lambda context: str(context.group.id),
        "meta": lambda context: _render_meta(context.schema, context.base_url, context.group),
        "displayName": lambda context: context.group.name,
        "members": lambda context: context.members,
    }
)


def _validate_renderer_coverage() -> None:
    """Fail loudly at import when a declared-implemented attribute has no renderer."""
    assert_renderers(USER_SCHEMA.attributes, _USER_VALUE_RENDERERS)
    assert_renderers(GROUP_SCHEMA.attributes, _GROUP_VALUE_RENDERERS)


_validate_renderer_coverage()


def _render_attributes(schema: ScimSchema, context: Any, renderers: Mapping[str, Callable[[Any], object]]) -> dict[str, object]:
    """Build a resource payload from the schema's attribute list.

    An attribute the registry marks unimplemented is described (so discovery
    can report the gap) but contributes nothing to the response unless a
    renderer projects a value for it - ``externalId`` is exactly that case: an
    unimplemented RFC attribute whose response field is fixed.
    """
    payload: dict[str, object] = {"schemas": [schema.urn]}
    for attribute in schema.attributes:
        renderer = renderers.get(attribute.name)
        if renderer is None:
            continue
        payload[attribute.name] = renderer(context)
    return payload


def _user_to_scim(account: Account, base_url: str, *, active: bool | None = None) -> dict[str, object]:
    """Render a SCIM User resource from the schema registry.

    ``active`` is the EFFECTIVE membership state. Every read and mutation path
    passes it explicitly (GET/LIST resolve it from the org membership;
    create/replace/patch echo the just-written membership state) so the SCIM
    ``active`` value is always membership-scoped and never the account-global
    ``accounts.active`` operator ban, which SCIM does not write.
    ``account.active`` remains only as a defensive fallback for a future call
    site that omits the membership state.

    The attribute set, the ``schemas`` URN and the ``meta`` shape all come from
    :data:`farna.scim.schema.USER_SCHEMA`; this function only supplies values.
    """
    context = _UserContext(
        schema=USER_SCHEMA,
        account=account,
        base_url=base_url,
        active=account.active if active is None else active,
    )
    return _render_attributes(context.schema, context, _USER_VALUE_RENDERERS)


def _group_to_scim(group: Team, members: list[dict[str, str]], base_url: str) -> dict[str, object]:
    """Render a SCIM Group resource from the schema registry."""
    context = _GroupContext(schema=GROUP_SCHEMA, group=group, members=members, base_url=base_url)
    return _render_attributes(context.schema, context, _GROUP_VALUE_RENDERERS)


def _get_base_url(settings: Settings) -> str:
    url = get_public_url(settings)
    if not url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM cannot resolve base URL: FARNA_CONTROL_PUBLIC_URL is not configured",
        )
    return url.rstrip("/")


# ── Request / Response models ────────────────────────────────────────


class ScimName(BaseModel):
    formatted: str | None = None
    givenName: str | None = None
    familyName: str | None = None


class ScimEmail(BaseModel):
    value: str
    type: str = "work"
    primary: bool = False


class ScimMemberRef(BaseModel):
    value: str
    type: str = "User"
    ref: str | None = Field(None, alias="$ref")


class ScimUserRequest(BaseModel):
    schemas: list[str]
    userName: str
    name: ScimName | None = None
    emails: list[ScimEmail] = Field(default_factory=list)
    active: bool = True
    externalId: str | None = None


class ScimGroupRequest(BaseModel):
    schemas: list[str]
    displayName: str
    members: list[ScimMemberRef] = Field(default_factory=list)
    externalId: str | None = None


class ScimPatchOperation(BaseModel):
    op: str
    path: str | None = None
    value: Any = None


class ScimPatchRequest(BaseModel):
    schemas: list[str]
    Operations: list[ScimPatchOperation] = Field(default_factory=list)


class ScimListResponse(BaseModel):
    schemas: list[str]
    totalResults: int
    itemsPerPage: int
    startIndex: int
    Resources: list[dict[str, object]]


# ── ServiceProviderConfig ────────────────────────────────────────────


@router.get("/ServiceProviderConfig", dependencies=[Depends(require_scim_feature)])
async def get_service_provider_config(
    _settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> dict[str, object]:
    return {
        "schemas": [SERVICE_PROVIDER_CONFIG_SCHEMA_URN],
        "patch": {"supported": True},
        "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": 100},
        "changePassword": {"supported": False},
        "sort": {"supported": False},
        "etag": {"supported": False},
        "authenticationSchemes": [
            {
                "name": "Bearer Token",
                "description": "Bearer token from FARNA_CONTROL_SCIM_TOKEN env var",
                "specUri": "https://www.rfc-editor.org/rfc/rfc6750",
                "type": "bearer",
                "primary": True,
            }
        ],
    }


# ── Users ────────────────────────────────────────────────────────────


@router.get("/Users", dependencies=[Depends(require_scim_feature)])
async def list_users(
    filter: str | None = Query(None),
    start_index: int = Query(1, ge=1, alias="startIndex"),
    count: int = Query(20, ge=1, le=100),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> ScimListResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            accounts, total = await scim_list_users(
                session,
                principal.organisation_id,
                filter_str=filter,
                start_index=start_index,
                count=count,
            )
            # FAR-1385 / FAR-3231: service principals and break-glass accounts
            # are excluded from the SCIM user list. Neither is provisionable: a
            # service principal has no human identity, and addressing a
            # break-glass account would reach the destructive
            # deactivate_break_glass branch. Both are dropped from the page and
            # from the count. A server-side filter is a separate change; the
            # page-level exclusion is authoritative here.
            human_accounts = [a for a in accounts if not is_service_account(a) and not _is_break_glass(a)]
            # FAR-3228: resolve the membership-scoped ``active`` for the whole
            # page in one query (never one lookup per row) so the list projects
            # the same state as a single GET or a mutation. The list-filtering
            # and GET-after-delete policy is out of scope here; this
            # only makes the active projection consistent. An account absent
            # from the map (no membership) is inactive.
            active_by_account = await scim_user_active_map(
                session,
                principal.organisation_id,
                [a.id for a in human_accounts],
            )
    except HTTPException:
        _log.warning("SCIM list_users: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_LIST_USERS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_LIST_USERS)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.list_users")
        _log.exception(_CODE_SCIM_LIST_USERS)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM list_users failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM list_users failed due to an unexpected error",
        ) from None

    base_url = _get_base_url(settings)
    excluded = len(accounts) - len(human_accounts)
    return ScimListResponse(
        schemas=[LIST_RESPONSE_SCHEMA_URN],
        totalResults=max(0, total - excluded),
        itemsPerPage=count,
        startIndex=start_index,
        Resources=[_user_to_scim(a, base_url, active=active_by_account.get(a.id, False)) for a in human_accounts],
    )


# FAR-1472: SCIM user/group writes are the highest-tenancy-risk surface in the
# product — a provisioning change that lands with no audit event is an
# unattributable membership change — so every mutation below is audited
# fail-closed (scope="function" so an append failure fails the response).
@router.post(
    "/Users",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_user_created",
                "scim_user",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def create_user(
    req: ScimUserRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    active: bool | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await _assert_user_create_allowed(session, request, principal.organisation_id, req.userName)

            display_name = req.userName
            if req.name and req.name.formatted:
                display_name = req.name.formatted
            elif req.name and (req.name.givenName or req.name.familyName):
                parts = [p for p in (req.name.givenName, req.name.familyName) if p]
                display_name = " ".join(parts)

            account = await scim_create_user(
                session,
                org_id=principal.organisation_id,
                email=req.userName,
                display_name=display_name,
                active=req.active,
            )
            # FAR-3229: echo the membership-scoped active state, not the global
            # account flag (an inactive create tombstones the membership).
            active = await scim_user_active(session, principal.organisation_id, account.id)
            # FAR-3232: the success event is written INSIDE this transaction so a
            # forced append failure rolls the provisioning change back.
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_user_created",
                resource_type="scim_user",
                resource_id=account.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except HTTPException:
        _log.warning("SCIM create_user: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_CREATE_USER)
        _log.warning("SCIM create_user: duplicate key violation")
        raise _user_create_collision_error(req.userName) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_CREATE_USER)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.create_user")
        _log.exception(_CODE_SCIM_CREATE_USER)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM create_user failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM create_user failed due to an unexpected error",
        ) from None

    return _user_to_scim(account, _get_base_url(settings), active=active)


@router.get("/Users/{user_id}", dependencies=[Depends(require_scim_feature)])
async def get_user(
    user_id: uuid.UUID,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            # FAR-3228: a GET must report the same membership-scoped ``active``
            # as a mutation, never the account-global ``accounts.active``
            # operator ban. Resolve it here, inside the same transaction; a
            # missing account is 404 below, so its active value is irrelevant.
            active = await scim_user_active(session, principal.organisation_id, user_id) if account is not None else False
    except HTTPException:
        _log.warning("SCIM get_user: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_GET_USER)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_GET_USER)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.get_user")
        _log.exception(_CODE_SCIM_GET_USER)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM get_user failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM get_user failed due to an unexpected error",
        ) from None

    account = _require_human_scim_user(account, user_id, request)

    return _user_to_scim(account, _get_base_url(settings), active=active)


@router.put(
    "/Users/{user_id}",
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_user_updated",
                "scim_user",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def replace_user(
    user_id: uuid.UUID,
    req: ScimUserRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    active: bool | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, user_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            account = _require_human_scim_user(account, user_id, request)

            if not req.active:
                account = await _deactivate_scim_user(session, principal.organisation_id, user_id)
            else:
                display_name = req.name.formatted if req.name and req.name.formatted else req.userName
                account = await scim_update_user(
                    session,
                    account,
                    org_id=principal.organisation_id,
                    email=req.userName,
                    display_name=display_name,
                    active=req.active,
                )
            # FAR-3229: echo the membership-scoped active state.
            active = await scim_user_active(session, principal.organisation_id, account.id)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_user_updated",
                resource_type="scim_user",
                resource_id=account.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except LastAdminLockoutError as exc:
        raise _scim_error(status.HTTP_409_CONFLICT, exc.reason) from None
    except LastAdminLockoutUnavailableError:
        _log.exception("scim.replace_user.last_admin_guard_unavailable")
        raise _scim_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _MSG_COULD_NOT_VERIFY_LAST,
        ) from None
    except HTTPException:
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_REPLACE_USER)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_REPLACE_USER)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.replace_user")
        _log.exception(_CODE_SCIM_REPLACE_USER)
        _raise_bg_pgcode(
            exc,
            unauthorized_status=status.HTTP_409_CONFLICT,
            conflict_status=status.HTTP_409_CONFLICT,
            not_found_status=status.HTTP_404_NOT_FOUND,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM replace_user failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM replace_user failed due to an unexpected error",
        ) from None

    return _user_to_scim(account, _get_base_url(settings), active=active)


def _apply_user_replace_op(account: Account, op: ScimPatchOperation) -> tuple[bool, bool]:
    """Apply a ``replace`` PATCH operation to a user.

    Returns ``(deactivate_requested, activate_requested)``. FAR-3229: never
    writes ``account.active``. SCIM active is MEMBERSHIP-scoped, so the caller
    revives or tombstones the per-org membership from these flags;
    ``accounts.active`` is an operator-only global ban and a SCIM PATCH must
    not lift or apply one. Only the non-identity email/name fields mutate here
    (still account-global for single-organisation Beta).
    """
    deactivate_requested = False
    activate_requested = False
    if isinstance(op.value, dict):
        if "userName" in op.value:
            account.email = str(op.value["userName"])
        if "active" in op.value:
            active = bool(op.value["active"])
            deactivate_requested = not active
            activate_requested = active
        name_data = op.value.get("name")
        if isinstance(name_data, dict):
            given = name_data.get("givenName") or ""
            family = name_data.get("familyName") or ""
            formatted = name_data.get("formatted") or (given + " " + family).strip()
            account.display_name = str(formatted).strip()
    if op.path == "active":
        active = bool(op.value)
        deactivate_requested = deactivate_requested or not active
        activate_requested = activate_requested or active
    return deactivate_requested, activate_requested


def _apply_user_remove_op(account: Account, op: ScimPatchOperation) -> tuple[bool, bool]:  # NOSONAR S1172 - uniform op-dispatch signature with the add/replace arms; this arm never mutates the account
    """Apply a ``remove`` PATCH operation; returns ``(deactivate, activate)``.

    Removing ``active`` is a deactivation request; a ``remove`` never activates.
    FAR-3229: no ``accounts.active`` write happens on this ORM object.
    """
    return op.path == "active", False


def _apply_user_add_op(account: Account, op: ScimPatchOperation) -> tuple[bool, bool]:
    """Apply an ``add`` PATCH operation; returns ``(deactivate, activate)``.

    FAR-3229: no ``accounts.active`` write; only email/name are applied, and
    the returned flags drive the membership-scoped (de)activation.
    """
    deactivate_requested = False
    activate_requested = False
    if isinstance(op.value, dict):
        if "userName" in op.value:
            account.email = str(op.value["userName"])
        if "active" in op.value:
            active = bool(op.value["active"])
            deactivate_requested = not active
            activate_requested = active
    elif op.path == "active":
        active = bool(op.value)
        deactivate_requested = not active
        activate_requested = active
    return deactivate_requested, activate_requested


def _apply_user_patch_ops(account: Account, operations: list[ScimPatchOperation]) -> tuple[bool, bool]:
    """Apply SCIM User PATCH operations to an account.

    Returns ``(deactivate_requested, activate_requested)``; the caller revives
    or tombstones the org membership from them. When both flags are set, a
    deactivation wins (fail safe).
    """
    deactivate_requested = False
    activate_requested = False
    for op in operations:
        if op.op not in ("replace", "remove", "add"):
            raise _scim_error(
                status.HTTP_400_BAD_REQUEST,
                f"Unsupported PATCH operation '{op.op}'. Supported: replace, remove, add",
                SCIM_TYPE_INVALID_SYNTAX,
            )
        if op.op == "replace":
            op_deactivate, op_activate = _apply_user_replace_op(account, op)
        elif op.op == "remove":
            op_deactivate, op_activate = _apply_user_remove_op(account, op)
        else:
            op_deactivate, op_activate = _apply_user_add_op(account, op)
        deactivate_requested = op_deactivate or deactivate_requested
        activate_requested = op_activate or activate_requested
    return deactivate_requested, activate_requested


@router.patch(
    "/Users/{user_id}",
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_user_updated",
                "scim_user",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def patch_user(
    user_id: uuid.UUID,
    req: ScimPatchRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    active: bool | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, user_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            account = _require_human_scim_user(account, user_id, request)

            deactivate_requested, activate_requested = _apply_user_patch_ops(account, req.Operations)
            if deactivate_requested:
                account = await _deactivate_scim_user(session, principal.organisation_id, user_id)
            elif activate_requested:
                # FAR-3229: an explicit ``active=true`` revives a tombstoned
                # membership, so re-enabling is not a no-op that echoes false.
                account = await scim_update_user(
                    session,
                    account,
                    org_id=principal.organisation_id,
                    active=True,
                )
            else:
                await session.flush()
            # FAR-3229: echo the membership-scoped active state.
            active = await scim_user_active(session, principal.organisation_id, account.id)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_user_updated",
                resource_type="scim_user",
                resource_id=account.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except LastAdminLockoutError as exc:
        raise _scim_error(status.HTTP_409_CONFLICT, exc.reason) from None
    except LastAdminLockoutUnavailableError:
        _log.exception("scim.patch_user.last_admin_guard_unavailable")
        raise _scim_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _MSG_COULD_NOT_VERIFY_LAST,
        ) from None
    except HTTPException:
        _log.warning("SCIM patch_user: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_PATCH_USER)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_PATCH_USER)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.patch_user")
        _log.exception(_CODE_SCIM_PATCH_USER)
        _raise_bg_pgcode(
            exc,
            unauthorized_status=status.HTTP_409_CONFLICT,
            conflict_status=status.HTTP_409_CONFLICT,
            not_found_status=status.HTTP_404_NOT_FOUND,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM patch_user failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM patch_user failed due to an unexpected error",
        ) from None

    return _user_to_scim(account, _get_base_url(settings), active=active)


@router.delete(
    "/Users/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_user_deleted",
                "scim_user",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def delete_user(
    user_id: uuid.UUID,
    request: Request,
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
    _settings: Settings = Depends(get_settings),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            caller = await _resolve_scim_admin_caller(session, principal.organisation_id)
            if caller is None:
                raise _scim_error(
                    status.HTTP_409_CONFLICT,
                    _MSG_NO_ACTIVE_ADMIN_EXISTS,
                )
            bind_audit_resource(request, user_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            account = _require_human_scim_user(account, user_id, request)
            await assert_not_last_admin(
                session,
                org_id=principal.organisation_id,
                target_account_id=user_id,
                target_role_after=None,
                target_active_after=False,
            )
            deleted = await scim_delete_user_by_id(
                session,
                principal.organisation_id,
                user_id,
                caller_account_id=caller,
            )
            if deleted:
                await append_machine_audit_event(
                    session,
                    request=request,
                    organisation_id=principal.organisation_id,
                    event_type="scim_user_deleted",
                    resource_type="scim_user",
                    resource_id=user_id,
                    channel=_SCIM_AUDIT_CHANNEL,
                )
    except LastAdminLockoutError as exc:
        raise _scim_error(status.HTTP_409_CONFLICT, exc.reason) from None
    except LastAdminLockoutUnavailableError:
        _log.exception("scim.delete_user.last_admin_guard_unavailable")
        raise _scim_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _MSG_COULD_NOT_VERIFY_LAST,
        ) from None
    except HTTPException:
        _log.warning("SCIM delete_user: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_DELETE_USER)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_DELETE_USER)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.delete_user")
        _log.exception(_CODE_SCIM_DELETE_USER)
        _raise_bg_pgcode(
            exc,
            unauthorized_status=status.HTTP_409_CONFLICT,
            conflict_status=status.HTTP_409_CONFLICT,
            not_found_status=status.HTTP_404_NOT_FOUND,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM delete_user failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM delete_user failed due to an unexpected error",
        ) from None

    if not deleted:
        raise _scim_error(status.HTTP_404_NOT_FOUND, f"User {user_id} not found")


# ── Groups ───────────────────────────────────────────────────────────


@router.get("/Groups", dependencies=[Depends(require_scim_feature)])
async def list_groups(
    filter: str | None = Query(None),
    start_index: int = Query(1, ge=1, alias="startIndex"),
    count: int = Query(20, ge=1, le=100),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> ScimListResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            groups, total = await scim_list_groups(
                session,
                principal.organisation_id,
                filter_str=filter,
                start_index=start_index,
                count=count,
            )
            base_url = _get_base_url(settings)
            resources: list[dict[str, object]] = []
            for g in groups:
                memberships = await scim_list_group_members(session, g.id)
                members = [group_member_ref(str(m.account_id), base_url) for m in memberships]
                resources.append(_group_to_scim(g, members, base_url))
    except HTTPException:
        _log.warning("SCIM list_groups: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_LIST_GROUPS)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_LIST_GROUPS)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.list_groups")
        _log.exception(_CODE_SCIM_LIST_GROUPS)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM list_groups failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM list_groups failed due to an unexpected error",
        ) from None

    return ScimListResponse(
        schemas=[LIST_RESPONSE_SCHEMA_URN],
        totalResults=total,
        itemsPerPage=count,
        startIndex=start_index,
        Resources=resources,
    )


# Group membership drives org role assignment via the provider's group
# mappings — same fail-closed rationale as the user mutations above.
@router.post(
    "/Groups",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_group_created",
                "scim_group",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def create_group(
    req: ScimGroupRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)

            from farna.db.crud.team import get_team_by_name

            existing = await get_team_by_name(session, principal.organisation_id, req.displayName)
            if existing is not None:
                raise _scim_error(
                    status.HTTP_409_CONFLICT,
                    f"Group with displayName {req.displayName} already exists",
                )

            # Use the first member's ID as created_by, or a fallback.
            # SCIM does not carry a "creator" concept, so we use the first
            # admin-like account or a placeholder.
            from farna.db.crud.account import get_account_by_id
            from farna.db.crud.org_membership import list_memberships_for_org

            org_memberships = await list_memberships_for_org(session, principal.organisation_id)
            creator_id = None
            if org_memberships:
                first_account = await get_account_by_id(session, org_memberships[0].account_id)
                if first_account is not None:
                    creator_id = first_account.id

            team = await scim_create_group(
                session,
                org_id=principal.organisation_id,
                display_name=req.displayName,
                account_id=creator_id,
            )

            for member_ref in req.members:
                try:
                    uid = uuid.UUID(member_ref.value)
                except ValueError:
                    continue
                user = await scim_get_user(session, principal.organisation_id, uid)
                if not _skip_undisclosable_member(user):
                    await scim_add_group_member(
                        session,
                        org_id=principal.organisation_id,
                        team_id=team.id,
                        user_id=uid,
                    )
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_group_created",
                resource_type="scim_group",
                resource_id=team.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except HTTPException:
        _log.warning("SCIM create_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_CREATE_GROUP)
        _log.warning("SCIM create_group: duplicate key violation")
        raise _scim_error(
            status.HTTP_409_CONFLICT,
            f"Group with displayName {req.displayName} already exists",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_CREATE_GROUP)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.create_group")
        _log.exception(_CODE_SCIM_CREATE_GROUP)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM create_group failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM create_group failed due to an unexpected error",
        ) from None

    base_url = _get_base_url(settings)
    members = [group_member_ref(str(m.value), base_url) for m in req.members]
    return _group_to_scim(team, members, base_url)


@router.get("/Groups/{group_id}", dependencies=[Depends(require_scim_feature)])
async def get_group(
    group_id: uuid.UUID,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, f"Group {group_id} not found")
            base_url = _get_base_url(settings)
            memberships = await scim_list_group_members(session, group_id)
            members = [group_member_ref(str(m.account_id), base_url) for m in memberships]
    except HTTPException:
        _log.warning("SCIM get_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_GET_GROUP)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_GET_GROUP)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.get_group")
        _log.exception(_CODE_SCIM_GET_GROUP)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM get_group failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM get_group failed due to an unexpected error",
        ) from None

    return _group_to_scim(group, members, base_url)


@router.put(
    "/Groups/{group_id}",
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_group_updated",
                "scim_group",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def replace_group(
    group_id: uuid.UUID,
    req: ScimGroupRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, group_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, f"Group {group_id} not found")

            await scim_update_group(session, group, name=req.displayName)

            # Replace all members: remove existing, add new
            existing_members = await scim_list_group_members(session, group.id)
            for em in existing_members:
                await scim_remove_group_member(session, group.id, em.account_id)

            for member_ref in req.members:
                try:
                    uid = uuid.UUID(member_ref.value)
                except ValueError:
                    continue
                user = await scim_get_user(session, principal.organisation_id, uid)
                if not _skip_undisclosable_member(user):
                    await scim_add_group_member(
                        session,
                        org_id=principal.organisation_id,
                        team_id=group.id,
                        user_id=uid,
                    )
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_group_updated",
                resource_type="scim_group",
                resource_id=group.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except HTTPException:
        _log.warning("SCIM replace_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_REPLACE_GROUP)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_REPLACE_GROUP)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.replace_group")
        _log.exception(_CODE_SCIM_REPLACE_GROUP)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM replace_group failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM replace_group failed due to an unexpected error",
        ) from None

    base_url = _get_base_url(settings)
    members = [group_member_ref(str(m.value), base_url) for m in req.members]
    return _group_to_scim(group, members, base_url)


def _parse_member_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def _replace_group_members(session: AsyncSession, group: Any, members_value: Any, org_id: uuid.UUID) -> None:
    existing = await scim_list_group_members(session, group.id)
    for em in existing:
        await scim_remove_group_member(session, group.id, em.account_id)
    for uid in _iter_member_uuids(members_value):
        user = await scim_get_user(session, org_id, uid)
        if not _skip_undisclosable_member(user):
            await scim_add_group_member(
                session,
                org_id=org_id,
                team_id=group.id,
                user_id=uid,
            )


async def _apply_replace_group_op(session: AsyncSession, group: Any, op: Any, org_id: uuid.UUID) -> None:
    if not isinstance(op.value, dict):
        return
    if "displayName" in op.value:
        await scim_update_group(session, group, name=str(op.value["displayName"]))
    if "members" in op.value and isinstance(op.value["members"], list):
        await _replace_group_members(session, group, op.value["members"], org_id)


def _iter_member_uuids(values: Any) -> list[uuid.UUID]:
    if isinstance(values, dict):
        values = [values]
    result: list[uuid.UUID] = []
    if isinstance(values, list):
        for m in values:
            if isinstance(m, dict) and "value" in m:
                uid = _parse_member_uuid(m["value"])
                if uid is not None:
                    result.append(uid)
    return result


async def _apply_add_group_op(session: AsyncSession, group: Any, op: Any, org_id: uuid.UUID) -> None:
    if op.path == "members" or op.path is None:
        for uid in _iter_member_uuids(op.value):
            user = await scim_get_user(session, org_id, uid)
            if not _skip_undisclosable_member(user):
                await scim_add_group_member(
                    session,
                    org_id=org_id,
                    team_id=group.id,
                    user_id=uid,
                )


async def _remove_member_by_path(session: AsyncSession, group: Any, path: str) -> None:
    # Extract user ID from path: members[value eq "uuid"]
    m = re.search(r'value\s+eq\s+"([^"]+)"', path)
    if m:
        uid = _parse_member_uuid(m.group(1))
        if uid is not None:
            await scim_remove_group_member(session, group.id, uid)


async def _remove_members_from_value(session: AsyncSession, group: Any, value: Any) -> None:
    if isinstance(value, dict) and "value" in value:
        uid = _parse_member_uuid(value["value"])
        if uid is not None:
            await scim_remove_group_member(session, group.id, uid)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and "value" in item:
                uid = _parse_member_uuid(item["value"])
                if uid is not None:
                    await scim_remove_group_member(session, group.id, uid)


async def _apply_remove_group_op(session: AsyncSession, group: Any, op: Any) -> None:
    if op.path and op.path.startswith("members"):
        await _remove_member_by_path(session, group, op.path)
    elif op.value:
        await _remove_members_from_value(session, group, op.value)


async def _build_group_member_refs(session: AsyncSession, group: Any, base_url: str) -> list[dict[str, str]]:
    memberships = await scim_list_group_members(session, group.id)
    return [group_member_ref(str(m.account_id), base_url) for m in memberships]


@router.patch(
    "/Groups/{group_id}",
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_group_updated",
                "scim_group",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def patch_group(
    group_id: uuid.UUID,
    req: ScimPatchRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, group_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, f"Group {group_id} not found")

            for op in req.Operations:
                if op.op not in ("replace", "remove", "add"):
                    raise _scim_error(
                        status.HTTP_400_BAD_REQUEST,
                        f"Unsupported PATCH operation '{op.op}'. Supported: replace, remove, add",
                    )
                if op.op == "replace":
                    await _apply_replace_group_op(session, group, op, principal.organisation_id)
                elif op.op == "add":
                    await _apply_add_group_op(session, group, op, principal.organisation_id)
                elif op.op == "remove":
                    await _apply_remove_group_op(session, group, op)
            base_url = _get_base_url(settings)
            members = await _build_group_member_refs(session, group, base_url)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type="scim_group_updated",
                resource_type="scim_group",
                resource_id=group.id,
                channel=_SCIM_AUDIT_CHANNEL,
            )
    except HTTPException:
        _log.warning("SCIM patch_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_PATCH_GROUP)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_PATCH_GROUP)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.patch_group")
        _log.exception(_CODE_SCIM_PATCH_GROUP)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM patch_group failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM patch_group failed due to an unexpected error",
        ) from None

    return _group_to_scim(group, members, base_url)


@router.delete(
    "/Groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_group_deleted",
                "scim_group",
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def delete_group(
    group_id: uuid.UUID,
    request: Request,
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
    _settings: Settings = Depends(get_settings),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, group_id)
            deleted = await scim_delete_group_by_id(session, group_id)
            if deleted:
                await append_machine_audit_event(
                    session,
                    request=request,
                    organisation_id=principal.organisation_id,
                    event_type="scim_group_deleted",
                    resource_type="scim_group",
                    resource_id=group_id,
                    channel=_SCIM_AUDIT_CHANNEL,
                )
    except HTTPException:
        _log.warning("SCIM delete_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_DELETE_GROUP)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_SCIM_DELETE_GROUP)
        _log.warning(_MSG_SCIM_ENDPOINT_FAILED_DATABASE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=_MSG_SCIM_PROVISIONING_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim.delete_group")
        _log.exception(_CODE_SCIM_DELETE_GROUP)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_SCIM_PROVISIONING_TEMPORARILY_UNAVAILABLE,
        ) from None
    except Exception:
        _log.exception("SCIM delete_group failed: unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM delete_group failed due to an unexpected error",
        ) from None

    if not deleted:
        raise _scim_error(status.HTTP_404_NOT_FOUND, f"Group {group_id} not found")


# ── SCIM error rendering ─────────────────────────────────────────────
#
# Installed on the ordinary ``APIRoute`` objects rather than a route subclass:
# the route-introspection guard keys on the exact route class name, so a
# subclass would hide every SCIM route from it. The wrapper runs above the
# route's handler, so function-scoped ``audited()`` teardown sees a refused
# mutation's exception before it is rendered as the SCIM error document.
install_scim_error_rendering(router.routes)
