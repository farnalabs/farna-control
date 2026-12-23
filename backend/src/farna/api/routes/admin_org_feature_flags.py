"""Org-admin feature-flag governance (FAR-2302).

An organisation admin may set the feature flags that govern THEIR OWN
organisation's usage, without the instance-wide ``system.config.manage`` gate the
system feature-flags page requires. Not every flag is theirs to set: the
``FeatureFlag.org_admin_settable`` classification (declared once in
``core.feature_flags._KNOWN_FLAGS``) is the single source of truth, and it is
fail-closed — a flag that does not opt in is system-administrator-only, so a new
sensitive flag can never be opened to org admins by omission.

This surface lists and writes only:

* community-tier flags (a team-tier flag needs a licence, so an org admin can
  never enable one here), AND
* flags whose ``org_admin_settable`` is True, AND
* flags that do not already have a dedicated, better-labelled org control.

``mcp_human_linked_hitl_authority`` is deliberately excluded: it has its own
org-admin control at ``/api/v1/admin/org/mcp-human-linked-hitl-authority`` (and
its own SectionCard on ``/admin/org``), so keeping it off this list preserves
"exactly one UI per flag" and leaves its behaviour untouched.

Writes target the same durable truth every other org flag override writes — the
org ``settings_json.feature_overrides`` map — through the shared atomic patch
helper, invalidate the system feature-flag list cache, and emit the existing
``feature_flag_override_set`` / ``feature_flag_override_cleared`` audit events.

Authz: ``org.feature_flags.manage`` (``admin``) via ``require_permission``, so
the registry remains the single source of the role. The key is non-delegable —
org flag governance is an organisation-governance control, not something a
credential should hold.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_ORGANISATION_NOT_FOUND
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission, resolve_audit_principal
from farna.api.routes._org_settings import apply_org_settings_patch_or_404
from farna.api.routes.admin_feature_flags import (
    ToggleFlagRequest,
    _build_registry,
    _emit_org_flag_override_audit,
    _invalidate_cache,
)
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.feature_flags import (
    FEATURE_CONTROLLED_ELSEWHERE_FLAGS,
    FeatureFlag,
    flag_value_for_position,
    org_flag_positions_from_settings,
    resolve_flag_for_flag,
)
from farna.db.crud.organisation import get_organisation
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/org/feature-flags", tags=["admin", "feature-flags"])

_PERMISSION_MANAGE = "org.feature_flags.manage"

# Flags with a dedicated, better-labelled org control. They are never listed or
# written by this surface, even if their classification changes later, so there
# is exactly one UI per flag.
_DEDICATED_CONTROL_FLAGS: frozenset[str] = FEATURE_CONTROLLED_ELSEWHERE_FLAGS

_CODE_LIST_FAILED = "admin_org_feature_flags.list_failed"
_CODE_SET_FAILED = "admin_org_feature_flags.set_failed"
_CODE_CLEAR_FAILED = "admin_org_feature_flags.clear_failed"

_MSG_UNKNOWN_FLAG = "Unknown feature flag: {flag_name}"
_MSG_NOT_ORG_SETTABLE = "Feature flag '{flag_name}' is not settable by an organisation administrator; a system administrator must set it."


class OrgFeatureFlagItem(BaseModel):
    """One org-settable flag, with its effective state for this organisation.

    ``default`` is the registry's computed state for the org's plan (a
    system-level override included) before any org override is applied;
    ``enabled`` is the effective state after the org override; ``overridden``
    reports whether the org has an explicit override, so the UI can distinguish
    "on by default" from "on because someone set it". FAR-3345: ``position``
    is the organisation's own position — ``off`` / ``available`` / ``on`` — or
    ``None`` when the org has no explicit entry (legacy boolean entries read as
    ``on`` / ``off``). FAR-3488: ``display_name`` / ``category`` /
    ``non_configurable_reason`` carry the same backend-owned feature metadata
    as the plan payload, so the org list never falls back to title-casing the
    identifier.
    """

    name: str
    display_name: str | None = None
    description: str
    category: str | None = None
    non_configurable_reason: str | None = None
    enabled: bool
    overridden: bool
    default: bool
    position: str | None = None


class OrgFeatureFlagListResponse(BaseModel):
    flags: list[OrgFeatureFlagItem]


class OrgFeatureFlagUpdateRequest(ToggleFlagRequest):
    """Write body for the org-admin surface FAR-3345.

    Same ``position`` / legacy ``enabled`` contract as
    :class:`~farna.api.routes.admin_feature_flags.ToggleFlagRequest`; kept as a
    named subclass so the endpoint keeps its own request schema in the OpenAPI
    document. Writes emit only the canonical position enum.
    """


def _is_org_settable(flag: FeatureFlag) -> bool:
    """Whether this flag belongs on the org-admin surface (fail closed)."""
    return flag.name not in _DEDICATED_CONTROL_FLAGS and flag.tier == "community" and flag.org_admin_settable


async def _read_org_positions(session: AsyncSession, org_id: uuid.UUID) -> dict[str, str]:
    """Read the org's ``feature_overrides`` map as canonical positions.

    FAR-3345: accepts legacy boolean entries (true -> on, false -> off) and
    the canonical enum alike, via the shared
    ``core.feature_flags.org_flag_positions_from_settings`` reader; junk entries
    are ignored. Fails closed: a missing org is a 404 and a read error
    propagates to the caller's typed status arms, so a failed read can never be
    mistaken for "no overrides" and silently report the wrong effective state.
    """
    async with session.begin():
        await set_rls_org(session, org_id)
        org = await get_organisation(session, org_id)
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ORGANISATION_NOT_FOUND)
    return org_flag_positions_from_settings(getattr(org, "settings_json", None))


async def _resolve_settable_flag(
    settings: Settings,
    session: AsyncSession,
    current_user: TenantPrincipal,
    flag_name: str,
) -> FeatureFlag:
    """Resolve ``flag_name`` to a flag this surface may write, or raise.

    404 for an unknown flag; 403 for a flag that is not settable by an org
    admin (a dedicated-control flag, a team-tier flag, or a community flag that
    did not opt in). A registry read failure propagates so the caller's error
    arms answer a typed status instead of treating the flag as writable.
    """
    registry = await _build_registry(settings, session, current_user)
    flag = registry.get_flag(flag_name)
    if flag is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_MSG_UNKNOWN_FLAG.format(flag_name=flag_name),
        )
    if not _is_org_settable(flag):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_NOT_ORG_SETTABLE.format(flag_name=flag_name),
        )
    return flag


def _item(flag: FeatureFlag, *, org_position: str | None) -> OrgFeatureFlagItem:
    """One row resolved through the shared flag resolver.

    ``enabled`` is the composed effective state (a system kill switch wins, then
    an org position, then the instance value), so it agrees with ``resolve_flag``
    and the plan payload. ``default`` is the instance value before the org
    position applies; ``overridden`` reports whether the org has an explicit
    entry; ``position`` is that entry as the canonical enum (``None`` when the
    org has none). FAR-3345: ``Available`` and ``On`` both resolve the server
    flag true; they differ only in the client-side default sidebar.
    """
    resolution = resolve_flag_for_flag(flag, flag_value_for_position(org_position))
    return OrgFeatureFlagItem(
        name=flag.name,
        display_name=flag.display_name,
        description=flag.description,
        category=flag.category,
        non_configurable_reason=flag.non_configurable_reason,
        enabled=resolution.active,
        overridden=org_position is not None,
        default=flag.currently_active,
        position=org_position,
    )


@router.get("")
@handle_db_errors(_CODE_LIST_FAILED)
async def list_org_feature_flags(
    current_user: Annotated[TenantPrincipal, require_permission(_PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OrgFeatureFlagListResponse:
    """List the community-tier flags this org admin may set for their own org."""
    registry = await _build_registry(settings, session, current_user)
    positions = await _read_org_positions(session, current_user.organisation_id)
    return OrgFeatureFlagListResponse(
        flags=[
            _item(
                flag,
                org_position=positions.get(flag.name),
            )
            for flag in registry.list_flags()
            if _is_org_settable(flag)
        ]
    )


@router.put(
    "/{flag_name}",
    dependencies=[Depends(audited("api_access_put", "org", principal_dep=resolve_audit_principal))],
)
@handle_db_errors(_CODE_SET_FAILED)
async def set_org_feature_flag(
    flag_name: str,
    req: OrgFeatureFlagUpdateRequest,
    current_user: Annotated[TenantPrincipal, require_permission(_PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OrgFeatureFlagItem:
    """Set (or update) this org's position for an org-settable flag."""
    position = req.resolved_position()
    enabled_bool = bool(flag_value_for_position(position))
    flag = await _resolve_settable_flag(settings, session, current_user, flag_name)
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        await apply_org_settings_patch_or_404(
            session,
            current_user.organisation_id,
            nested_patch={"feature_overrides": {flag_name: position}},
        )
    await _invalidate_cache(settings, current_user.organisation_id)
    await _emit_org_flag_override_audit(
        session,
        current_user,
        flag_name=flag_name,
        enabled=enabled_bool,
        position=position,
    )
    return _item(flag, org_position=position)


@router.delete(
    "/{flag_name}",
    dependencies=[
        Depends(
            audited(
                "api_access_delete",
                "org",
                principal_dep=resolve_audit_principal,
                fail_closed=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_CLEAR_FAILED)
async def clear_org_feature_flag(
    flag_name: str,
    current_user: Annotated[TenantPrincipal, require_permission(_PERMISSION_MANAGE)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OrgFeatureFlagItem:
    """Clear this org's override for an org-settable flag (revert to default).

    FAR-2309: the clear is atomic. ``nested_delete`` removes ONLY this flag's
    entry from the stored ``feature_overrides`` object inside the same UPDATE
    that composes the settings patch, so two concurrent clears of different
    flags both persist and a concurrent SET of another flag can never be
    clobbered by a stale map. (The earlier shape read the map, popped the key
    and wrote the whole map back — a lost update between the read and the
    write.) Only the one map is touched; no other settings key is rewritten.
    """
    flag = await _resolve_settable_flag(settings, session, current_user, flag_name)
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        await apply_org_settings_patch_or_404(
            session,
            current_user.organisation_id,
            nested_delete={"feature_overrides": [flag_name]},
        )
    await _invalidate_cache(settings, current_user.organisation_id)
    await _emit_org_flag_override_audit(
        session,
        current_user,
        flag_name=flag_name,
        enabled=None,
    )
    return _item(flag, org_position=None)
