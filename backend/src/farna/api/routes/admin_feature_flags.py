"""Admin feature flag inspection — list, inspect, toggle, and org-override feature flags.

Toggles and org overrides persist into the caller's organisation settings
(``org.settings_json.feature_overrides``) so a change survives a fresh
request/process; the registry's computed tier state is only the default that
org overrides overlay on top of (both GET endpoints apply the overlay).
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, model_validator
from redis.asyncio import Redis
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from farna.api.constants import PERM_SYSTEM_CONFIG_MANAGE
from farna.api.db_error_handling import (
    handle_db_errors,
    raise_lock_timeout_conflict_if,
    raise_session_contract_error,
)
from farna.api.dependencies import (
    get_db_session,
    require_in_dev_operator,
    require_system_permission,
    resolve_audit_principal,
)
from farna.api.routes._org_settings import apply_org_settings_patch_or_404
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event_isolated
from farna.core.feature_flags import (
    ASSISTANT_CAPABILITY_POLICY_KEY,
    ASSISTANT_CAPABILITY_TIER_DISABLED,
    ASSISTANT_CAPABILITY_TIERS,
    HARD_DISABLED_FLAGS,
    INTERNAL_FLAGS,
    NON_ORG_OVERRIDABLE_FLAGS,
    RETIRED_INTERNAL_FLAGS,
    FeatureFlagRegistry,
    assistant_capability_list,
    assistant_capability_tier_from_stored,
    effective_assistant_capability_tier,
    feature_overrides_from_settings,
    flag_value_for_position,
    position_from_stored,
    resolve_flag_for_flag,
    resolve_plan_context,
    stored_position_for_bool,
)
from farna.core.license import get_license, verify_license_key
from farna.db.crud.organisation import get_organisation, update_org_settings_patch
from farna.db.crud.system_config import get_config, update_config
from farna.db.crud.tier_catalog import set_feature_flag_is_active
from farna.db.models.organisation import SYSTEM_ORG_ID
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_AUDIT_EVENT_FLAG_OVERRIDE_SET = "feature_flag_override_set"
_AUDIT_EVENT_FLAG_OVERRIDE_CLEARED = "feature_flag_override_cleared"
_AUDIT_EVENT_INSTANCE_AVAILABILITY_SET = "feature_flag_instance_availability_set"
_AUDIT_EVENT_ASSISTANT_CAPABILITY_TIER_UPDATED = "assistant_capability_tier_updated"
_AUDIT_LOG_KEY = "feature_flags.audit_append_failed"
_AUDIT_LOG_KEY_INSTANCE = "feature_flags.instance_audit_append_failed"
_AUDIT_LOG_KEY_ASSISTANT_CAPABILITY = "feature_flags.assistant_capability_audit_append_failed"

_CODE_FEATURE_FLAGS_LIST_FAILED = "feature_flags.list_failed"
_MSG_FEATURE_FLAGS_NOT_AVAILABLE = "Feature flags are not available. Run database migrations to enable this feature."
_CODE_FEATURE_FLAGS_GET_FAILED = "feature_flags.get_failed"
_CODE_FEATURE_FLAGS_TOGGLE_FAILED = "feature_flags.toggle_failed"
_CODE_FEATURE_FLAGS_GET_ORG = "feature_flags.get_org_override_failed"
_CODE_FEATURE_FLAGS_SET_ORG = "feature_flags.set_org_override_failed"
_CODE_FEATURE_FLAGS_CLEAR_ORG = "feature_flags.clear_org_override_failed"
_CODE_FLAG_NOT_ORG_OVERRIDABLE = "flag_not_org_overridable"
_CODE_FLAG_HARD_DISABLED = "flag_hard_disabled"
_MSG_ORG_ID_REQUIRED = "Organisation ID required for org-scoped feature flag operations"


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/feature-flags", tags=["admin-feature-flags"])


async def _resolve_tier(settings: Settings, session: AsyncSession, current_user: AuthenticatedPrincipal) -> str:
    """Resolve the effective tier for the current user's org.

    Delegates to ``resolve_plan_context`` — the same license-gated resolution
    used by the API plan-context dependency — so the frontend tier path (this
    endpoint powers the UI plan store) cannot bypass licensing. A bare
    non-community ``plan_id`` with no valid signed license resolves to
    community instead of granting the paid tier.
    """
    org = None
    if current_user.organisation_id is not None:
        async with session.begin():
            org = await get_organisation(session, current_user.organisation_id)

    plan_context = await resolve_plan_context(settings, session, org)
    return plan_context.tier()


async def _build_registry(settings: Settings, session: AsyncSession, current_user: AuthenticatedPrincipal) -> FeatureFlagRegistry:
    tier = await _resolve_tier(settings, session, current_user)
    lic = get_license()
    # FAR-1733: the env-var key is only counted after verification — never on
    # mere presence (mirrors rung 3 of the canonical licence ladder).
    has_key = verify_license_key(getattr(settings, "license_key", "") or "") is not None or lic is not None

    if not has_key and current_user.organisation_id is not None:
        async with session.begin():
            org = await get_organisation(session, current_user.organisation_id)
            if org is not None and isinstance(getattr(org, "settings_json", None), dict):
                org_key = org.settings_json.get("license_key")
                has_key = bool(org_key) and verify_license_key(str(org_key)) is not None

    async with session.begin():
        return await FeatureFlagRegistry.from_db(
            session,
            current_tier=tier,
            has_license_key=has_key,
        )


async def _license_is_valid(settings: Settings, session: AsyncSession, org_id: uuid.UUID | None) -> bool:
    """Whether the licence ladder resolves a VALID licence for this deployment/org.

    FAR-1733: replaces the hardcoded ``is_valid: True``. The rungs mirror the
    canonical ``feature_flags._resolve_paid_plan`` order — the in-memory
    licence, then a verified env-var key, then the org-level key — and every
    key rung is verified via ``verify_license_key`` (signature + expiry),
    never trusted on presence. A failed org read is best-effort: logged and
    treated as "could not confirm" (reports False) so the endpoint still
    answers rather than 500ing on a reporting field.
    """
    if get_license() is not None:
        return True
    if verify_license_key(getattr(settings, "license_key", "") or "") is not None:
        return True
    if org_id is None:
        return False
    try:
        async with session.begin():
            org = await get_organisation(session, org_id)
    except Exception:
        logger.warning("feature-flags.license_validity_org_read_failed", exc_info=True)
        return False
    if org is None or not isinstance(getattr(org, "settings_json", None), dict):
        return False
    org_key = org.settings_json.get("license_key")
    return bool(org_key) and verify_license_key(str(org_key)) is not None


_FEATURE_FLAG_CACHE_PREFIX = "feature-flags:"


async def _invalidate_cache(settings: Settings, org_id: str | uuid.UUID | None) -> None:
    """Best-effort delete of the ``list_feature_flags`` Redis cache for an org.

    The cache stores a 60s-TTL payload that overlays the org's
    ``feature_overrides``. An admin toggling an org override must see it take
    effect app-wide immediately; a stale cached payload would mask the change
    for up to 60s. ``None`` is the orgless system-admin key (``feature-flags:None``),
    matching what the list endpoint read for that caller. Failures are swallowed
    and logged — the cache expires on its own, so invalidation is best-effort.
    """
    redis: Redis | None = None
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
        await redis.delete(_feature_flag_cache_key(org_id))
    except Exception:
        logger.warning("feature-flags.cache_invalidate_failed", exc_info=True)
    finally:
        if redis is not None:
            await redis.aclose()


async def _invalidate_all_flag_caches(settings: Settings) -> None:
    """Best-effort delete of EVERY org's cached feature-flag list payload.

    The instance-availability layer is install-wide: killing or restoring a
    flag changes what every organisation's list payload reports, and the cache
    is keyed per organisation. Deleting only the caller's key would leave every
    other organisation stale for up to the 60s TTL. ``feature-flags:*`` matches
    every per-org key (and the orgless ``feature-flags:None`` key) written by
    :func:`_feature_flag_cache_key`. Failures are swallowed and logged — the
    cache expires on its own, so invalidation is best-effort.
    """
    redis: Redis | None = None
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
        keys = [key async for key in redis.scan_iter(match=f"{_FEATURE_FLAG_CACHE_PREFIX}*")]
        if keys:
            await redis.delete(*keys)
    except Exception:
        logger.warning("feature-flags.cache_invalidate_all_failed", exc_info=True)
    finally:
        if redis is not None:
            await redis.aclose()


def _feature_flag_cache_key(org_id: str | uuid.UUID | None) -> str:
    """Build the org-scoped cache key for the feature-flag catalogue.

    FAR-2595: the catalogue is now caller-class independent — the last flag
    hidden by caller class (``system_maps``) is a normal default-OFF
    community flag, and retired flags are filtered for every caller — so one
    key per org is sufficient.
    """
    return f"{_FEATURE_FLAG_CACHE_PREFIX}{org_id}"


async def _read_org_overrides(session: AsyncSession, org_id: uuid.UUID) -> dict[str, bool]:
    """Read the org's ``feature_overrides`` map (bool entries only).

    Returns ``{}`` when the org or its settings are missing. The bool-only /
    malformed-settings rule is the shared
    ``core.feature_flags.feature_overrides_from_settings`` reader (the same
    one the member-facing plan bootstrap uses), so the admin list and
    ``GET /api/v1/plan`` cannot drift. Callers own the error policy: both GET
    endpoints treat a failed read as best-effort and fall back to the registry
    defaults.
    """
    async with session.begin():
        org = await get_organisation(session, org_id)
    if org is None:
        return {}
    return feature_overrides_from_settings(getattr(org, "settings_json", None))


FlagPosition = Literal["off", "available", "on"]


def resolve_requested_position(*, enabled: bool | None, position: str | None) -> FlagPosition:
    """Resolve a request's ``position`` / legacy ``enabled`` into a canonical position.

    FAR-3345: writes emit only the three-value position enum (``off`` /
    ``available`` / ``on``). A request may name ``position`` directly, or use
    the legacy boolean ``enabled`` (``true`` -> ``on``, ``false`` -> ``off``).
    At least one must be present, both together must agree, and an unknown
    position string is refused — an invalid value raises ``ValueError``, which a
    Pydantic validator surfaces as a 422.
    """
    requested: FlagPosition | None = None
    if position is not None:
        candidate = position_from_stored(position)
        if candidate is None:
            raise ValueError(f"position must be one of off, available, on (got {position!r})")
        requested = cast(FlagPosition, candidate)
    from_enabled: FlagPosition | None = None
    if enabled is not None:
        from_enabled = cast(FlagPosition, stored_position_for_bool(enabled))
    if requested is not None:
        if from_enabled is not None and requested != from_enabled:
            raise ValueError(f"position {requested!r} conflicts with enabled={enabled!r}")
        return requested
    if from_enabled is None:
        raise ValueError("either position or enabled is required")
    return from_enabled


async def _write_org_override(session: AsyncSession, org_id: uuid.UUID, flag_name: str, position: str) -> None:
    """Persist ``feature_overrides[flag_name] = position`` in the org's settings.

    The single durable write path shared by the toggle (``PUT /{flag_name}``)
    and org-override (``PUT /{flag_name}/org-override``) endpoints, so both
    endpoints write the same truth. FAR-3345: ``position`` is the canonical
    enum (``off`` / ``available`` / ``on``) — writes emit only the new form.
    Raises 404 when the org does not exist.

    FAR-1830: emits ONLY the ``feature_overrides`` top-level key via the atomic
    patch — a whole-column write from the read below would drop every OTHER
    concern's keys written in the window.
    """
    async with session.begin():
        await set_rls_org(session, org_id)
        org = await get_organisation(session, org_id)
        if not org:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Org not found")
        overrides = dict((org.settings_json or {}).get("feature_overrides", {}))
        overrides[flag_name] = position
        await update_org_settings_patch(session, org_id, {"feature_overrides": overrides})


def _require_internal_flag_access_if_needed(
    flag_name: str,
    current_user: AuthenticatedPrincipal,
    *,
    settings: Settings,
) -> None:
    """Enforce the appropriate internal gate for a flag-specific REST path."""
    if flag_name not in RETIRED_INTERNAL_FLAGS and flag_name not in INTERNAL_FLAGS:
        return
    principal = TenantPrincipal(
        username=current_user.username,
        organisation_id=current_user.organisation_id,
        account_id=current_user.account_id,
        org_role=current_user.org_role or "",
        is_system_admin=current_user.is_system_admin,
        via_api_key=current_user.via_api_key,
        client_kind=current_user.client_kind,
        key_grants=current_user.key_grants,
    )
    require_in_dev_operator(
        principal,
        "library.search.in_dev",
        require_dev_mode=True,
        settings=settings,
    )


def _flag_visible_to_caller(flag_name: str) -> bool:
    """Return whether ``flag_name`` belongs in the caller's flag catalogue.

    Only retired internal flags stay hidden from every caller; FAR-2595 removed
    the last caller-class (``system_maps``) special case, so a flag is either
    retired-and-hidden or normal-and-visible.
    """
    return flag_name not in RETIRED_INTERNAL_FLAGS


def _enforce_team_tier_gate(
    flag: Any,
    flag_name: str,
    registry: FeatureFlagRegistry,
    enabled: bool,
) -> None:
    """Reject attempts to ENABLE a team-tier flag when the org is not on the team tier.

    System-level overrides (set_override) remain permitted — this gate only
    applies to org-level write paths (toggle and org-override endpoints).
    Ranks come from the same registry whose tier produced the flag's
    ``currently_active``, so a DB-catalog tier that outranks the caller's
    current tier is rejected even when it is absent from the hardcoded
    ``TIER_RANK`` map. Raises 403 when the org cannot enable this flag.
    """
    if not enabled:
        return
    current_tier = registry.current_tier
    if registry.tier_rank(flag.tier) > registry.tier_rank(current_tier):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(f"Cannot enable team-tier flag '{flag_name}' on the '{current_tier}' plan. A team licence is required."),
        )


def _reject_non_org_overridable(flag_name: str) -> None:
    """Refuse an org-layer write for a flag no organisation position can change.

    FAR-3433: ``HARD_DISABLED_FLAGS`` / ``NON_ORG_OVERRIDABLE_FLAGS`` members
    ignore every organisation override (the resolver short-circuits them off),
    so persisting an org override would be a durable write no reader ever
    honours — a silent no-op reported as 200. Refuse it with a typed 409 instead.
    """
    if flag_name in HARD_DISABLED_FLAGS or flag_name in NON_ORG_OVERRIDABLE_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": _CODE_FLAG_NOT_ORG_OVERRIDABLE,
                "detail": f"Feature flag '{flag_name}' cannot be overridden for an organisation.",
            },
        )


def _reject_hard_disabled_instance_write(flag_name: str) -> None:
    """Refuse an instance-availability write for a build hard-disabled flag.

    FAR-3433: ``HARD_DISABLED_FLAGS`` is a code-level gate that beats the
    instance layer too, so an availability write could never change any
    resolution. Refuse it rather than reporting 200 for an inert write.
    """
    if flag_name in HARD_DISABLED_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": _CODE_FLAG_HARD_DISABLED,
                "detail": f"Feature flag '{flag_name}' is hard-disabled by the build and its instance availability cannot be set.",
            },
        )


async def _apply_org_flag_override(
    settings: Settings,
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    flag_name: str,
    position: str,
) -> Any:
    """Validate and persist an org-level flag override, returning the flag.

    Shared by the toggle (``PUT /{flag_name}``) and org-override
    (``PUT /{flag_name}/org-override``) endpoints so both apply the same
    org-id check, flag-existence check, non-overridable refusal, team-tier
    gate, durable write and cache invalidation. ``position`` is the canonical
    FAR-3345 position.
    """
    if current_user.organisation_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_ORG_ID_REQUIRED,
        )
    _require_internal_flag_access_if_needed(flag_name, current_user, settings=settings)
    registry = await _build_registry(settings, session, current_user)
    if flag_name in RETIRED_INTERNAL_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown feature flag: {flag_name}",
        )
    flag = registry.get_flag(flag_name)
    if flag is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown feature flag: {flag_name}",
        )
    _reject_non_org_overridable(flag_name)
    _enforce_team_tier_gate(flag, flag_name, registry, bool(flag_value_for_position(position)))
    await _write_org_override(session, current_user.organisation_id, flag_name, position)
    await _invalidate_cache(settings, current_user.organisation_id)
    return flag


async def _emit_org_flag_override_audit(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    *,
    flag_name: str,
    enabled: bool | None,
    position: str | None = None,
) -> None:
    """Record an org feature-flag override change on the tamper-evident audit chain.

    Org-level feature-flag governance (which flag the org overrode, in which
    direction, by whom, and when) must be auditable — the kill-switch pause and
    org-user lifecycle precedents both write audit events, and org overrides
    change what the whole org can run, so a silent ``feature_overrides`` write
    would make governance unattributable. ``enabled=None`` means the override
    was cleared; ``True``/``False`` means it was set to that value.

    Fail-open by design: the override has already committed and must never roll
    back because the audit write failed. The isolation contract is owned by
    ``append_audit_event_isolated`` (a broken append is logged under
    ``_AUDIT_LOG_KEY`` and the change stands, while ``CancelledError`` always
    propagates), so this helper delegates to it directly rather than wrapping
    it in a duplicate, unreachable ``except``. No-op when the principal carries
    no organisation (that path is 403'd upstream, but the helper must never be
    the thing that raises).
    """
    if current_user.organisation_id is None:
        return
    principal = TenantPrincipal(
        username=current_user.username,
        organisation_id=current_user.organisation_id,
        account_id=current_user.account_id,
        org_role=current_user.org_role or "",
        is_system_admin=current_user.is_system_admin,
        via_api_key=current_user.via_api_key,
        client_kind=current_user.client_kind,
    )
    payload: dict[str, Any] = {"flag_name": flag_name}
    if enabled is not None:
        payload["enabled"] = bool(enabled)
        if position is not None:
            payload["position"] = position
        event_type = _AUDIT_EVENT_FLAG_OVERRIDE_SET
    else:
        event_type = _AUDIT_EVENT_FLAG_OVERRIDE_CLEARED
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="org",
        resource_id=current_user.organisation_id,
        event_type=event_type,
        payload=payload,
        log_key=_AUDIT_LOG_KEY,
    )


async def _write_instance_availability(session: AsyncSession, flag_name: str, available: bool) -> bool:
    """Persist one flag's INSTANCE availability to ``feature_flag_catalog.is_active``.

    This writes the INSTANCE layer (the per-install kill switch), never the
    organisation ``settings_json.feature_overrides`` map. Returns whether a
    catalogue row was updated. The caller owns validation and cache/audit work.
    """
    async with session.begin():
        return await set_feature_flag_is_active(session, flag_name, available)


async def _emit_instance_availability_audit(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    *,
    flag_name: str,
    available: bool,
) -> None:
    """Record an INSTANCE-layer feature-flag availability change on the audit chain.

    Instance availability decides whether a flag is usable by ANY organisation
    on this install, so the change must be attributable on the tamper-evident
    audit chain. Fail-open like ``_emit_org_flag_override_audit``: the catalog
    row has already committed and must never roll back because the audit write
    failed. An org-less system administrator (a system-wide action is not
    tenant-scoped) is attributed to the instance partition ``SYSTEM_ORG_ID``,
    matching ``resolve_audit_principal``.
    """
    principal = TenantPrincipal(
        username=current_user.username,
        organisation_id=current_user.organisation_id or SYSTEM_ORG_ID,
        account_id=current_user.account_id,
        org_role=current_user.org_role or "",
        is_system_admin=current_user.is_system_admin,
        via_api_key=current_user.via_api_key,
        client_kind=current_user.client_kind,
    )
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="feature_flag_catalog",
        resource_id=None,
        event_type=_AUDIT_EVENT_INSTANCE_AVAILABILITY_SET,
        payload={"flag_name": flag_name, "available": bool(available)},
        log_key=_AUDIT_LOG_KEY_INSTANCE,
    )


@router.get("", response_model=None)
@handle_db_errors("admin.feature_flags.list_feature_flags")
async def list_feature_flags(
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
) -> Response | dict[str, Any]:
    # Attempt Redis cache read. One key per org: the catalogue no longer varies
    # by caller class (FAR-2595).
    redis: Redis | None = None
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
        cache_key = _feature_flag_cache_key(current_user.organisation_id)
        cached = await redis.get(cache_key)
        if cached:
            return cast("dict[str, Any]", json.loads(cached))
    except Exception:
        logger.warning("feature-flags.cache_read_failed", exc_info=True)
    finally:
        if redis is not None:
            await redis.aclose()

    try:
        registry = await _build_registry(settings, session, current_user)

        # Apply the org's per-flag overrides to the payload so an org-level
        # enable (admin Feature Flags UI) takes effect app-wide — the whole app
        # (plan store) reads ``currently_active`` from this endpoint. The admin
        # UI's org-override toggle persists into
        # ``org.settings_json.feature_overrides``; overlay that here on the
        # registry's computed default. Best-effort: a failed org read falls back
        # to the registry's defaults rather than failing the request.
        org_overrides: dict[str, bool] = {}
        if current_user.organisation_id is not None:
            try:
                org_overrides = await _read_org_overrides(session, current_user.organisation_id)
            except Exception:
                logger.warning("feature-flags.org_override_read_failed", exc_info=True)

        response_data = {
            "license": {
                "tier": registry.current_tier,
                "has_license_key": registry.has_license_key,
                "is_valid": await _license_is_valid(settings, session, current_user.organisation_id),
            },
            "dev_mode": settings.dev_mode,
            "flags": [
                {
                    "name": f.name,
                    "display_name": f.display_name,
                    "description": f.description,
                    "tier": f.tier,
                    "currently_active": resolve_flag_for_flag(f, org_overrides.get(f.name)).active,
                    "category": f.category,
                    "non_configurable_reason": f.non_configurable_reason,
                    "depends_on": f.depends_on,
                }
                for f in registry.list_flags()
                if _flag_visible_to_caller(f.name)
            ],
            "would_activate": [
                {
                    "name": f.name,
                    "display_name": f.display_name,
                    "description": f.description,
                    "tier": f.tier,
                    "category": f.category,
                    "non_configurable_reason": f.non_configurable_reason,
                    "depends_on": f.depends_on,
                }
                for f in registry.tier_gap_flags()
                if _flag_visible_to_caller(f.name)
                if f.name not in org_overrides
            ],
        }

        # Write to Redis cache (best-effort, 60s TTL)
        try:
            redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
            cache_key = _feature_flag_cache_key(current_user.organisation_id)
            await redis.setex(cache_key, 60, json.dumps(response_data, default=str))
        except Exception:
            logger.warning("feature-flags.cache_write_failed", exc_info=True)
        finally:
            if redis is not None:
                await redis.aclose()

        return response_data
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_LIST_FAILED)
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "admin_feature_flags.list_feature_flags")
        logger.exception(_CODE_FEATURE_FLAGS_LIST_FAILED)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while listing feature flags.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_LIST_FAILED)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to list feature flags",
                }
            },
        )


class AssistantCapabilityTierInfo(BaseModel):
    """One selectable assistant capability tier and the capabilities it grants."""

    value: str
    capabilities: list[str]


class AssistantCapabilityResponse(BaseModel):
    """The system-wide assistant capability policy.

    ``stored_tier`` is the persisted policy value; ``effective_tier`` is the
    tier actually in force (``disabled`` while the Alpha hard-disable applies);
    ``capabilities`` are the effective capabilities; ``tiers`` is the full
    server-driven catalogue for the Features page.
    """

    stored_tier: str
    effective_tier: str
    hard_disabled: bool
    capabilities: list[str]
    tiers: list[AssistantCapabilityTierInfo]


class AssistantCapabilityUpdateRequest(BaseModel):
    """Write body for the system-wide assistant capability tier."""

    tier: str


def _assistant_hard_disabled() -> bool:
    """Whether the Alpha hard-disable currently blocks the assistant."""
    from farna.core import feature_flags as _ff

    return "assistant" in _ff.HARD_DISABLED_FLAGS


def _assistant_capability_response(stored_tier: str) -> AssistantCapabilityResponse:
    """Build the response payload for a stored tier (effective tier applied)."""
    effective = effective_assistant_capability_tier(stored_tier)
    return AssistantCapabilityResponse(
        stored_tier=stored_tier,
        effective_tier=effective,
        hard_disabled=_assistant_hard_disabled(),
        capabilities=assistant_capability_list(effective),
        tiers=[AssistantCapabilityTierInfo(value=tier, capabilities=assistant_capability_list(tier)) for tier in ASSISTANT_CAPABILITY_TIERS],
    )


async def _read_stored_assistant_tier(session: AsyncSession) -> str:
    """Read the stored assistant capability tier from ``system_config``."""
    async with session.begin():
        row = await get_config(session, ASSISTANT_CAPABILITY_POLICY_KEY)
    value = getattr(row, "value", None) if row is not None else None
    return assistant_capability_tier_from_stored(value)


async def _write_assistant_capability_tier(session: AsyncSession, tier: str, updated_by: uuid.UUID | None) -> None:
    """Persist the assistant capability tier into ``system_config``."""
    async with session.begin():
        await update_config(
            session,
            key=ASSISTANT_CAPABILITY_POLICY_KEY,
            value={"tier": tier},
            updated_by=updated_by,
        )


async def _emit_assistant_capability_audit(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    *,
    tier: str,
) -> None:
    """Record an assistant capability tier change on the tamper-evident audit chain.

    Fail-open like the instance-availability audit: the policy row has already
    committed and must never roll back because the audit write failed. An
    org-less system administrator is attributed to ``SYSTEM_ORG_ID``.
    """
    principal = TenantPrincipal(
        username=current_user.username,
        organisation_id=current_user.organisation_id or SYSTEM_ORG_ID,
        account_id=current_user.account_id,
        org_role=current_user.org_role or "",
        is_system_admin=current_user.is_system_admin,
        via_api_key=current_user.via_api_key,
        client_kind=current_user.client_kind,
    )
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="system_config",
        resource_id=None,
        event_type=_AUDIT_EVENT_ASSISTANT_CAPABILITY_TIER_UPDATED,
        payload={"tier": tier},
        log_key=_AUDIT_LOG_KEY_ASSISTANT_CAPABILITY,
    )


def _require_system_admin_any_credential(
    principal: TenantPrincipal = Depends(get_current_tenant_user_or_api_key),
) -> TenantPrincipal:
    if not principal.is_system_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission '{PERM_SYSTEM_CONFIG_MANAGE}' requires system admin role",
        )
    return principal


# FAR-3443: static routes registered BEFORE ``/{flag_name}`` so the dynamic
# flag-name route cannot swallow ``assistant-capability``.
@router.get("/assistant-capability")
@handle_db_errors("admin.feature_flags.get_assistant_capability")
async def get_assistant_capability(
    session: AsyncSession = Depends(get_db_session),
    current_user: TenantPrincipal = Depends(_require_system_admin_any_credential),
) -> AssistantCapabilityResponse:
    """Return the system-wide assistant capability policy and full tier catalogue."""
    stored_tier = await _read_stored_assistant_tier(session)
    return _assistant_capability_response(stored_tier)


@router.put(
    "/assistant-capability",
    dependencies=[Depends(audited("api_access_put", "org", principal_dep=resolve_audit_principal))],
)
@handle_db_errors("admin.feature_flags.set_assistant_capability")
async def set_assistant_capability(
    req: AssistantCapabilityUpdateRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
) -> AssistantCapabilityResponse:
    """Set the system-wide assistant capability tier.

    Validates the tier against the catalogue (422 otherwise), refuses a
    non-disabled tier while the assistant is hard-disabled in this release
    (409), persists the policy, invalidates every cached flag payload and
    records an audit event.
    """
    tier = req.tier.strip().lower()
    if tier not in ASSISTANT_CAPABILITY_TIERS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown assistant capability tier: {req.tier!r}. Expected one of: {', '.join(ASSISTANT_CAPABILITY_TIERS)}",
        )
    if tier != ASSISTANT_CAPABILITY_TIER_DISABLED and _assistant_hard_disabled():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The assistant is unavailable in this release and cannot be enabled.",
        )
    await _write_assistant_capability_tier(session, tier, current_user.account_id)
    await _invalidate_all_flag_caches(settings)
    await _emit_assistant_capability_audit(session, current_user, tier=tier)
    return _assistant_capability_response(tier)


@router.get("/{flag_name}", response_model=None)
@handle_db_errors("admin.feature_flags.get_feature_flag")
async def get_feature_flag(
    flag_name: str,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
) -> Response | dict[str, Any]:
    try:
        _require_internal_flag_access_if_needed(flag_name, current_user, settings=settings)
        registry = await _build_registry(settings, session, current_user)
        if flag_name in RETIRED_INTERNAL_FLAGS:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown feature flag: {flag_name}",
            )
        flag = registry.get_flag(flag_name)
        if flag is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown feature flag: {flag_name}",
            )
        # Compose the caller's org ``feature_overrides`` with the instance layer
        # through the ONE resolver so this endpoint reports the SAME effective
        # ``currently_active`` as the list endpoint and ``GET /api/v1/plan`` — a
        # system kill switch wins over an org position. Best-effort: a failed
        # org read falls back to the registry default.
        org_override: bool | None = None
        if current_user.organisation_id is not None:
            try:
                org_overrides = await _read_org_overrides(session, current_user.organisation_id)
            except Exception:
                logger.warning("feature-flags.org_override_read_failed", exc_info=True)
            else:
                org_override = org_overrides.get(flag.name)
        currently_active = resolve_flag_for_flag(flag, org_override).active
        return {
            "name": flag.name,
            "display_name": flag.display_name,
            "description": flag.description,
            "tier": flag.tier,
            "currently_active": currently_active,
            "category": flag.category,
            "non_configurable_reason": flag.non_configurable_reason,
            "depends_on": flag.depends_on,
        }
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_GET_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "admin_feature_flags.get_feature_flag")
        logger.exception(_CODE_FEATURE_FLAGS_GET_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while getting feature flag.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_GET_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to get feature flag.",
                }
            },
        )


class ToggleFlagRequest(BaseModel):
    """Org override write body: ``position`` FAR-3345 or legacy ``enabled``.

    ``enabled`` is kept for the admin page that still sends it; it maps
    ``true`` -> ``on`` and ``false`` -> ``off``. ``position`` accepts the
    three-value enum directly (``off`` / ``available`` / ``on``). Writes emit
    only the new enum form regardless of which field the caller used.
    """

    enabled: bool | None = None
    position: FlagPosition | None = None

    @model_validator(mode="after")
    def _normalise_position(self) -> ToggleFlagRequest:
        self.position = resolve_requested_position(
            enabled=self.enabled,
            position=self.position,
        )
        return self

    def resolved_position(self) -> FlagPosition:
        """The canonical position after validation (always set)."""
        assert self.position is not None
        return self.position


class InstanceAvailabilityRequest(BaseModel):
    """Request body for the INSTANCE-layer availability write."""

    available: bool


class InstanceAvailabilityResponse(BaseModel):
    """The persisted INSTANCE-layer availability of one feature flag."""

    name: str
    available: bool


@router.put(
    "/{flag_name}",
    dependencies=[Depends(audited("api_access_put", "org", principal_dep=resolve_audit_principal))],
    response_model=None,
)
@handle_db_errors("admin.feature_flags.toggle_feature_flag")
async def toggle_feature_flag(
    flag_name: str,
    req: ToggleFlagRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
) -> Response | dict[str, Any]:
    """Toggle a feature flag for the caller's organisation — persists durably.

    Writes ``feature_overrides[flag_name]`` into the ORG's settings (the same
    persistence path as ``PUT /{flag_name}/org-override``) and invalidates the
    list cache, so the toggle survives a fresh request/process and both
    endpoints write the same truth. It never writes the INSTANCE layer (that is
    ``PUT /{flag_name}/instance-availability``). ``overridden: true`` is only
    returned after the durable write has committed.
    """
    try:
        position = req.resolved_position()
        enabled_bool = bool(flag_value_for_position(position))
        flag = await _apply_org_flag_override(settings, session, current_user, flag_name, position)
        await _emit_org_flag_override_audit(
            session,
            current_user,
            flag_name=flag_name,
            enabled=enabled_bool,
            position=position,
        )
        return {
            "name": flag.name,
            "display_name": flag.display_name,
            "description": flag.description,
            "tier": flag.tier,
            "currently_active": resolve_flag_for_flag(flag, enabled_bool).active,
            "category": flag.category,
            "non_configurable_reason": flag.non_configurable_reason,
            "depends_on": flag.depends_on,
            "overridden": True,
            "position": position,
        }
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_TOGGLE_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        # FAR-1832 QA F16: this arm fronts ``_apply_org_flag_override`` →
        # ``_write_org_override`` → the bounded-lock org-settings patch, so a
        # 55P03 is reachable here — the F10 sweep converted the org-override
        # sibling writers but missed this toggle arm. FAR-1464: the
        # session-contract guard leads (it returns for other errors); the F2
        # lock-timeout 409 classification below runs before the generic 503.
        raise_session_contract_error(exc, "admin_feature_flags.toggle_feature_flag")
        raise_lock_timeout_conflict_if(exc, "admin_feature_flags.toggle_feature_flag")
        logger.exception(_CODE_FEATURE_FLAGS_TOGGLE_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while toggling feature flag.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_TOGGLE_FAILED, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to toggle feature flag.",
                }
            },
        )


@router.put(
    "/{flag_name}/instance-availability",
    dependencies=[Depends(audited("api_access_put", "feature_flag_catalog", principal_dep=resolve_audit_principal))],
)
@handle_db_errors("admin.feature_flags.set_instance_availability")
async def set_feature_flag_instance_availability(
    flag_name: str,
    req: InstanceAvailabilityRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
) -> InstanceAvailabilityResponse:
    """Set one flag's INSTANCE availability — the per-install kill switch.

    Writes ``feature_flag_catalog.is_active`` (the instance layer), separate
    from the organisation ``settings_json.feature_overrides`` map written by
    ``PUT /{flag_name}`` and ``PUT /{flag_name}/org-override``.
    ``available=false`` disables the flag for every organisation on this
    install (an instance kill beats an organisation enable);
    ``available=true`` restores its availability, clearing an instance kill.
    """
    _require_internal_flag_access_if_needed(flag_name, current_user, settings=settings)
    registry = await _build_registry(settings, session, current_user)
    if flag_name in RETIRED_INTERNAL_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown feature flag: {flag_name}",
        )
    flag = registry.get_flag(flag_name)
    if flag is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown feature flag: {flag_name}",
        )
    _reject_hard_disabled_instance_write(flag_name)
    updated = await _write_instance_availability(session, flag_name, req.available)
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Feature flag '{flag_name}' is not in the feature-flag catalogue.",
        )
    await _invalidate_all_flag_caches(settings)
    await _emit_instance_availability_audit(
        session,
        current_user,
        flag_name=flag_name,
        available=req.available,
    )
    return InstanceAvailabilityResponse(name=flag_name, available=req.available)


@router.get("/{flag_name}/org-override", response_model=None)
@handle_db_errors("admin.feature_flags.get_org_flag_override")
async def get_org_flag_override(
    flag_name: str,
    settings: Settings = Depends(get_settings),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
    session: AsyncSession = Depends(get_db_session),
) -> Response | dict[str, Any]:
    _require_internal_flag_access_if_needed(flag_name, current_user, settings=settings)
    if current_user.organisation_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_ORG_ID_REQUIRED,
        )
    try:
        async with session.begin():
            org = await get_organisation(session, current_user.organisation_id)
        if not org or not org.settings_json:
            return {"override": None, "position": None}
        overrides = org.settings_json.get("feature_overrides", {})
        # FAR-3345: reads accept both shapes — a legacy boolean stored entry
        # maps true -> on, false -> off; junk is absent. ``override`` stays the
        # server-flag boolean (legacy consumers) and ``position`` is canonical.
        position = position_from_stored(overrides.get(flag_name))
        return {"override": flag_value_for_position(position), "position": position}
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_GET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "admin_feature_flags.get_org_flag_override")
        logger.exception(_CODE_FEATURE_FLAGS_GET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while fetching org flag override.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_GET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to get org flag override.",
                }
            },
        )


@router.put(
    "/{flag_name}/org-override",
    dependencies=[Depends(audited("api_access_put", "org", principal_dep=resolve_audit_principal))],
    response_model=None,
)
@handle_db_errors("admin.feature_flags.set_org_flag_override")
async def set_org_flag_override(
    flag_name: str,
    req: ToggleFlagRequest,
    settings: Settings = Depends(get_settings),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
    session: AsyncSession = Depends(get_db_session),
) -> Response | dict[str, Any]:
    try:
        position = req.resolved_position()
        enabled_bool = bool(flag_value_for_position(position))
        await _apply_org_flag_override(settings, session, current_user, flag_name, position)
        await _emit_org_flag_override_audit(
            session,
            current_user,
            flag_name=flag_name,
            enabled=enabled_bool,
            position=position,
        )
        return {"override": enabled_bool, "position": position}
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_SET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "admin_feature_flags.set_org_flag_override")
        raise_lock_timeout_conflict_if(exc, "admin_feature_flags.set_org_flag_override")
        logger.exception(_CODE_FEATURE_FLAGS_SET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while setting org flag override.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_SET_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to set org flag override.",
                }
            },
        )


@router.delete(
    "/{flag_name}/org-override",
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
    response_model=None,
)
@handle_db_errors("admin.feature_flags.clear_org_flag_override")
async def clear_org_flag_override(
    flag_name: str,
    settings: Settings = Depends(get_settings),
    current_user: AuthenticatedPrincipal = require_system_permission(PERM_SYSTEM_CONFIG_MANAGE),  # type: ignore[assignment]
    session: AsyncSession = Depends(get_db_session),
) -> Response | dict[str, Any]:
    """Clear the caller organisation's override for one flag.

    FAR-2309: the clear is atomic. ``nested_delete`` removes ONLY this flag's
    entry from the stored ``feature_overrides`` object inside the same UPDATE
    that composes the settings patch, so two concurrent clears of different
    flags both persist and a concurrent SET of another flag cannot be clobbered
    by a stale map. The handler no longer reads the map at all — the previous
    read-pop-write shape lost updates between the read and the write — and a
    missing/soft-deleted organisation is refused as a 404 (fail closed) by the
    shared patch wrapper instead of optimistically reporting success.
    """
    _require_internal_flag_access_if_needed(flag_name, current_user, settings=settings)
    if current_user.organisation_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_ORG_ID_REQUIRED,
        )
    try:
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
        return {"override": None}
    except HTTPException:
        raise
    except ProgrammingError:
        logger.exception(_CODE_FEATURE_FLAGS_CLEAR_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            content={
                "error": {
                    "code": "NOT_IMPLEMENTED",
                    "message": _MSG_FEATURE_FLAGS_NOT_AVAILABLE,
                }
            },
        )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "admin_feature_flags.clear_org_flag_override")
        raise_lock_timeout_conflict_if(exc, "admin_feature_flags.clear_org_flag_override")
        logger.exception(_CODE_FEATURE_FLAGS_CLEAR_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "SERVICE_UNAVAILABLE",
                    "message": "Database error while clearing org flag override.",
                }
            },
        )
    except Exception:
        logger.exception(_CODE_FEATURE_FLAGS_CLEAR_ORG, extra={"flag_name": flag_name})
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Failed to clear org flag override.",
                }
            },
        )
