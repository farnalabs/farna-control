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

FAR-3226: externalId and idempotent create
------------------------------------------
``externalId`` is persisted per organisation on the org membership (User) or the
team (Group), echoed when present and omitted when NULL, writable through POST,
PUT and PATCH, and filterable with the text operators. It is the create
idempotency key, consistently for Users and Groups: a POST carrying an
``externalId`` that matches a live resource resolves to that resource — HTTP
200 unchanged, no duplicate row and no success audit event (no state changed).
A POST whose ``externalId`` matches a SCIM-deleted membership revives THAT
membership in place (clearing both lifecycle markers and updating identity
fields while preserving its role) and answers 201, so the deleted row is never
replaced by a duplicate insert; a matching deactivated (visible) membership
returns 200 unchanged. A POST with a new ``externalId`` creates a distinct
resource (201); a POST without one behaves as before.

FAR-3228 / FAR-3549: lifecycle truth and pagination
---------------------------------------------------
A SCIM User resource is the org membership. Deactivation (``deactivated_at``)
and SCIM deletion (``scim_deleted_at``) are distinct states:

* ``PUT``/``PATCH active=false`` stamps ``deactivated_at`` only: the membership
  stays a READABLE resource with ``active=false``; GET by id returns 200 with
  ``active=false``, LIST includes it by default, and filters ``active eq false``
  match it while ``active eq true`` does not;
* ``DELETE`` stamps both ``deactivated_at`` and ``scim_deleted_at``: GET is 404
  ``noTarget``, LIST excludes it, and a filter cannot resurrect it;
* LIST excludes SCIM-deleted memberships, service principals and break-glass
  accounts in the SQL predicate shared by the count and the page (before
  OFFSET/LIMIT), so ``totalResults`` is exact, ``itemsPerPage`` is the number
  actually returned; a deactivated-but-visible user is NOT excluded;
* GET/PUT/PATCH by id resolve a deactivated membership (so ``active=true`` can
  reactivate it) but 404 a SCIM-deleted one; ``DELETE`` still resolves a
  SCIM-deleted membership so a repeat DELETE is an idempotent 204 no-op (no
  mutation, no success event);
* a POST with the same ``externalId`` revive path clears BOTH markers
  (``scim_revive_user``); a revive never writes the operator-only
  ``accounts.active`` ban and never touches a break-glass account;
* the rendered ``active`` value is the global ``accounts.active`` flag AND a
  live membership (not deactivated); the global flag is never emitted on its
  own;
* a 404 is returned only when the id is not a visible human SCIM resource in
  the caller's organisation (unknown, foreign-org, SCIM-deleted, service
  principal or break-glass).

Pagination follows RFC 7644: ``startIndex`` is 1-based, ``count`` is capped at
100, the filter and exclusions are applied before paging, ``itemsPerPage`` is
the number actually returned in this page, and ``totalResults`` is the true
count of matching visible resources. Groups list pagination obeys the same
rules.
"""

import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ColumnElement, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_RESOURCE_ALREADY_EXISTS
from farna.api.db_error_handling import raise_session_contract_error
from farna.api.dependencies import get_db_session
from farna.api.routes.admin import _raise_bg_pgcode
from farna.api.scim.errors import (
    SCIM_TYPE_INVALID_FILTER,
    SCIM_TYPE_INVALID_PATH,
    SCIM_TYPE_INVALID_VALUE,
    SCIM_TYPE_NO_TARGET,
    ScimJSONResponse,
    scim_error_body,
)
from farna.api.scim.filter import (
    ScimFilterError,
    parse_group_filter,
    parse_user_filter,
)
from farna.api.scim.patch import (
    SCIM_KEY_FAMILY_NAME,
    SCIM_KEY_FORMATTED,
    SCIM_KEY_GIVEN_NAME,
    SCIM_KEY_MIDDLE_NAME,
    SCIM_KEY_PRIMARY,
    GroupPatchTarget,
    apply_group_patch_operations,
    apply_user_patch_operations,
    normalize_emails,
)
from farna.api.scim.validation import (
    canonicalize_named_keys,
    canonicalize_resource_payload,
    find_attribute_value,
    manager_value_from_ref,
    validate_patch_schemas,
    validate_resource_request,
)
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import ScimPrincipal, get_scim_principal, require_scim_feature
from farna.core.audit_coverage import (
    append_machine_audit_event,
    audited,
    bind_audit_reason,
    bind_audit_resource,
)
from farna.core.principals import KIND_MACHINE, is_service_account
from farna.core.runtime_config.key_bridge import get_public_url, public_url_is_configured
from farna.db.crud.account import get_account_by_email, get_account_by_id
from farna.db.crud.last_admin_guard import (
    LastAdminLockoutError,
    LastAdminLockoutUnavailableError,
    acquire_last_admin_org_locks,
    assert_not_last_admin,
)
from farna.db.crud.org_membership import get_membership_by_account_and_org, list_memberships_for_org
from farna.db.crud.scim import (
    ScimGroupRef,
    ScimUserAttributes,
    lock_scim_target_memberships,
    scim_add_group_member,
    scim_create_group,
    scim_create_user,
    scim_deactivate_user,
    scim_delete_group_by_id,
    scim_delete_user_by_id,
    scim_get_group,
    scim_get_group_by_external_id,
    scim_get_user,
    scim_get_user_by_external_id,
    scim_has_local_password,
    scim_is_system_admin,
    scim_list_group_members,
    scim_list_groups,
    scim_list_users,
    scim_load_user_profile,
    scim_mark_group_managed,
    scim_mark_user_managed,
    scim_membership_is_deleted,
    scim_refresh_user_timestamps,
    scim_remove_group_member,
    scim_revive_user,
    scim_set_user_attributes,
    scim_set_user_external_id,
    scim_stamp_user_timestamps,
    scim_update_group,
    scim_update_user,
    scim_user_active,
    scim_user_active_map,
    scim_user_attributes_from_account,
    scim_user_groups_map,
    scim_user_manager_display_map,
)
from farna.db.crud.team import get_team_by_name
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.team import Team
from farna.db.rls import set_rls_org
from farna.scim.schema import (
    ENTERPRISE_USER_SCHEMA,
    ENTERPRISE_USER_SCHEMA_URN,
    EXTERNAL_ID_MAX_LENGTH,
    GROUP_SCHEMA,
    LIST_RESPONSE_SCHEMA_URN,
    RESOURCE_TYPE_SCHEMA_URN,
    RESOURCE_TYPES_ENDPOINT,
    SCHEMAS,
    SCIM_PATH_PREFIX,
    SERVICE_PROVIDER_CONFIG_ENDPOINT,
    SERVICE_PROVIDER_CONFIG_SCHEMA_URN,
    UNASSIGNED_ACTIVE,
    UNASSIGNED_DISPLAY_NAME,
    UNASSIGNED_EMAILS,
    UNASSIGNED_NAME,
    UNASSIGNED_NAME_FAMILY,
    UNASSIGNED_NAME_FORMATTED,
    UNASSIGNED_NAME_GIVEN,
    UNASSIGNED_NAME_MIDDLE,
    USER_SCHEMA,
    ScimAttribute,
    ScimSchema,
    assert_renderers,
    attribute_is_unassigned,
    bound_display_name,
    find_schema_by_urn,
    group_member_ref,
    strip_schema_urn_prefix,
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
_REASON_SYSTEM_ADMIN_PROTECTED: Final = "system_admin_protected"
_REASON_LOCAL_ACCOUNT_PROTECTED: Final = "local_account_protected"
#: Human-consumable SCIM help documentation advertised by ServiceProviderConfig.
_SCIM_DOCUMENTATION_URI = "https://farna.dev/docs/scim-provisioning"


# Every SCIM route renders success and failure as ``application/scim+json``;
# each route's handler is wrapped by ``install_scim_error_rendering`` in
# ``farna.api.main`` (where the router is mounted) so an exception raised by
# the handler or any dependency (auth, plan gate, request validation) becomes
# the one SCIM error document.
router = APIRouter(
    prefix=SCIM_PATH_PREFIX,
    tags=["scim"],
    default_response_class=ScimJSONResponse,
)


# ── Helpers ──────────────────────────────────────────────────────────


_LIT_ATTRIBUTES: Final = "attributes"
_LIT_BEFORE: Final = "before"
_LIT_DEPARTMENT: Final = "department"
_LIT_DISPLAY_NAME: Final = "displayName"
_LIT_DIVISION: Final = "division"
_LIT_EMAILS: Final = "emails"
_LIT_EXCLUDED_ATTRIBUTES: Final = "excludedAttributes"
_LIT_FUNCTION: Final = "function"
_LIT_GROUPS_GROUP_ID: Final = "/Groups/{group_id}"
_LIT_LOCATION: Final = "location"
_LIT_OPERATIONS: Final = "Operations"
_LIT_ORGANIZATION: Final = "organization"
_LIT_RESOURCE_TYPE: Final = "resourceType"
_LIT_SCHEMAS: Final = "schemas"
_LIT_SCIM_GROUP: Final = "scim_group"
_LIT_SCIM_GROUP_UPDATED: Final = "scim_group_updated"
_LIT_SCIM_USER: Final = "scim_user"
_LIT_SCIM_USER_UPDATED: Final = "scim_user_updated"
_LIT_SUPPORTED: Final = "supported"
_LIT_USERS_USER_ID: Final = "/Users/{user_id}"
_LIT_USER_NAME: Final = "userName"

_log = logging.getLogger(__name__)


def _user_not_found(user_id: uuid.UUID) -> str:
    return f"User {user_id} not found"


def _group_not_found(group_id: uuid.UUID) -> str:
    return f"Group {group_id} not found"


def _scim_error(status_code: int, detail: str, scim_type: str | None = None) -> HTTPException:
    """Build the one SCIM error exception the route wrapper renders.

    The envelope comes from the shared :func:`scim_error_body` builder so the
    route layer and the renderer cannot drift. ``scim_type`` is the RFC 7644
    keyword (``invalidFilter``, ``noTarget`` ...) where the failure names one;
    the wrapper fills a status-appropriate default when it is omitted.
    """
    return HTTPException(
        status_code=status_code,
        detail=scim_error_body(status_code, detail, scim_type),
    )


def _filter_expression(raw: str | None, parser: Callable[[str], ColumnElement[bool]]) -> ColumnElement[bool] | None:
    """Parse a SCIM ``filter`` query param into a SQL predicate, or ``None``.

    A malformed or unsupported filter is a ``400`` ``invalidFilter`` (RFC 7644
    sections 3.4.2.2 and 3.12) — it must never reach the database and never
    surface as a 500. Parsing happens before the request's transaction opens, so
    a bad filter costs no database work. ``None`` (the parameter is absent) means
    no filter; an empty string is present-but-invalid and is rejected by the
    parser.
    """
    if raw is None:
        return None
    try:
        return parser(raw)
    except ScimFilterError as exc:
        raise _scim_error(status.HTTP_400_BAD_REQUEST, str(exc), SCIM_TYPE_INVALID_FILTER) from None


#: The advertised ``filter.maxResults`` and the server-enforced page bound.
_SCIM_MAX_RESULTS: Final = 100


def _reject_unsupported_sorting(sort_by: str | None, sort_order: str | None) -> None:
    """Refuse sorting parameters the server advertises as unsupported (AC7).

    ``ServiceProviderConfig`` declares ``sort.supported = false``; ignoring a
    client's ``sortBy``/``sortOrder`` would still answer 200 and make the
    discovery document untruthful, so the request gets a SCIM 400 instead.
    """
    if sort_by is not None or sort_order is not None:
        raise _scim_error(
            status.HTTP_400_BAD_REQUEST,
            "Sorting is not supported (ServiceProviderConfig advertises sort.supported=false)",
            SCIM_TYPE_INVALID_VALUE,
        )


def _reject_conditional_request(request: Request) -> None:
    """Refuse conditional headers the server advertises as unsupported (AC7).

    ``ServiceProviderConfig`` declares ``etag.supported = false`` and resources
    omit ``meta.version``, so no ``If-Match``/``If-None-Match`` value can ever
    match. A request carrying one is refused with a SCIM 412 instead of being
    silently applied.
    """
    if request.headers.get("if-match") is not None or request.headers.get("if-none-match") is not None:
        raise _scim_error(
            status.HTTP_412_PRECONDITION_FAILED,
            "Conditional requests are not supported (ServiceProviderConfig advertises etag.supported=false)",
        )


def _normalize_pagination(start_index: int, count: int) -> tuple[int, int]:
    """Apply RFC 7644 section 3.4.2.4 adjustment rules for bad pagination input.

    ``startIndex`` below 1 is interpreted as 1; ``count`` above the advertised
    maximum is adjusted to ``maxResults`` (100); a negative ``count`` is
    interpreted as 0; ``count=0`` is accepted and returns no resources while
    still reporting ``totalResults``.
    """
    normalized_start = max(start_index, 1)
    normalized_count = min(max(count, 0), _SCIM_MAX_RESULTS)
    return normalized_start, normalized_count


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
        raise _scim_error(status.HTTP_404_NOT_FOUND, _user_not_found(user_id))
    return account


def _refuse_system_admin_mutation(request: Request, account: Account) -> None:
    """Refuse (403, audited) a SCIM write to a system admin account.

    The account stays readable; only its changes, deactivation and deletion are
    refused.
    """
    if scim_is_system_admin(account):
        bind_audit_resource(request, account.id)
        bind_audit_reason(request, _REASON_SYSTEM_ADMIN_PROTECTED)
        raise _scim_error(status.HTTP_403_FORBIDDEN, f"User {account.id} cannot be modified through SCIM")


def _refuse_user_create(request: Request, account: Account, reason: str, user_name: str) -> HTTPException:
    """Publish the audit reason and return the generic create-collision 409."""
    bind_audit_resource(request, account.id)
    bind_audit_reason(request, reason)
    return _user_create_collision_error(user_name)


def _invalid_group_member_error(value: str) -> HTTPException:
    """The one 400 ``invalidValue`` every rejected SCIM group member returns.

    The detail names the offending client-supplied value and nothing about why
    it was refused, so a break-glass or service-principal member is
    indistinguishable from an unknown or foreign one.
    """
    return _scim_error(
        status.HTTP_400_BAD_REQUEST,
        f"Invalid member value '{value}'",
        SCIM_TYPE_INVALID_VALUE,
    )


async def _resolve_group_member_ids(
    session: AsyncSession,
    org_id: uuid.UUID,
    member_values: Sequence[str],
) -> list[uuid.UUID]:
    """Strictly resolve every requested SCIM group member ref in *org_id*.

    FAR-3230: the single member-resolution path shared by group create, replace
    and PATCH add. A ref is accepted only when it is a valid UUID for a live
    human account whose membership in the caller's organisation is live
    (non-tombstoned), and that is neither a service principal nor break-glass.
    Every requested ref is validated BEFORE any caller mutates the group, so a
    mixed valid/invalid request adds none and answers 400 ``invalidValue``.

    Duplicates are collapsed preserving first-seen order. The role is always
    the CRUD default (``viewer``); no caller supplies one.
    """
    resolved: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw_value in member_values:
        try:
            member_id = uuid.UUID(raw_value)
        except (ValueError, AttributeError, TypeError):
            raise _invalid_group_member_error(raw_value) from None
        user = await scim_get_user(session, org_id, member_id, live_only=True)
        if user is None or is_service_account(user) or _is_break_glass(user):
            raise _invalid_group_member_error(raw_value)
        if member_id not in seen:
            seen.add(member_id)
            resolved.append(member_id)
    return resolved


async def _assert_user_create_allowed(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    user_name: str,
) -> None:
    """Refuse a SCIM user create that collides with a protected existing account.

    A break-glass or system admin collision must neither re-activate nor
    disclose the account: it gets the same 409 an ordinary existing account
    gets, with no mutation. So does a local-password account that is not a
    member of this org, which SCIM never adopts. A visible membership (live or
    deactivated ``active=false``, i.e. not SCIM-deleted) in this org is also a
    409. All use the identical message (:func:`_user_create_collision_error`), so the response
    never reveals which kind of collision occurred. Read-only: no row is
    written here.
    """
    existing = await get_account_by_email(session, user_name)
    if existing is None:
        return
    # Server-side audit only: the reason and target never reach the client.
    if _is_break_glass(existing):
        raise _refuse_user_create(request, existing, _REASON_BREAK_GLASS_PROTECTED, user_name)
    if scim_is_system_admin(existing):
        raise _refuse_user_create(request, existing, _REASON_SYSTEM_ADMIN_PROTECTED, user_name)
    membership = await get_membership_by_account_and_org(session, existing.id, org_id)
    if membership is None and scim_has_local_password(existing):
        raise _refuse_user_create(request, existing, _REASON_LOCAL_ACCOUNT_PROTECTED, user_name)
    if membership is not None and not scim_membership_is_deleted(membership):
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
    locked_memberships = await lock_scim_target_memberships(session, user_id=user_id)
    deactivation_org_ids = {locked.organisation_id for locked in locked_memberships if locked.deactivated_at is None}
    deactivation_org_ids.add(org_id)
    await acquire_last_admin_org_locks(session, sorted(deactivation_org_ids))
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
        raise _scim_error(status.HTTP_404_NOT_FOUND, _user_not_found(user_id))
    return account


@dataclass(frozen=True, slots=True)
class _UserContext:
    """Everything a User attribute renderer may read (no I/O)."""

    schema: ScimSchema
    account: Account
    base_url: str
    active: bool
    external_id: str | None
    attributes: ScimUserAttributes
    groups: tuple[ScimGroupRef, ...] = ()
    manager_display_name: str | None = None


@dataclass(frozen=True, slots=True)
class _GroupContext:
    """Everything a Group attribute renderer may read (no I/O)."""

    schema: ScimSchema
    group: Team
    members: list[dict[str, str]]
    base_url: str
    external_id: str | None


#: Renderer sentinel: an attribute with no server-side value is omitted from the
#: resource rather than rendered as null (RFC 7643 optional attributes).
_OMIT: Final = object()


def _datetime_attr(resource: object, attribute: str) -> datetime | None:
    value = getattr(resource, attribute, None)
    return value if isinstance(value, datetime) else None


def _latest_datetime(*values: datetime | None) -> datetime | None:
    """The latest of the supplied timestamps, ignoring absent (non-datetime) ones."""
    latest: datetime | None = None
    for value in values:
        if value is not None and (latest is None or value > latest):
            latest = value
    return latest


def _render_meta(schema: ScimSchema, base_url: str, resource: Account | Team) -> dict[str, object]:
    """Render ``meta`` from the schema's own declared sub-attributes.

    For a User resource created/lastModified are the latest of the
    membership-stamped timestamps and the account timestamps: SCIM attribute
    writes live on the membership row, while a userName/name write updates the
    account row, and a PATCH may touch either. Both are populated on load or
    re-stamped after a mutation so an expired ORM column is never lazy-loaded
    on an autobegin-disabled AsyncSession. No entity tag is issued (version is
    not rendered and ServiceProviderConfig reports etag unsupported).
    """
    created = _latest_datetime(
        _datetime_attr(resource, "scim_created_at"),
        _datetime_attr(resource, "created_at"),
    )
    updated = _latest_datetime(
        _datetime_attr(resource, "scim_updated_at"),
        _datetime_attr(resource, "updated_at"),
    )
    values: dict[str, object] = {
        _LIT_RESOURCE_TYPE: schema.resource_type,
        "created": created.isoformat() if created else "",
        "lastModified": updated.isoformat() if updated else "",
        _LIT_LOCATION: f"{base_url}{schema.endpoint}/{resource.id}",
    }
    return {sub.name: values[sub.name] for sub in schema.find("meta").sub_attributes if sub.implemented}


def _is_unassigned(context: _UserContext, name: str) -> bool:
    return attribute_is_unassigned(context.attributes.unassigned, name)


def _render_display_name(context: _UserContext) -> object:
    """Render ``displayName``: stored value, else account display name, or omitted when unassigned."""
    if _is_unassigned(context, UNASSIGNED_DISPLAY_NAME):
        return _OMIT
    if context.attributes.display_name is not None:
        return context.attributes.display_name
    display_name = context.account.display_name
    return display_name if display_name is not None else _OMIT


def _name_part_or_none(context: _UserContext, marker: str, value: str | None) -> str | None:
    if _is_unassigned(context, marker):
        return None
    return value


def _stored_name_values(context: _UserContext) -> dict[str, object]:
    attributes = context.attributes
    given = _name_part_or_none(context, UNASSIGNED_NAME_GIVEN, attributes.name_given or "")
    middle = _name_part_or_none(context, UNASSIGNED_NAME_MIDDLE, attributes.name_middle)
    family = _name_part_or_none(context, UNASSIGNED_NAME_FAMILY, attributes.name_family or "")
    derived = " ".join(part for part in (given, family) if part)
    source = attributes.name_formatted if attributes.name_formatted is not None else derived
    formatted = _name_part_or_none(context, UNASSIGNED_NAME_FORMATTED, source)
    return {
        SCIM_KEY_FORMATTED: formatted,
        SCIM_KEY_GIVEN_NAME: given,
        SCIM_KEY_MIDDLE_NAME: middle,
        SCIM_KEY_FAMILY_NAME: family,
    }


def _account_name_values(context: _UserContext) -> dict[str, object]:
    display_name = context.account.display_name
    parts = (display_name or "").split(" ")
    given_value = parts[0] if display_name else ""
    family_value = " ".join(parts[1:]) if len(parts) > 1 else ""
    return {
        SCIM_KEY_FORMATTED: _name_part_or_none(context, UNASSIGNED_NAME_FORMATTED, display_name),
        SCIM_KEY_GIVEN_NAME: _name_part_or_none(context, UNASSIGNED_NAME_GIVEN, given_value),
        SCIM_KEY_MIDDLE_NAME: None,
        SCIM_KEY_FAMILY_NAME: _name_part_or_none(context, UNASSIGNED_NAME_FAMILY, family_value),
    }


def _render_name(context: _UserContext) -> object:
    """Render ``name`` from stored parts (falling back to account display name), or omit when unassigned.

    An explicitly unassigned name sub-attribute renders as null within the
    remaining name object.
    """
    if _is_unassigned(context, UNASSIGNED_NAME):
        return _OMIT
    attributes = context.attributes
    stored = (
        attributes.name_given,
        attributes.name_middle,
        attributes.name_family,
        attributes.name_formatted,
    )
    values = _stored_name_values(context) if any(value is not None for value in stored) else _account_name_values(context)
    return {sub.name: values.get(sub.name) for sub in context.schema.find("name").sub_attributes if sub.implemented}


def _render_emails(context: _UserContext) -> object:
    """Render ``emails``: stored list, derived primary, or omitted when unassigned."""
    if _is_unassigned(context, UNASSIGNED_EMAILS):
        return _OMIT
    emails = context.schema.find(_LIT_EMAILS)
    stored = context.attributes.emails
    if stored:
        rendered: list[dict[str, object]] = []
        for entry in stored:
            if not isinstance(entry, Mapping):
                continue
            entry_value = entry.get("value")
            if not isinstance(entry_value, str) or not entry_value.strip():
                continue
            values: dict[str, object] = {
                "value": entry_value,
                "type": entry.get("type") or "work",
                SCIM_KEY_PRIMARY: bool(entry.get(SCIM_KEY_PRIMARY)),
            }
            rendered.append({sub.name: values.get(sub.name) for sub in emails.sub_attributes if sub.implemented})
        if rendered:
            return rendered
    fallback: dict[str, object] = {"value": context.account.email, "type": "work", SCIM_KEY_PRIMARY: True}
    return [{sub.name: fallback.get(sub.name) for sub in emails.sub_attributes if sub.implemented}]


def _render_active(context: _UserContext) -> object:
    if _is_unassigned(context, UNASSIGNED_ACTIVE):
        return _OMIT
    return context.active


def _render_groups(context: _UserContext) -> list[dict[str, object]]:
    """Render the read-only ``groups`` entries computed from team memberships."""
    groups_attribute = context.schema.find("groups")
    rendered: list[dict[str, object]] = []
    for group in context.groups:
        values: dict[str, object] = {
            "value": str(group.team_id),
            "$ref": f"{context.base_url}{GROUP_SCHEMA.endpoint}/{group.team_id}",
            "display": group.display_name,
        }
        rendered.append({sub.name: values.get(sub.name) for sub in groups_attribute.sub_attributes if sub.implemented})
    return rendered


def _render_manager(context: _UserContext) -> object:
    """Render the enterprise manager value, its User ``$ref`` and resolved displayName."""
    value = context.attributes.manager_value
    if value is None:
        return _OMIT
    manager: dict[str, object] = {
        "value": value,
        "$ref": f"{context.base_url}{USER_SCHEMA.endpoint}/{value}",
    }
    if context.manager_display_name:
        manager[_LIT_DISPLAY_NAME] = context.manager_display_name
    return manager


def _optional_attribute(attribute: str) -> Callable[[Any], object]:
    def _render(context: _UserContext) -> object:
        value = getattr(context.attributes, attribute)
        return value if value is not None else _OMIT

    return _render


#: One renderer per User attribute the registry marks implemented. The
#: coverage check below fails at import if the two ever disagree, so a
#: registry change cannot silently drop an attribute from every response.
_USER_VALUE_RENDERERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        "id": lambda context: str(context.account.id),
        "externalId": lambda context: context.external_id if context.external_id is not None else _OMIT,
        "meta": lambda context: _render_meta(context.schema, context.base_url, context.account),
        _LIT_USER_NAME: lambda context: context.account.email,
        _LIT_DISPLAY_NAME: _render_display_name,
        "name": _render_name,
        _LIT_EMAILS: _render_emails,
        "groups": _render_groups,
        "active": _render_active,
    }
)

_ENTERPRISE_VALUE_RENDERERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        _LIT_DEPARTMENT: _optional_attribute(_LIT_DEPARTMENT),
        _LIT_DIVISION: _optional_attribute(_LIT_DIVISION),
        _LIT_ORGANIZATION: _optional_attribute(_LIT_ORGANIZATION),
        "employeeNumber": _optional_attribute("employee_number"),
        "manager": _render_manager,
    }
)

_GROUP_VALUE_RENDERERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        "id": lambda context: str(context.group.id),
        "externalId": lambda context: context.external_id if context.external_id is not None else _OMIT,
        "meta": lambda context: _render_meta(context.schema, context.base_url, context.group),
        _LIT_DISPLAY_NAME: lambda context: context.group.name,
        "members": lambda context: context.members,
    }
)


def _validate_renderer_coverage() -> None:
    """Fail loudly at import when a declared-implemented attribute has no renderer."""
    assert_renderers(USER_SCHEMA.attributes, _USER_VALUE_RENDERERS)
    assert_renderers(GROUP_SCHEMA.attributes, _GROUP_VALUE_RENDERERS)
    assert_renderers(ENTERPRISE_USER_SCHEMA.attributes, _ENTERPRISE_VALUE_RENDERERS)


_validate_renderer_coverage()


def _render_enterprise_extension(context: _UserContext) -> dict[str, object]:
    """Render the enterprise User extension from its implemented attributes."""
    extension: dict[str, object] = {}
    for attribute in ENTERPRISE_USER_SCHEMA.attributes:
        renderer = _ENTERPRISE_VALUE_RENDERERS.get(attribute.name)
        if renderer is None:
            continue
        value = renderer(context)
        if value is _OMIT:
            continue
        extension[attribute.name] = value
    return extension


def _render_attributes(schema: ScimSchema, context: Any, renderers: Mapping[str, Callable[[Any], object]]) -> dict[str, object]:
    """Build a resource payload from the schema's attribute list.

    An attribute with no renderer (the registry marks it unimplemented) is
    omitted. A renderer may return the ``_OMIT`` sentinel to leave an optional
    attribute out of this particular resource - ``externalId`` when NULL.
    """
    payload: dict[str, object] = {_LIT_SCHEMAS: [schema.urn]}
    for attribute in schema.attributes:
        renderer = renderers.get(attribute.name)
        if renderer is None:
            continue
        value = renderer(context)
        if value is _OMIT:
            continue
        payload[attribute.name] = value
    return payload


_ProjectionPath = tuple[str, ...]
_PROJECTION_CORE_ATTRIBUTES: Final = frozenset({"id", "meta", _LIT_SCHEMAS})
_PROJECTION_DROP: Final = object()


class _ScimProjectionError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _ScimProjection:
    schema: ScimSchema
    extensions: tuple[ScimSchema, ...]
    included: tuple[_ProjectionPath, ...] | None
    excluded: tuple[_ProjectionPath, ...] | None

    def apply(self, payload: Mapping[str, object]) -> dict[str, object]:
        result: dict[str, object] = {}
        retained_extension_urns: set[str] = set()
        for key, value in payload.items():
            if key in _PROJECTION_CORE_ATTRIBUTES:
                result[key] = value
                continue
            extension = find_schema_by_urn(self.extensions, key)
            if extension is not None:
                projected_extension = self._project_extension(extension, value)
                if projected_extension is not None:
                    result[extension.urn] = projected_extension
                    retained_extension_urns.add(extension.urn)
                continue
            try:
                attribute = self.schema.find(key)
            except KeyError:
                result[key] = value
                continue
            projected = self._project_value(attribute, value, (attribute.name,))
            if projected is not _PROJECTION_DROP:
                result[attribute.name] = projected
        schemas = result.get(_LIT_SCHEMAS)
        if isinstance(schemas, list):
            result[_LIT_SCHEMAS] = self._project_schemas(schemas, retained_extension_urns)
        return result

    def _project_schemas(self, schemas: list[object], retained_extension_urns: set[str]) -> list[object]:
        extension_urns = {extension.urn.lower(): extension.urn for extension in self.extensions}
        projected: list[object] = []
        for entry in schemas:
            if isinstance(entry, str):
                matched = extension_urns.get(entry.lower())
                if matched is not None and matched not in retained_extension_urns:
                    continue
            projected.append(entry)
        return projected

    def _project_extension(self, extension: ScimSchema, value: object) -> dict[str, object] | None:
        if not isinstance(value, Mapping):
            return None
        projected: dict[str, object] = {}
        for attribute in extension.attributes:
            if attribute.name not in value:
                continue
            projected_value = self._project_value(attribute, value[attribute.name], (extension.urn, attribute.name))
            if projected_value is not _PROJECTION_DROP:
                projected[attribute.name] = projected_value
        return projected or None

    def _project_value(self, attribute: ScimAttribute, value: object, path: _ProjectionPath) -> object:
        if self._is_excluded(path) or not self._is_included(path):
            return _PROJECTION_DROP
        if not attribute.sub_attributes:
            return value
        if attribute.multi_valued:
            return self._project_multi_valued(attribute, value, path)
        if not isinstance(value, Mapping):
            return value
        return self._project_mapping(attribute, value, path) or _PROJECTION_DROP

    def _project_multi_valued(self, attribute: ScimAttribute, value: object, path: _ProjectionPath) -> object:
        if not isinstance(value, list):
            return value
        entries: list[object] = []
        for entry in value:
            if not isinstance(entry, Mapping):
                entries.append(entry)
                continue
            filtered = self._project_mapping(attribute, entry, path)
            if filtered:
                entries.append(filtered)
        if entries:
            return entries
        return [] if self._is_directly_selected(path) else _PROJECTION_DROP

    def _project_mapping(self, attribute: ScimAttribute, mapping: Mapping[str, object], path: _ProjectionPath) -> dict[str, object]:
        projected: dict[str, object] = {}
        for sub_attribute in attribute.sub_attributes:
            if sub_attribute.name not in mapping:
                continue
            sub_path = (*path, sub_attribute.name)
            value = self._project_value(sub_attribute, mapping[sub_attribute.name], sub_path)
            if value is not _PROJECTION_DROP:
                projected[sub_attribute.name] = value
        return projected

    def _is_included(self, path: _ProjectionPath) -> bool:
        if self.included is None:
            return True
        return any(_path_is_prefix(requested, path) or _path_is_prefix(path, requested) for requested in self.included)

    def _is_excluded(self, path: _ProjectionPath) -> bool:
        if self.excluded is None:
            return False
        return any(_path_is_prefix(excluded_path, path) for excluded_path in self.excluded)

    def _is_directly_selected(self, path: _ProjectionPath) -> bool:
        if self.included is None:
            return True
        return any(_path_is_prefix(requested, path) for requested in self.included)


def _path_is_prefix(prefix: _ProjectionPath, path: _ProjectionPath) -> bool:
    return len(prefix) <= len(path) and path[: len(prefix)] == prefix


def _parse_projection(
    schema: ScimSchema,
    *,
    extensions: Sequence[ScimSchema] = (),
    attributes: str | None = None,
    excluded_attributes: str | None = None,
) -> _ScimProjection | None:
    if attributes is None and excluded_attributes is None:
        return None
    extension_schemas = tuple(extensions)
    included = None if attributes is None else _parse_projection_list(attributes, _LIT_ATTRIBUTES, schema, extension_schemas)
    excluded = None if excluded_attributes is None else _parse_projection_list(excluded_attributes, _LIT_EXCLUDED_ATTRIBUTES, schema, extension_schemas)
    return _ScimProjection(
        schema=schema,
        extensions=extension_schemas,
        included=included,
        excluded=excluded,
    )


def _parse_projection_list(
    raw: str,
    parameter: str,
    schema: ScimSchema,
    extensions: tuple[ScimSchema, ...],
) -> tuple[_ProjectionPath, ...]:
    paths: list[_ProjectionPath] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            raise _ScimProjectionError(f"{parameter} contains an empty attribute path")
        paths.append(_resolve_projection_path(token, schema, extensions))
    return tuple(paths)


def _resolve_projection_path(
    token: str,
    schema: ScimSchema,
    extensions: tuple[ScimSchema, ...],
) -> _ProjectionPath:
    schemas = (schema, *extensions)
    exact = find_schema_by_urn(schemas, token)
    if exact is not None:
        if not exact.extension:
            raise _ScimProjectionError(f"Invalid SCIM attribute path {token!r}")
        return (exact.urn,)
    stripped = strip_schema_urn_prefix(schemas, token)
    if stripped is not None:
        candidate, remainder = stripped
        if not remainder:
            raise _ScimProjectionError(f"Invalid SCIM attribute path {token!r}")
        if candidate.extension:
            return (candidate.urn, *_resolve_relative_path(candidate, remainder, token))
        return _resolve_relative_path(candidate, remainder, token)
    if token.lower() == _LIT_SCHEMAS:
        return (_LIT_SCHEMAS,)
    return _resolve_relative_path(schema, token, token)


def _resolve_relative_path(schema: ScimSchema, relative: str, original: str) -> _ProjectionPath:
    segments = relative.split(".")
    if any(not segment for segment in segments):
        raise _ScimProjectionError(f"Invalid SCIM attribute path {original!r}")
    try:
        attribute = schema.find(relative)
    except KeyError:
        raise _ScimProjectionError(f"Unknown SCIM attribute path {original!r}") from None
    if not attribute.implemented:
        raise _ScimProjectionError(f"Unsupported SCIM attribute path {original!r}")
    path = [attribute.name]
    if len(segments) > 1:
        top = schema.find(segments[0])
        if not top.implemented:
            raise _ScimProjectionError(f"Unsupported SCIM attribute path {original!r}")
        path.insert(0, top.name)
    return tuple(path)


def _scim_projection(
    schema: ScimSchema,
    *,
    extensions: Sequence[ScimSchema] = (),
    attributes: str | None,
    excluded_attributes: str | None,
) -> _ScimProjection | None:
    try:
        return _parse_projection(
            schema,
            extensions=extensions,
            attributes=attributes,
            excluded_attributes=excluded_attributes,
        )
    except _ScimProjectionError as exc:
        raise _scim_error(status.HTTP_400_BAD_REQUEST, str(exc), SCIM_TYPE_INVALID_PATH) from None


def _stored_external_id(resource: object) -> str | None:
    """Read a resource's stored SCIM externalId, tolerating a non-string test double."""
    value = getattr(resource, "scim_external_id", None)
    return value if isinstance(value, str) else None


def _user_to_scim(
    account: Account,
    base_url: str,
    *,
    active: bool | None = None,
    external_id: str | None = None,
    attributes: ScimUserAttributes | None = None,
    groups: list[ScimGroupRef] | None = None,
    manager_display_name: str | None = None,
    projection: _ScimProjection | None = None,
) -> dict[str, object]:
    """Render a SCIM User resource from the schema registry.

    ``active`` is the EFFECTIVE active state: the account-global flag AND a
    live org membership. Every read and mutation path passes it explicitly
    (GET/LIST resolve it from the org membership; create/replace/patch echo the
    just-written membership state); SCIM never writes the account-global flag.
    ``account.active`` remains only as a defensive fallback for a future call
    site that omits the membership state.

    ``external_id`` is the stored membership externalId; ``None`` omits the
    field from the representation.

    The attribute set, the ``schemas`` URN and the ``meta`` shape all come from
    :data:`farna.scim.schema.USER_SCHEMA`; this function only supplies values.
    """
    context = _UserContext(
        schema=USER_SCHEMA,
        account=account,
        base_url=base_url,
        active=account.active if active is None else active,
        external_id=external_id,
        attributes=scim_user_attributes_from_account(account) if attributes is None else attributes,
        groups=tuple(groups or ()),
        manager_display_name=manager_display_name,
    )
    payload = _render_attributes(context.schema, context, _USER_VALUE_RENDERERS)
    extension = _render_enterprise_extension(context)
    if extension:
        payload[ENTERPRISE_USER_SCHEMA_URN] = extension
        payload[_LIT_SCHEMAS] = [context.schema.urn, ENTERPRISE_USER_SCHEMA_URN]
    return payload if projection is None else projection.apply(payload)


def _group_to_scim(
    group: Team,
    members: list[dict[str, str]],
    base_url: str,
    *,
    external_id: str | None = None,
    projection: _ScimProjection | None = None,
) -> dict[str, object]:
    """Render a SCIM Group resource from the schema registry."""
    context = _GroupContext(
        schema=GROUP_SCHEMA,
        group=group,
        members=members,
        base_url=base_url,
        external_id=external_id,
    )
    payload = _render_attributes(context.schema, context, _GROUP_VALUE_RENDERERS)
    return payload if projection is None else projection.apply(payload)


def _get_base_url(settings: Settings) -> str:
    url = get_public_url(settings)
    if not url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SCIM cannot resolve base URL: FARNA_CONTROL_PUBLIC_URL is not configured",
        )
    return url.rstrip("/")


# ── SCIM User attribute payload helpers ──────────────────────────────


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _enterprise_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the enterprise extension object carried under its schema URN."""
    extension = find_attribute_value(payload, ENTERPRISE_USER_SCHEMA_URN)
    return extension if isinstance(extension, Mapping) else {}


def _attributes_from_payload(payload: Mapping[str, Any]) -> ScimUserAttributes:
    """Build the membership-scoped SCIM User attributes from a create/replace payload."""
    name_value = find_attribute_value(payload, "name")
    name = name_value if isinstance(name_value, Mapping) else {}
    enterprise = _enterprise_payload(payload)
    manager = find_attribute_value(enterprise, "manager")
    manager_value = _str_or_none(find_attribute_value(manager, "value")) if isinstance(manager, Mapping) else None
    if manager_value is None and isinstance(manager, Mapping):
        manager_value = manager_value_from_ref(find_attribute_value(manager, "$ref"))
    raw_emails = find_attribute_value(payload, _LIT_EMAILS)
    email_entries = [entry for entry in raw_emails if isinstance(entry, Mapping)] if isinstance(raw_emails, list) else []
    return ScimUserAttributes(
        display_name=_str_or_none(find_attribute_value(payload, _LIT_DISPLAY_NAME)),
        name_given=_str_or_none(find_attribute_value(name, SCIM_KEY_GIVEN_NAME)),
        name_middle=_str_or_none(find_attribute_value(name, SCIM_KEY_MIDDLE_NAME)),
        name_family=_str_or_none(find_attribute_value(name, SCIM_KEY_FAMILY_NAME)),
        name_formatted=_str_or_none(find_attribute_value(name, SCIM_KEY_FORMATTED)),
        emails=normalize_emails(email_entries) or None,
        department=_str_or_none(find_attribute_value(enterprise, _LIT_DEPARTMENT)),
        division=_str_or_none(find_attribute_value(enterprise, _LIT_DIVISION)),
        organization=_str_or_none(find_attribute_value(enterprise, _LIT_ORGANIZATION)),
        employee_number=_str_or_none(find_attribute_value(enterprise, "employeeNumber")),
        manager_value=manager_value,
    )


def _account_display_name(attributes: ScimUserAttributes, user_name: str) -> str:
    """The account-global display name derived from the SCIM displayName/name.

    Every branch is bounded to the ``accounts.display_name`` column width; a
    joined given/family name or a 320-character ``userName`` fallback is
    truncated rather than left to fail as a database DataError.
    """
    if attributes.display_name:
        return bound_display_name(attributes.display_name)
    if attributes.name_formatted:
        return bound_display_name(attributes.name_formatted)
    parts = [part for part in (attributes.name_given, attributes.name_family) if part]
    if parts:
        return bound_display_name(" ".join(parts))
    return bound_display_name(user_name)


def _manager_display_from_map(manager_value: str | None, resolved: Mapping[str, str]) -> str | None:
    """Resolve a stored manager value against the canonical-uuid display map."""
    if not manager_value:
        return None
    try:
        key = str(uuid.UUID(manager_value))
    except ValueError:
        return None
    return resolved.get(key)


async def _drop_user_name_fallback_manager_display_names(
    session: AsyncSession,
    org_id: uuid.UUID,
    manager_map: dict[str, str],
) -> dict[str, str]:
    if not manager_map:
        return manager_map
    manager_ids: list[uuid.UUID] = []
    for value in manager_map:
        try:
            manager_ids.append(uuid.UUID(value))
        except ValueError:
            continue
    if not manager_ids:
        return manager_map
    stmt = (
        select(
            Account.id,
            Account.email,
            Account.display_name,
            OrgMembership.scim_display_name,
            OrgMembership.scim_name_given,
            OrgMembership.scim_name_family,
            OrgMembership.scim_name_formatted,
        )
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.organisation_id == org_id,
            Account.id.in_(manager_ids),
        )
    )
    rows = (await session.execute(stmt)).all()
    for account_id, email, display_name, stored_display, name_given, name_family, name_formatted in rows:
        if isinstance(stored_display, str) and stored_display:
            continue
        if any(isinstance(part, str) and part for part in (name_given, name_family, name_formatted)):
            continue
        if isinstance(email, str) and isinstance(display_name, str) and display_name == bound_display_name(email):
            manager_map.pop(str(account_id), None)
    return manager_map


async def _load_user_projection(
    session: AsyncSession,
    org_id: uuid.UUID,
    account: Account,
    attributes: ScimUserAttributes,
) -> tuple[list[ScimGroupRef], str | None]:
    """Resolve a single user's read-only groups and manager displayName."""
    groups_map = await scim_user_groups_map(session, org_id, [account.id])
    manager_map = await scim_user_manager_display_map(session, org_id, [attributes.manager_value])
    manager_map = await _drop_user_name_fallback_manager_display_names(session, org_id, manager_map)
    return groups_map.get(account.id, []), _manager_display_from_map(attributes.manager_value, manager_map)


async def _load_page_projection(
    session: AsyncSession,
    org_id: uuid.UUID,
    accounts: list[Account],
) -> tuple[dict[uuid.UUID, list[ScimGroupRef]], dict[str, str]]:
    """Bulk-resolve read-only groups and manager displayNames for a page of users."""
    account_ids = [account.id for account in accounts]
    manager_values = [scim_user_attributes_from_account(account).manager_value for account in accounts]
    groups_map = await scim_user_groups_map(session, org_id, account_ids)
    manager_map = await scim_user_manager_display_map(session, org_id, manager_values)
    manager_map = await _drop_user_name_fallback_manager_display_names(session, org_id, manager_map)
    return groups_map, manager_map


# ── Request / Response models ────────────────────────────────────────


_PATCH_REQUEST_KEYS: Mapping[str, str] = MappingProxyType({_LIT_SCHEMAS: _LIT_SCHEMAS, "operations": _LIT_OPERATIONS})
_PATCH_OPERATION_KEYS: Mapping[str, str] = MappingProxyType({"op": "op", "path": "path", "value": "value"})


class ScimName(BaseModel):
    model_config = ConfigDict(extra="allow")

    formatted: str | None = None
    givenName: str | None = None
    middleName: str | None = None
    familyName: str | None = None


class ScimEmail(BaseModel):
    model_config = ConfigDict(extra="allow")

    value: str
    type: str = "work"
    primary: bool = False


class ScimMemberRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    value: str
    type: str = "User"
    ref: str | None = Field(None, alias="$ref")


class ScimUserRequest(BaseModel):
    """A SCIM User create/replace body.

    ``extra="allow"`` keeps attributes outside the declared fields so the
    registry validation can reject a client-supplied readOnly attribute and
    ignore an unknown/unimplemented one instead of losing them to Pydantic.
    ``userName`` is optional here because the registry validation enforces the
    required attribute with the SCIM error envelope. Attribute keys are
    canonicalised case-insensitively (RFC 7643 section 2.1) before validation.
    """

    model_config = ConfigDict(extra="allow")

    schemas: list[str]
    userName: str | None = None
    displayName: str | None = None
    name: ScimName | None = None
    emails: list[ScimEmail] = Field(default_factory=list)
    active: bool = True
    externalId: str | None = Field(default=None, max_length=EXTERNAL_ID_MAX_LENGTH)

    @model_validator(mode=_LIT_BEFORE)
    @classmethod
    def _canonicalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        return canonicalize_resource_payload(data, USER_SCHEMA, extensions=(ENTERPRISE_USER_SCHEMA,))


class ScimGroupRequest(BaseModel):
    """A SCIM Group create/replace body (see :class:`ScimUserRequest`)."""

    model_config = ConfigDict(extra="allow")

    schemas: list[str]
    displayName: str | None = None
    members: list[ScimMemberRef] = Field(default_factory=list)
    externalId: str | None = Field(default=None, max_length=EXTERNAL_ID_MAX_LENGTH)

    @model_validator(mode=_LIT_BEFORE)
    @classmethod
    def _canonicalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        return canonicalize_resource_payload(data, GROUP_SCHEMA)


class ScimPatchOperation(BaseModel):
    op: str
    path: str | None = None
    value: Any = None


class ScimPatchRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    schemas: list[str]
    Operations: list[ScimPatchOperation] = Field(default_factory=list)

    @model_validator(mode=_LIT_BEFORE)
    @classmethod
    def _canonicalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        canonical = canonicalize_named_keys(data, _PATCH_REQUEST_KEYS)
        operations = canonical.get(_LIT_OPERATIONS)
        if isinstance(operations, list):
            canonical[_LIT_OPERATIONS] = [canonicalize_named_keys(item, _PATCH_OPERATION_KEYS) if isinstance(item, Mapping) else item for item in operations]
        return canonical


class ScimListResponse(BaseModel):
    schemas: list[str]
    totalResults: int
    itemsPerPage: int
    startIndex: int
    Resources: list[dict[str, object]]


# ── Discovery helpers ────────────────────────────────────────────────


def _discovery_base_url(settings: Settings) -> str:
    """Return the public base URL for discovery locations (may be empty).

    Discovery must stay reachable even when ``FARNA_CONTROL_PUBLIC_URL`` is not
    configured (ServiceProviderConfig is the capability probe an IdP reads
    first), so an unconfigured install - including one still carrying the
    placeholder ``http://localhost:8000`` default - publishes a relative
    ``meta.location`` rather than failing the whole discovery document.
    """
    if not public_url_is_configured(settings):
        return ""
    return get_public_url(settings).rstrip("/")


def _discovery_location(base_url: str, path: str) -> str:
    """Join the configured base URL with a discovery path, allowing a relative path."""
    return f"{base_url}{path}" if base_url else path


def _schema_list_response(resources: list[dict[str, object]]) -> ScimListResponse:
    """Wrap discovery resources in the RFC 7644 ListResponse envelope."""
    return ScimListResponse(
        schemas=[LIST_RESPONSE_SCHEMA_URN],
        totalResults=len(resources),
        itemsPerPage=len(resources),
        startIndex=1,
        Resources=resources,
    )


def _find_schema(schema_id: str) -> ScimSchema | None:
    """Resolve a schema id (its URN) case-insensitively; None when unknown."""
    lowered = schema_id.lower()
    return next((schema for schema in SCHEMAS if schema.urn.lower() == lowered), None)


def _resource_type_schemas() -> tuple[ScimSchema, ...]:
    """The registry schemas that describe a resource type (extensions excluded)."""
    return tuple(schema for schema in SCHEMAS if schema.resource_type)


def _relative_resource_endpoint(endpoint: str) -> str:
    """Render a resource collection path relative to the SCIM root (RFC 7643 section 6)."""
    prefix = f"{SCIM_PATH_PREFIX}/"
    if not endpoint.startswith(prefix):
        raise ValueError(f"SCIM resource endpoint {endpoint!r} is not under {SCIM_PATH_PREFIX}")
    return endpoint[len(SCIM_PATH_PREFIX) :]


def _resource_type_document(schema: ScimSchema, base_url: str) -> dict[str, object]:
    """Render the RFC 7643 section 6 ResourceType document for one schema."""
    document: dict[str, object] = {
        _LIT_SCHEMAS: [RESOURCE_TYPE_SCHEMA_URN],
        "id": schema.resource_type,
        "name": schema.resource_type,
        "endpoint": _relative_resource_endpoint(schema.endpoint),
        "description": schema.description,
        "schema": schema.urn,
        "meta": {
            _LIT_RESOURCE_TYPE: "ResourceType",
            _LIT_LOCATION: _discovery_location(base_url, f"{RESOURCE_TYPES_ENDPOINT}/{schema.resource_type}"),
        },
    }
    extensions = [{"schema": extension.urn, "required": False} for extension in SCHEMAS if extension.extension and extension.schema_extension_for == schema.resource_type]
    if extensions:
        document["schemaExtensions"] = extensions
    return document


def _find_resource_type(resource_type_id: str) -> ScimSchema | None:
    """Resolve a resource type id/name case-insensitively; None when unknown."""
    lowered = resource_type_id.lower()
    return next((schema for schema in _resource_type_schemas() if schema.resource_type.lower() == lowered), None)


# ── ServiceProviderConfig ────────────────────────────────────────────


@router.get("/ServiceProviderConfig", dependencies=[Depends(require_scim_feature)])
async def get_service_provider_config(
    settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> dict[str, object]:
    base_url = _discovery_base_url(settings)
    return {
        _LIT_SCHEMAS: [SERVICE_PROVIDER_CONFIG_SCHEMA_URN],
        "patch": {_LIT_SUPPORTED: True},
        "bulk": {_LIT_SUPPORTED: False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {_LIT_SUPPORTED: True, "maxResults": 100},
        "changePassword": {_LIT_SUPPORTED: False},
        "sort": {_LIT_SUPPORTED: False},
        "etag": {_LIT_SUPPORTED: False},
        "authenticationSchemes": [
            {
                "name": "Bearer Token",
                "description": "Bearer token from FARNA_CONTROL_SCIM_TOKEN env var",
                "specUri": "https://www.rfc-editor.org/rfc/rfc6750",
                "type": "bearer",
                SCIM_KEY_PRIMARY: True,
            }
        ],
        "documentationUri": _SCIM_DOCUMENTATION_URI,
        "meta": {
            _LIT_RESOURCE_TYPE: "ServiceProviderConfig",
            _LIT_LOCATION: _discovery_location(base_url, SERVICE_PROVIDER_CONFIG_ENDPOINT),
        },
    }


# ── Schema discovery (RFC 7643 section 7) ────────────────────────────


@router.get("/Schemas", dependencies=[Depends(require_scim_feature)])
async def list_schemas(
    settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> ScimListResponse:
    base_url = _discovery_base_url(settings)
    resources = [schema.to_dict(base_url=base_url) for schema in SCHEMAS]
    return _schema_list_response(resources)


@router.get("/Schemas/{schema_id}", dependencies=[Depends(require_scim_feature)])
async def get_schema(
    schema_id: str,
    settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> dict[str, object]:
    schema = _find_schema(schema_id)
    if schema is None:
        raise _scim_error(status.HTTP_404_NOT_FOUND, f"Schema {schema_id} not found", SCIM_TYPE_NO_TARGET)
    return schema.to_dict(base_url=_discovery_base_url(settings))


# ── ResourceType discovery (RFC 7643 section 6) ──────────────────────


@router.get("/ResourceTypes", dependencies=[Depends(require_scim_feature)])
async def list_resource_types(
    settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> ScimListResponse:
    base_url = _discovery_base_url(settings)
    resources = [_resource_type_document(schema, base_url) for schema in _resource_type_schemas()]
    return _schema_list_response(resources)


@router.get("/ResourceTypes/{resource_type_id}", dependencies=[Depends(require_scim_feature)])
async def get_resource_type(
    resource_type_id: str,
    settings: Settings = Depends(get_settings),
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> dict[str, object]:
    schema = _find_resource_type(resource_type_id)
    if schema is None:
        raise _scim_error(
            status.HTTP_404_NOT_FOUND,
            f"ResourceType {resource_type_id} not found",
            SCIM_TYPE_NO_TARGET,
        )
    return _resource_type_document(schema, _discovery_base_url(settings))


@router.post(
    "/.search",
    dependencies=[
        Depends(require_scim_feature),
        Depends(
            audited(
                "scim_search_rejected",
                "scim_resource",
                principal_dep=get_scim_audit_principal,
            ),
        ),
    ],
    status_code=status.HTTP_501_NOT_IMPLEMENTED,
)
async def search_resources(
    _principal: ScimPrincipal = Depends(get_scim_principal),
) -> None:
    """Reject RFC 7644 POST search until the service advertises that operation."""
    raise _scim_error(
        status.HTTP_501_NOT_IMPLEMENTED,
        "SCIM POST /.search is not implemented; use resource GET filters instead",
    )


# ── Users ────────────────────────────────────────────────────────────


@router.get(
    "/Users",
    dependencies=[Depends(require_scim_feature), Depends(_reject_conditional_request)],
)
async def list_users(
    filter: str | None = Query(None),
    sort_by: str | None = Query(None, alias="sortBy"),
    sort_order: str | None = Query(None, alias="sortOrder"),
    start_index: int = Query(1, alias="startIndex"),
    count: int = Query(20),
    attributes_query: str | None = Query(None, alias=_LIT_ATTRIBUTES),
    excluded_attributes: str | None = Query(None, alias=_LIT_EXCLUDED_ATTRIBUTES),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> ScimListResponse:
    _reject_unsupported_sorting(sort_by, sort_order)
    start_index, count = _normalize_pagination(start_index, count)
    filter_expression = _filter_expression(filter, parse_user_filter)
    projection = _scim_projection(
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
        attributes=attributes_query,
        excluded_attributes=excluded_attributes,
    )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            accounts, total = await scim_list_users(
                session,
                principal.organisation_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
            active_by_account = await scim_user_active_map(
                session,
                principal.organisation_id,
                [a.id for a in accounts],
            )
            # FAR-3227: read-only groups and manager displayName are resolved
            # for the whole page in bulk queries, never one lookup per user.
            groups_by_account, manager_display_by_id = await _load_page_projection(
                session,
                principal.organisation_id,
                accounts,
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
    resources: list[dict[str, object]] = []
    for account in accounts:
        attributes = scim_user_attributes_from_account(account)
        resources.append(
            _user_to_scim(
                account,
                base_url,
                active=active_by_account.get(account.id, False),
                external_id=_stored_external_id(account),
                attributes=attributes,
                groups=groups_by_account.get(account.id, []),
                manager_display_name=_manager_display_from_map(attributes.manager_value, manager_display_by_id),
                projection=projection,
            )
        )
    return ScimListResponse(
        schemas=[LIST_RESPONSE_SCHEMA_URN],
        totalResults=total,
        itemsPerPage=len(resources),
        startIndex=start_index,
        Resources=resources,
    )


@dataclass(frozen=True, slots=True)
class _UserCreateOutcome:
    """Result of resolving or creating a SCIM User inside its transaction."""

    account: Account
    active: bool
    idempotent: bool
    groups: tuple[ScimGroupRef, ...] = ()
    manager_display_name: str | None = None


async def _resolve_external_id_user(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    external_id: str | None,
    user_name: str,
) -> Account | None:
    """Resolve a User by externalId, refusing an undisclosable owner as a generic 409."""
    if external_id is None:
        return None
    account = await scim_get_user_by_external_id(session, org_id, external_id)
    if account is None:
        return None
    if is_service_account(account) or _is_break_glass(account):
        bind_audit_resource(request, account.id)
        if _is_break_glass(account):
            bind_audit_reason(request, _REASON_BREAK_GLASS_PROTECTED)
        raise _user_create_collision_error(user_name)
    return account


async def _revive_tombstoned_external_id_user(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimUserRequest,
    existing: Account,
    user_name: str,
    attributes: ScimUserAttributes,
) -> Account:
    """Revive the SCIM-deleted membership that already owns ``req.externalId``.

    FAR-3549: clearing both markers makes the resource readable again. The
    member keeps its role and identity row; its userName/display name are
    updated from the re-push. A collision with a different protected or visible
    account still returns the generic 409.
    """
    # The externalId owner may not be the account that holds ``user_name``.
    if scim_is_system_admin(existing):
        raise _refuse_user_create(request, existing, _REASON_SYSTEM_ADMIN_PROTECTED, user_name)
    await _assert_user_create_allowed(session, request, org_id, user_name)
    account = await scim_revive_user(
        session,
        existing,
        org_id=org_id,
        email=user_name,
        display_name=_account_display_name(attributes, user_name),
        active=req.active,
        external_id=req.externalId,
    )
    membership = await scim_set_user_attributes(
        session,
        org_id=org_id,
        account_id=account.id,
        attributes=attributes,
    )
    scim_stamp_user_timestamps(account, membership)
    return account


def _account_is_scim_deleted(account: Account) -> bool:
    return getattr(account, "scim_membership_scim_deleted", False) is True and getattr(account, "scim_membership_deactivated", False) is True


async def _resolve_existing_user_for_create(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimUserRequest,
    existing: Account,
    user_name: str,
    attributes: ScimUserAttributes,
) -> _UserCreateOutcome:
    """Return an existing visible User idempotently, or revive a SCIM-deleted one.

    FAR-3549: a SCIM-deleted membership is absent and must be revived (both
    markers cleared). A visible membership — live or deactivated
    (``active=false``) — is an existing resource, so the POST answers 200
    unchanged (no state change, no success audit event).
    """
    deleted = _account_is_scim_deleted(existing)
    if not deleted:
        await scim_load_user_profile(session, org_id, existing)
        active = await scim_user_active(session, org_id, existing.id)
        return _UserCreateOutcome(account=existing, active=active, idempotent=True)
    account = await _revive_tombstoned_external_id_user(session, request, org_id, req, existing, user_name, attributes)
    active = await scim_user_active(session, org_id, account.id)
    return _UserCreateOutcome(account=account, active=active, idempotent=False)


async def _create_new_scim_user(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimUserRequest,
    user_name: str,
    attributes: ScimUserAttributes,
) -> _UserCreateOutcome:
    """Create a new User after the collision guard, echoing its membership state."""
    await _assert_user_create_allowed(session, request, org_id, user_name)
    account = await scim_create_user(
        session,
        org_id=org_id,
        email=user_name,
        display_name=_account_display_name(attributes, user_name),
        active=req.active,
        external_id=req.externalId,
    )
    membership = await scim_set_user_attributes(
        session,
        org_id=org_id,
        account_id=account.id,
        attributes=attributes,
    )
    scim_stamp_user_timestamps(account, membership)
    active = await scim_user_active(session, org_id, account.id)
    return _UserCreateOutcome(account=account, active=active, idempotent=False)


async def _create_or_resolve_user(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimUserRequest,
    user_name: str,
    attributes: ScimUserAttributes,
) -> _UserCreateOutcome:
    """Create or idempotently resolve a SCIM User, auditing a real create.

    The success event is written INSIDE this transaction so a forced append
    failure rolls the provisioning change back.
    """
    existing = await _resolve_external_id_user(session, request, org_id, req.externalId, user_name)
    if existing is not None:
        outcome = await _resolve_existing_user_for_create(session, request, org_id, req, existing, user_name, attributes)
    else:
        outcome = await _create_new_scim_user(session, request, org_id, req, user_name, attributes)
    if not outcome.idempotent:
        await append_machine_audit_event(
            session,
            request=request,
            organisation_id=org_id,
            event_type="scim_user_created",
            resource_type=_LIT_SCIM_USER,
            resource_id=outcome.account.id,
            channel=_SCIM_AUDIT_CHANNEL,
        )
    effective_attributes = scim_user_attributes_from_account(outcome.account) if outcome.idempotent else attributes
    groups, manager_display_name = await _load_user_projection(session, org_id, outcome.account, effective_attributes)
    return _UserCreateOutcome(
        account=outcome.account,
        active=outcome.active,
        idempotent=outcome.idempotent,
        groups=tuple(groups),
        manager_display_name=manager_display_name,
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
        Depends(_reject_conditional_request),
        Depends(
            audited(
                "scim_user_created",
                _LIT_SCIM_USER,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def create_user(
    req: ScimUserRequest,
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    payload = req.model_dump()
    validate_resource_request(USER_SCHEMA, payload)
    user_name = str(find_attribute_value(payload, _LIT_USER_NAME))
    attributes = _attributes_from_payload(payload)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            outcome = await _create_or_resolve_user(session, request, principal.organisation_id, req, user_name, attributes)
    except HTTPException:
        _log.warning("SCIM create_user: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_CREATE_USER)
        _log.warning("SCIM create_user: duplicate key violation")
        raise _user_create_collision_error(user_name) from None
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

    if outcome.idempotent:
        response.status_code = status.HTTP_200_OK
    return _user_to_scim(
        outcome.account,
        _get_base_url(settings),
        active=outcome.active,
        external_id=req.externalId,
        attributes=None if outcome.idempotent else attributes,
        groups=list(outcome.groups),
        manager_display_name=outcome.manager_display_name,
    )


@router.get(
    _LIT_USERS_USER_ID,
    dependencies=[Depends(require_scim_feature), Depends(_reject_conditional_request)],
)
async def get_user(
    user_id: uuid.UUID,
    request: Request,
    attributes_query: str | None = Query(None, alias=_LIT_ATTRIBUTES),
    excluded_attributes: str | None = Query(None, alias=_LIT_EXCLUDED_ATTRIBUTES),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    projection = _scim_projection(
        USER_SCHEMA,
        extensions=(ENTERPRISE_USER_SCHEMA,),
        attributes=attributes_query,
        excluded_attributes=excluded_attributes,
    )
    external_id: str | None = None
    user_attributes: ScimUserAttributes | None = None
    groups: list[ScimGroupRef] = []
    manager_display_name: str | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            if account is not None:
                account = _require_human_scim_user(account, user_id, request)
                active = await scim_user_active(session, principal.organisation_id, user_id)
                external_id = _stored_external_id(account)
                user_attributes = scim_user_attributes_from_account(account)
                groups, manager_display_name = await _load_user_projection(
                    session,
                    principal.organisation_id,
                    account,
                    user_attributes,
                )
            else:
                active = False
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

    return _user_to_scim(
        account,
        _get_base_url(settings),
        active=active,
        external_id=external_id,
        attributes=user_attributes,
        groups=groups,
        manager_display_name=manager_display_name,
        projection=projection,
    )


@router.put(
    _LIT_USERS_USER_ID,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                _LIT_SCIM_USER_UPDATED,
                _LIT_SCIM_USER,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
    payload = req.model_dump()
    validate_resource_request(USER_SCHEMA, payload)
    user_name = str(find_attribute_value(payload, _LIT_USER_NAME))
    attributes = _attributes_from_payload(payload)
    active: bool | None = None
    groups: list[ScimGroupRef] = []
    manager_display_name: str | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, user_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            account = _require_human_scim_user(account, user_id, request)
            _refuse_system_admin_mutation(request, account)

            if not req.active:
                account = await _deactivate_scim_user(session, principal.organisation_id, user_id)
            else:
                display_name = _account_display_name(attributes, user_name)
                account = await scim_update_user(
                    session,
                    account,
                    org_id=principal.organisation_id,
                    email=user_name,
                    display_name=display_name,
                    active=req.active,
                )
            # FAR-3226: PUT is a full replacement, so an absent externalId clears
            # the stored value (NULL); a supplied one replaces it.
            await scim_set_user_external_id(
                session,
                org_id=principal.organisation_id,
                account_id=account.id,
                external_id=req.externalId,
            )
            membership = await scim_set_user_attributes(
                session,
                org_id=principal.organisation_id,
                account_id=account.id,
                attributes=attributes,
            )
            scim_stamp_user_timestamps(account, membership)
            active = await scim_user_active(session, principal.organisation_id, account.id)
            groups, manager_display_name = await _load_user_projection(
                session,
                principal.organisation_id,
                account,
                attributes,
            )
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type=_LIT_SCIM_USER_UPDATED,
                resource_type=_LIT_SCIM_USER,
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

    return _user_to_scim(
        account,
        _get_base_url(settings),
        active=active,
        external_id=req.externalId,
        attributes=attributes,
        groups=groups,
        manager_display_name=manager_display_name,
    )


@router.patch(
    _LIT_USERS_USER_ID,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                _LIT_SCIM_USER_UPDATED,
                _LIT_SCIM_USER,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
    validate_patch_schemas(req.schemas)
    active: bool | None = None
    external_id: str | None = None
    user_attributes: ScimUserAttributes | None = None
    groups: list[ScimGroupRef] = []
    manager_display_name: str | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, user_id)
            account = await scim_get_user(session, principal.organisation_id, user_id)
            account = _require_human_scim_user(account, user_id, request)
            _refuse_system_admin_mutation(request, account)
            external_id = _stored_external_id(account)

            outcome = apply_user_patch_operations(
                account,
                USER_SCHEMA,
                req.Operations,
                extensions=(ENTERPRISE_USER_SCHEMA,),
                resource_id=user_id,
            )
            pending_attributes = scim_user_attributes_from_account(account)
            if outcome.deactivate_requested:
                account = await _deactivate_scim_user(session, principal.organisation_id, user_id)
            elif outcome.activate_requested:
                account = await scim_update_user(
                    session,
                    account,
                    org_id=principal.organisation_id,
                    active=True,
                )
            else:
                await session.flush()
            await scim_mark_user_managed(session, org_id=principal.organisation_id, account_id=account.id)
            if outcome.external_id_changed:
                await scim_set_user_external_id(
                    session,
                    org_id=principal.organisation_id,
                    account_id=account.id,
                    external_id=outcome.external_id,
                )
                external_id = outcome.external_id
            if outcome.attributes_changed:
                membership = await scim_set_user_attributes(
                    session,
                    org_id=principal.organisation_id,
                    account_id=account.id,
                    attributes=pending_attributes,
                )
                scim_stamp_user_timestamps(account, membership)
            # Populate the onupdate account timestamps, then re-stamp the
            # membership timestamps after whatever mutation ran (userName,
            # externalId, active, inactive, or the SCIM attributes) so the
            # response meta.lastModified advances and matches the next GET.
            await session.refresh(account)
            await scim_refresh_user_timestamps(
                session,
                org_id=principal.organisation_id,
                account=account,
            )
            user_attributes = pending_attributes
            groups, manager_display_name = await _load_user_projection(
                session,
                principal.organisation_id,
                account,
                user_attributes,
            )
            active = await scim_user_active(session, principal.organisation_id, account.id)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type=_LIT_SCIM_USER_UPDATED,
                resource_type=_LIT_SCIM_USER,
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

    return _user_to_scim(
        account,
        _get_base_url(settings),
        active=active,
        external_id=external_id,
        attributes=user_attributes,
        groups=groups,
        manager_display_name=manager_display_name,
    )


@router.delete(
    _LIT_USERS_USER_ID,
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                "scim_user_deleted",
                _LIT_SCIM_USER,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
            account = await scim_get_user(session, principal.organisation_id, user_id, include_deleted=True)
            account = _require_human_scim_user(account, user_id, request)
            if _account_is_scim_deleted(account):
                deleted = True
            else:
                _refuse_system_admin_mutation(request, account)
                locked_memberships = await lock_scim_target_memberships(session, user_id=user_id)
                deactivation_org_ids = {locked.organisation_id for locked in locked_memberships if locked.deactivated_at is None}
                deactivation_org_ids.add(principal.organisation_id)
                await acquire_last_admin_org_locks(session, sorted(deactivation_org_ids))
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
                        resource_type=_LIT_SCIM_USER,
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
        raise _scim_error(status.HTTP_404_NOT_FOUND, _user_not_found(user_id))


# ── Groups ───────────────────────────────────────────────────────────


@router.get(
    "/Groups",
    dependencies=[Depends(require_scim_feature), Depends(_reject_conditional_request)],
)
async def list_groups(
    filter: str | None = Query(None),
    sort_by: str | None = Query(None, alias="sortBy"),
    sort_order: str | None = Query(None, alias="sortOrder"),
    start_index: int = Query(1, alias="startIndex"),
    count: int = Query(20),
    attributes_query: str | None = Query(None, alias=_LIT_ATTRIBUTES),
    excluded_attributes: str | None = Query(None, alias=_LIT_EXCLUDED_ATTRIBUTES),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> ScimListResponse:
    _reject_unsupported_sorting(sort_by, sort_order)
    start_index, count = _normalize_pagination(start_index, count)
    filter_expression = _filter_expression(filter, parse_group_filter)
    projection = _scim_projection(
        GROUP_SCHEMA,
        attributes=attributes_query,
        excluded_attributes=excluded_attributes,
    )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            groups, total = await scim_list_groups(
                session,
                principal.organisation_id,
                filter_expression=filter_expression,
                start_index=start_index,
                count=count,
            )
            base_url = _get_base_url(settings)
            resources: list[dict[str, object]] = []
            for g in groups:
                memberships = await scim_list_group_members(session, g.id)
                members = [group_member_ref(str(m.account_id), base_url) for m in memberships]
                resources.append(_group_to_scim(g, members, base_url, external_id=_stored_external_id(g), projection=projection))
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
        itemsPerPage=len(resources),
        startIndex=start_index,
        Resources=resources,
    )


@dataclass(frozen=True, slots=True)
class _GroupCreateOutcome:
    """Result of resolving or creating a SCIM Group inside its transaction."""

    team: Team
    idempotent: bool
    member_ids: list[uuid.UUID]


async def _resolve_external_id_group(
    session: AsyncSession,
    org_id: uuid.UUID,
    external_id: str | None,
) -> Team | None:
    """Resolve a Group by externalId, or ``None`` when absent or deleted."""
    if external_id is None:
        return None
    return await scim_get_group_by_external_id(session, org_id, external_id)


async def _resolve_group_creator_id(session: AsyncSession, org_id: uuid.UUID) -> uuid.UUID | None:
    """Pick the first org member's account as the group's ``created_by``.

    SCIM does not carry a "creator" concept, so the first org member (or no
    creator when none resolves) is used, matching the historic behaviour.
    """
    org_memberships = await list_memberships_for_org(session, org_id)
    if not org_memberships:
        return None
    first_account = await get_account_by_id(session, org_memberships[0].account_id)
    if first_account is None:
        return None
    return first_account.id


async def _create_new_scim_group(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimGroupRequest,
    display_name: str,
) -> tuple[Team, list[uuid.UUID]]:
    """Create a new Group after the displayName guard and audit it."""
    existing = await get_team_by_name(session, org_id, display_name)
    if existing is not None:
        raise _scim_error(
            status.HTTP_409_CONFLICT,
            f"Group with displayName {display_name} already exists",
        )
    member_ids = await _resolve_group_member_ids(
        session,
        org_id,
        [ref.value for ref in req.members],
    )
    creator_id = await _resolve_group_creator_id(session, org_id)
    team = await scim_create_group(
        session,
        org_id=org_id,
        display_name=display_name,
        account_id=creator_id,
        external_id=req.externalId,
    )
    for member_id in member_ids:
        await scim_add_group_member(
            session,
            org_id=org_id,
            team_id=team.id,
            user_id=member_id,
        )
    await append_machine_audit_event(
        session,
        request=request,
        organisation_id=org_id,
        event_type="scim_group_created",
        resource_type=_LIT_SCIM_GROUP,
        resource_id=team.id,
        channel=_SCIM_AUDIT_CHANNEL,
    )
    return team, list(member_ids)


async def _create_or_resolve_group(
    session: AsyncSession,
    request: Request,
    org_id: uuid.UUID,
    req: ScimGroupRequest,
    display_name: str,
) -> _GroupCreateOutcome:
    """Resolve a Group by externalId (idempotent) or create a new one."""
    existing = await _resolve_external_id_group(session, org_id, req.externalId)
    if existing is not None:
        memberships = await scim_list_group_members(session, existing.id)
        return _GroupCreateOutcome(
            team=existing,
            idempotent=True,
            member_ids=[membership.account_id for membership in memberships],
        )
    team, member_ids = await _create_new_scim_group(session, request, org_id, req, display_name)
    return _GroupCreateOutcome(team=team, idempotent=False, member_ids=member_ids)


# Group membership drives org role assignment via the provider's group
# mappings — same fail-closed rationale as the user mutations above.
@router.post(
    "/Groups",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                "scim_group_created",
                _LIT_SCIM_GROUP,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
async def create_group(
    req: ScimGroupRequest,
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    payload = req.model_dump()
    validate_resource_request(GROUP_SCHEMA, payload)
    display_name = str(find_attribute_value(payload, _LIT_DISPLAY_NAME))
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            outcome = await _create_or_resolve_group(session, request, principal.organisation_id, req, display_name)
    except HTTPException:
        _log.warning("SCIM create_group: re-raising HTTPException")
        raise
    except IntegrityError:
        _log.exception(_CODE_SCIM_CREATE_GROUP)
        _log.warning("SCIM create_group: duplicate key violation")
        raise _scim_error(
            status.HTTP_409_CONFLICT,
            f"Group with displayName {display_name} already exists",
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
    if outcome.idempotent:
        response.status_code = status.HTTP_200_OK
    members = [group_member_ref(str(member_id), base_url) for member_id in outcome.member_ids]
    return _group_to_scim(outcome.team, members, base_url, external_id=req.externalId)


@router.get(
    _LIT_GROUPS_GROUP_ID,
    dependencies=[Depends(require_scim_feature), Depends(_reject_conditional_request)],
)
async def get_group(
    group_id: uuid.UUID,
    attributes_query: str | None = Query(None, alias=_LIT_ATTRIBUTES),
    excluded_attributes: str | None = Query(None, alias=_LIT_EXCLUDED_ATTRIBUTES),
    settings: Settings = Depends(get_settings),
    principal: ScimPrincipal = Depends(get_scim_principal),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, object]:
    projection = _scim_projection(
        GROUP_SCHEMA,
        attributes=attributes_query,
        excluded_attributes=excluded_attributes,
    )
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, _group_not_found(group_id))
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

    return _group_to_scim(group, members, base_url, external_id=_stored_external_id(group), projection=projection)


@router.put(
    _LIT_GROUPS_GROUP_ID,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                _LIT_SCIM_GROUP_UPDATED,
                _LIT_SCIM_GROUP,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
    payload = req.model_dump()
    validate_resource_request(GROUP_SCHEMA, payload)
    display_name = str(find_attribute_value(payload, _LIT_DISPLAY_NAME))
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, group_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, _group_not_found(group_id))

            member_ids = await _resolve_group_member_ids(
                session,
                principal.organisation_id,
                [ref.value for ref in req.members],
            )
            await scim_update_group(
                session,
                group,
                name=display_name,
                external_id=req.externalId,
            )

            # Replace all members: remove existing, add new
            existing_members = await scim_list_group_members(session, group.id)
            for em in existing_members:
                await scim_remove_group_member(session, group.id, em.account_id)

            for member_id in member_ids:
                await scim_add_group_member(
                    session,
                    org_id=principal.organisation_id,
                    team_id=group.id,
                    user_id=member_id,
                )
            # Membership changes advance the group's updated_at directly, so
            # refresh the identity map before rendering meta.lastModified.
            await session.refresh(group)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type=_LIT_SCIM_GROUP_UPDATED,
                resource_type=_LIT_SCIM_GROUP,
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
    members = [group_member_ref(str(member_id), base_url) for member_id in member_ids]
    return _group_to_scim(group, members, base_url, external_id=req.externalId)


async def _build_group_member_refs(session: AsyncSession, group: Any, base_url: str) -> list[dict[str, str]]:
    memberships = await scim_list_group_members(session, group.id)
    return [group_member_ref(str(m.account_id), base_url) for m in memberships]


@router.patch(
    _LIT_GROUPS_GROUP_ID,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                _LIT_SCIM_GROUP_UPDATED,
                _LIT_SCIM_GROUP,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
    validate_patch_schemas(req.schemas)
    external_id_changed = False
    applied_external_id: str | None = None
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            bind_audit_resource(request, group_id)
            group = await scim_get_group(session, group_id)
            if group is None:
                raise _scim_error(status.HTTP_404_NOT_FOUND, _group_not_found(group_id))

            async def _rename_group(name: str) -> None:
                await scim_update_group(session, group, name=name)

            async def _set_external_id(value: str | None) -> None:
                nonlocal external_id_changed, applied_external_id
                await scim_update_group(session, group, external_id=value)
                external_id_changed = True
                applied_external_id = value

            async def _list_member_ids() -> list[uuid.UUID]:
                memberships = await scim_list_group_members(session, group.id)
                return [membership.account_id for membership in memberships]

            async def _resolve_members(raw_values: Sequence[str]) -> list[uuid.UUID]:
                return await _resolve_group_member_ids(session, principal.organisation_id, raw_values)

            async def _add_member(user_id: uuid.UUID) -> None:
                await scim_add_group_member(
                    session,
                    org_id=principal.organisation_id,
                    team_id=group.id,
                    user_id=user_id,
                )

            async def _remove_member(user_id: uuid.UUID) -> None:
                await scim_remove_group_member(session, group.id, user_id)

            await apply_group_patch_operations(
                GroupPatchTarget(
                    rename=_rename_group,
                    list_member_ids=_list_member_ids,
                    add_member=_add_member,
                    remove_member=_remove_member,
                    set_external_id=_set_external_id,
                    resolve_members=_resolve_members,
                ),
                GROUP_SCHEMA,
                req.Operations,
                resource_id=group_id,
            )
            # A membership change advances the group's updated_at directly (the
            # membership rows are a separate table), so refresh the identity map
            # before rendering meta.lastModified. Marking the group SCIM-managed
            # flushes and refreshes before this explicit refresh as well.
            await scim_mark_group_managed(session, group)
            await session.refresh(group)
            base_url = _get_base_url(settings)
            members = await _build_group_member_refs(session, group, base_url)
            await append_machine_audit_event(
                session,
                request=request,
                organisation_id=principal.organisation_id,
                event_type=_LIT_SCIM_GROUP_UPDATED,
                resource_type=_LIT_SCIM_GROUP,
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

    response_external_id = applied_external_id if external_id_changed else _stored_external_id(group)
    return _group_to_scim(group, members, base_url, external_id=response_external_id)


@router.delete(
    _LIT_GROUPS_GROUP_ID,
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(require_scim_feature),
        Depends(_reject_conditional_request),
        Depends(
            audited(
                "scim_group_deleted",
                _LIT_SCIM_GROUP,
                principal_dep=get_scim_audit_principal,
                fail_closed=True,
                success_event_inline=True,
            ),
            scope=_LIT_FUNCTION,  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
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
                    resource_type=_LIT_SCIM_GROUP,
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
        raise _scim_error(status.HTTP_404_NOT_FOUND, _group_not_found(group_id))
