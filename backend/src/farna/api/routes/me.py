"""Minimal /api/v1/me endpoint — delegates to auth's /me logic."""

import asyncio
import logging
import uuid
from typing import Any, Literal

from fastapi import Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_THIS_FEATURE_NOT_AVAILABLE
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, get_plan_context_any_credential, require_feature, require_permission
from farna.api.permission_router import permission_gated_router
from farna.api.routes.admin_assistant import (
    SkillCreate,
    SkillResponse,
    SkillUpdate,
    _skill_to_response,
    get_user_skill_or_404,
    get_user_skills,
)
from farna.api.routes.assistant import require_assistant_capability
from farna.api.routes.auth import PasswordChangeResponse, mint_password_change_response
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.passwords import hash_password, validate_password_strength, verify_password
from farna.auth.permissions import ASSISTANT_USE_PERMISSION
from farna.core.assistant.context_source_service import (
    AssistantContextSourceService,
    ContextSourceResponseItem,
)
from farna.core.audit_coverage import audited
from farna.core.feature_flags import (
    ASSISTANT_CAPABILITY_CHAT,
    ASSISTANT_CAPABILITY_EDIT,
    ASSISTANT_CAPABILITY_UI_READ,
    PlanContext,
    assistant_capabilities_for_tier,
    assistant_capability_tier_for_plan,
)
from farna.core.feature_visibility import (
    VISIBILITY_INHERIT,
    is_known_feature_flag,
    normalize_feature_visibility_preferences,
)
from farna.core.hitl_email_alerts import normalize_hitl_email_prefs
from farna.core.principals import is_service_account
from farna.db.crud.account import (
    AccountNotFoundError,
    get_account_by_id,
    set_feature_visibility_preference,
    set_hitl_email_preference,
    update_account_preferences,
)
from farna.db.crud.token_family import blacklist_family, create_family, list_families_for_account
from farna.db.models.account import Account
from farna.db.models.assistant_skill import AssistantSkill
from farna.db.models.token_family import TokenFamily
from farna.db.rls import bootstrap_read, set_rls_org
from farna.settings import Settings, get_settings

_CODE_ROUTES_ME = "routes.me"
_MSG_ACCOUNT_NOT_FOUND = "Account not found"


def _require_human_account(account: Account | None) -> Account:
    """Refuse a missing OR service-principal account on a human-only /me route.

    FAR-1385: a service principal has no human identity, so every ``/me``
    surface is unreachable for it. Answered byte-identically to a missing
    account so nothing is revealed.
    """
    if account is None or is_service_account(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ACCOUNT_NOT_FOUND)
    return account


logger = logging.getLogger(__name__)
router = permission_gated_router(require_permission(ASSISTANT_USE_PERMISSION), path_prefix="/me/assistant/", prefix="/api/v1", tags=["user"])


class SettingsResponse(BaseModel):
    theme: str | None = None
    locale: str | None = None


class SettingsUpdate(BaseModel):
    theme: str | None = None
    locale: str | None = None


# FAR-2682: deliberate JWT-only route. The resource is the calling ACCOUNT and
# an ``mk_`` org API key is a machine identity with no account of its own.
# Recorded as a comment, not a docstring: FastAPI publishes handler docstrings
# as the public OpenAPI operation description, and a sweep note must not leak
# into the customer-facing API docs. Do not widen this in a credential sweep.
@router.get("/me/settings", response_model=SettingsResponse)
@handle_db_errors("me.get_user_settings")
async def get_user_settings(
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        async with session.begin():
            account = await get_account_by_id(session, current_user.account_id)
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    account = _require_human_account(account)
    return account.preferences


@router.put(
    "/me/settings",
    response_model=SettingsResponse,
    dependencies=[Depends(audited("user_settings_updated", "user_settings", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("me.update_user_settings")
async def update_user_settings(
    req: SettingsUpdate | None = None,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    if req is None:
        try:
            async with session.begin():
                account = await get_account_by_id(session, current_user.account_id)
        except ProgrammingError:
            logger.exception(_CODE_ROUTES_ME)
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
            ) from None

        account = _require_human_account(account)
        return account.preferences
    prefs: dict[str, object] = {}
    if req.theme is not None:
        prefs["theme"] = req.theme
    if req.locale is not None:
        prefs["locale"] = req.locale
    try:
        async with session.begin():
            return await update_account_preferences(session, current_user.account_id, prefs)
    except AccountNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ACCOUNT_NOT_FOUND) from None
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)


# ── User-level HITL email-alert preferences (FAR-602) ─────────────────


class HitlEmailPreferenceResponse(BaseModel):
    """Canonical view of the caller's HITL email-alert preferences.

    Absent/malformed stored data normalises to the all-off default so the
    response always matches what ``resolve_hitl_email_pref`` would resolve.
    """

    default: bool = False
    pipeline_overrides: dict[str, bool] = Field(default_factory=dict)


class HitlEmailPreferenceUpdate(BaseModel):
    """PUT body for the caller's own HITL email-alert preferences.

    ``pipeline_overrides`` keys are validated as pipeline UUIDs (stored
    stringified) and both fields as strict booleans — emails are OFF by
    default, overridable per pipeline.
    """

    default: StrictBool = False
    pipeline_overrides: dict[uuid.UUID, StrictBool] = Field(default_factory=dict)


def _hitl_email_pref_payload(preferences: Any) -> dict[str, Any]:
    """Normalise the stored ``hitl_email`` preference block to the API shape.

    Delegates to the single stored-shape parser in core so the API view and
    the dispatch resolver agree mechanically.
    """
    default, overrides = normalize_hitl_email_prefs(preferences)
    return {"default": default, "pipeline_overrides": overrides}


# FAR-2682: deliberate JWT-only route. The recipient is the calling HUMAN
# account; an ``mk_`` key is a machine identity, not an email recipient, so it
# has no preference to read. Do not widen this in a credential sweep.
@router.get("/me/hitl-email-preferences", response_model=HitlEmailPreferenceResponse)
@handle_db_errors("me.get_hitl_email_preferences")
async def get_hitl_email_preferences(
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return the CALLER's HITL email-alert preferences (absent = all off)."""
    async with session.begin():
        account = await get_account_by_id(session, current_user.account_id)

    account = _require_human_account(account)
    return _hitl_email_pref_payload(account.preferences)


@router.put(
    "/me/hitl-email-preferences",
    response_model=HitlEmailPreferenceResponse,
    dependencies=[Depends(audited("hitl_email_preferences_updated", "user_settings", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("me.update_hitl_email_preferences")
async def update_hitl_email_preferences(
    req: HitlEmailPreferenceUpdate,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Persist the CALLER's HITL email-alert preferences under the
    ``hitl_email`` key of ``Account.preferences`` (other keys untouched).

    FAR-620: the write goes through the SHARED row-locked helper
    (``set_hitl_email_preference``) — the single writer of the ``hitl_email``
    key, now also used by the JSON column's other writers. The ``FOR UPDATE``
    lock serialises this endpoint against the sibling preference writers
    (``PUT /me/settings``, the in-app dashboard level), closing the
    cross-endpoint lost-update race the previous unlocked settings helper
    left open.
    """
    try:
        async with session.begin():
            merged = await set_hitl_email_preference(
                session,
                current_user.account_id,
                default=req.default,
                # REPLACE semantics when the body carries ``pipeline_overrides``
                # (each key → its bool); omitted from the JSON body ⇒ the
                # helper preserves the stored override map untouched.
                pipeline_overrides=(None if "pipeline_overrides" not in req.model_fields_set else {str(pipeline_id): enabled for pipeline_id, enabled in req.pipeline_overrides.items()}),
            )
    except AccountNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ACCOUNT_NOT_FOUND) from None

    return _hitl_email_pref_payload(merged)


# ── User-level sidebar feature-visibility preferences ──────────────────


class FeatureVisibilityResponse(BaseModel):
    """Canonical view of the caller's own sidebar feature-visibility preferences.

    Only valid stored entries are returned; an absent entry means inherit (the
    client falls back to the organisation default). This is a personal
    preference only: it never changes whether a feature is allowed, only
    whether it appears in the person's sidebar.
    """

    preferences: dict[str, str] = Field(default_factory=dict)


class FeatureVisibilityUpdate(BaseModel):
    """PUT body for one feature-visibility preference.

    ``hide`` and ``show`` are the two explicit states; ``inherit`` clears the
    stored entry so the organisation default applies again.
    """

    value: Literal["hide", "show", "inherit"]


def _feature_visibility_payload(preferences: Any) -> dict[str, Any]:
    """Normalise the stored ``feature_visibility`` preference block to the API shape."""
    return {"preferences": normalize_feature_visibility_preferences(preferences)}


# A new read accepts an ``mk_`` org API key (the read-credential guard requires
# a new read to be mk_-capable unless it is genuinely public), but the payload
# is still the caller's OWN preferences and a service-principal account is
# refused as unknown by ``_require_human_account`` below.
@router.get("/me/feature-visibility", response_model=FeatureVisibilityResponse)
@handle_db_errors("me.get_feature_visibility")
async def get_feature_visibility(
    current_user: TenantPrincipal = Depends(get_current_tenant_user_or_api_key),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Return the caller's own sidebar feature-visibility preferences (absent = inherit)."""
    async with session.begin():
        account = await get_account_by_id(session, current_user.account_id)

    account = _require_human_account(account)
    return _feature_visibility_payload(account.preferences)


@router.put(
    "/me/feature-visibility/{flag_name}",
    response_model=FeatureVisibilityResponse,
    dependencies=[Depends(audited("feature_visibility_preferences_updated", "user_settings", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("me.update_feature_visibility")
async def update_feature_visibility(
    flag_name: str,
    req: FeatureVisibilityUpdate,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Persist one sidebar feature-visibility preference for the caller's own account.

    The preference is recorded even when the feature is currently off,
    unavailable, disallowed or not licensed for the organisation: the personal
    layer never changes whether a feature is allowed, so a stored preference is
    simply remembered and stays inert until the feature becomes available. Use
    ``inherit`` to clear the entry and return to the organisation default. An
    unknown flag name returns 404.
    """
    if not is_known_feature_flag(flag_name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown feature flag: {flag_name}")
    stored_value: str | None = None if req.value == VISIBILITY_INHERIT else req.value
    try:
        async with session.begin():
            merged = await set_feature_visibility_preference(
                session,
                current_user.account_id,
                flag_name=flag_name,
                value=stored_value,
            )
    except AccountNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ACCOUNT_NOT_FOUND) from None

    return _feature_visibility_payload(merged)


@router.put(
    "/me/password",
    response_model=PasswordChangeResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[
        Depends(
            audited("api_access_put", "user_credential", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors("me.change_password")
async def change_password(
    req: PasswordChangeRequest,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    new_family: TokenFamily | None = None
    account: Account
    try:
        async with session.begin():
            # NOTE: do NOT scope the transaction to the user's org up front.
            # A credential change must revoke EVERY refresh-token family for the
            # account, across every org (and the sentinel-org families of a
            # system-admin login) — scoping to the current org would silently
            # leave cross-org families live, a token-invalidation gap. That
            # cross-org access is now an EXPLICIT, narrow grant: the reads and
            # writes are pinned to ``account_id`` and wrapped in the pre-auth
            # bootstrap context (ADR 070 §2, migration 0367). Before 0367 the
            # same behaviour came from the table's fail-open NULL arm.
            account_record = await get_account_by_id(session, current_user.account_id)
            account = _require_human_account(account_record)

            if not account.password_hash or not verify_password(req.current_password, account.password_hash):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")

            if req.new_password == req.current_password:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="New password must be different from the current password",
                )

            try:
                validate_password_strength(req.new_password)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

            account.password_hash = hash_password(req.new_password)
            # Clear the admin-reset flag (FAR-460): the user has now set their
            # own credential, so the post-login forced-change gate is satisfied.
            account.must_change_password = False
            session.add(account)

            async with bootstrap_read(session):
                families = await list_families_for_account(session, current_user.account_id)
                for family in families:
                    try:
                        await blacklist_family(session, family.family_id, current_user.account_id)
                    except (HTTPException, asyncio.CancelledError):
                        raise
                    except SQLAlchemyError:
                        logger.exception("me.change_password.blacklist_failed")
                        logger.warning(
                            "Failed to blacklist token family %s for account %s — aborting password change",
                            family.family_id,
                            current_user.account_id,
                        )
                        raise

                new_family = await create_family(session, current_user.account_id, current_user.organisation_id)

            # Audit is fail-open-with-alert: the password change ALWAYS commits;
            # a failed audit write is loudly logged and never rolls back the change.
            # Establish the org context now (the token-family ops above ran under
            # the bootstrap grant, which ``bootstrap_read`` has already cleared)
            # so the strict ``audit_events`` insert is org-scoped.
            try:
                from farna.core.audit_logger import append_audit_event

                await set_rls_org(session, current_user.organisation_id)
                await append_audit_event(
                    session,
                    org_id=current_user.organisation_id,
                    event_type="password_changed",
                    actor_user_id=current_user.account_id,
                    resource_type="account",
                    resource_id=current_user.account_id,
                    payload_json={"method": "self_service"},
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("me.change_password audit write failed")

    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    if new_family is None:
        raise RuntimeError("Password change did not create a token family")
    # FastAPI replaces the Depends marker before invoking this route, but direct
    # callers (unit tests and internal integrations) may omit the optional
    # dependency argument. Resolve the same cached settings those callers would
    # receive through FastAPI rather than passing the marker into token minting.
    if not isinstance(settings, Settings):
        settings = get_settings()
    return mint_password_change_response(
        account=account,
        current_user=current_user,
        family=new_family,
        settings=settings,
    )


# ── User-level Assistant Skills ────────────────────────────────────────────
#
# FAR-2993: the Assistant is out of scope for Alpha. ``me_router`` also serves
# non-assistant routes, so the flag cannot be a router-level dependency; every
# /me/assistant route below carries ``require_feature("assistant")`` itself
# (reads included), so the surface answers 402 even for an authenticated
# principal while the flag (default-OFF) is off. The router's
# ``permission_gated_router`` only attaches ``assistant.use`` to mutating
# methods, so without the feature gate a READ would stay open. The gate is
# plan-only, and the flag is hard-disabled (no licence or org override can
# re-enable it).


# FAR-3443: assistant capability tiers for the client; FAR-3441 consumes the
# canReadUi/canEdit signals. Deliberately NOT behind require_feature("assistant"):
# the client needs to learn the capabilities even when the assistant is
# disabled, so this route is authenticated only.
class AssistantCapabilitiesResponse(BaseModel):
    tier: str
    enabled: bool
    capabilities: list[str]
    ui_read: bool
    edits: bool


@router.get("/me/assistant/capabilities")
@handle_db_errors("me.get_assistant_capabilities")
async def get_assistant_capabilities(
    plan_ctx: PlanContext = Depends(get_plan_context_any_credential),
) -> AssistantCapabilitiesResponse:
    """Return the effective assistant capability tier and derived booleans."""
    tier = assistant_capability_tier_for_plan(plan_ctx)
    capabilities = assistant_capabilities_for_tier(tier)
    return AssistantCapabilitiesResponse(
        tier=tier,
        enabled=ASSISTANT_CAPABILITY_CHAT in capabilities,
        capabilities=[capability for capability in (ASSISTANT_CAPABILITY_CHAT, ASSISTANT_CAPABILITY_UI_READ, ASSISTANT_CAPABILITY_EDIT) if capability in capabilities],
        ui_read=ASSISTANT_CAPABILITY_UI_READ in capabilities,
        edits=ASSISTANT_CAPABILITY_EDIT in capabilities,
    )


# FAR-2682: deliberate JWT-only route. User-owned content keyed on the calling
# account; an ``mk_`` key is a machine identity with no per-user skills. Do not
# widen this in a credential sweep.
@router.get("/me/assistant/skills", dependencies=[require_feature("assistant"), require_assistant_capability(ASSISTANT_CAPABILITY_CHAT)])
@handle_db_errors("me.list_user_skills")
async def list_user_skills(
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[SkillResponse]:
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            skills = await get_user_skills(session, current_user.account_id, current_user.organisation_id)
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return [_skill_to_response(s) for s in skills]


@router.post(
    "/me/assistant/skills",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        require_feature("assistant"),
        require_assistant_capability(ASSISTANT_CAPABILITY_CHAT),
        Depends(audited("user_skill_created", "user_skill", principal_dep=get_current_tenant_user)),
    ],
)
@handle_db_errors("me.create_user_skill")
async def create_user_skill(
    req: SkillCreate,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> SkillResponse:
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            skill = AssistantSkill(
                id=uuid.uuid4(),
                organisation_id=None,
                account_id=current_user.account_id,
                name=req.name,
                description=req.description,
                triggers=req.triggers,
                body=req.body,
                active=req.active,
            )
            session.add(skill)
            await session.flush()
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return _skill_to_response(skill)


@router.put(
    "/me/assistant/skills/{skill_id}",
    dependencies=[
        require_feature("assistant"),
        require_assistant_capability(ASSISTANT_CAPABILITY_CHAT),
        Depends(audited("user_skill_updated", "user_skill", principal_dep=get_current_tenant_user)),
    ],
)
@handle_db_errors("me.update_user_skill")
async def update_user_skill(
    skill_id: uuid.UUID,
    req: SkillUpdate,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> SkillResponse:
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            skill = await get_user_skill_or_404(session, current_user.account_id, skill_id)
            if req.name is not None:
                skill.name = req.name
            if req.description is not None:
                skill.description = req.description
            if req.triggers is not None:
                skill.triggers = req.triggers
            if req.body is not None:
                skill.body = req.body
            if req.active is not None:
                skill.active = req.active
            await session.flush()
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return _skill_to_response(skill)


@router.delete(
    "/me/assistant/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        require_feature("assistant"),
        require_assistant_capability(ASSISTANT_CAPABILITY_CHAT),
        Depends(
            audited("user_skill_deleted", "user_skill", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("me.delete_user_skill")
async def delete_user_skill(
    skill_id: uuid.UUID,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            skill = await get_user_skill_or_404(session, current_user.account_id, skill_id)
            await session.delete(skill)

    # ── User-level Context Sources ─────────────────────────────────────────

    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None


class ContextSourceModeUpdate(BaseModel):
    source_mode: str = Field(..., pattern=r"^(always_on|tool|off)$")


# FAR-2682: deliberate JWT-only route. The per-user override layer is keyed on
# the calling account; an ``mk_`` key has no per-user overrides. Do not widen
# this in a credential sweep.
@router.get("/me/assistant/context-sources", dependencies=[require_feature("assistant"), require_assistant_capability(ASSISTANT_CAPABILITY_CHAT)])
@handle_db_errors("me.get_user_context_sources")
async def get_user_context_sources(
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[ContextSourceResponseItem]:
    try:
        async with session.begin():
            service = AssistantContextSourceService(session)
            config = await service.get_effective_config(current_user.organisation_id, current_user.account_id)
            user_overrides = await service.get_user_overrides(current_user.organisation_id, current_user.account_id)
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return service.build_effective_items(config.context_sources, user_overrides)


@router.put(
    "/me/assistant/context-sources/{source_key}",
    dependencies=[
        require_feature("assistant"),
        require_assistant_capability(ASSISTANT_CAPABILITY_CHAT),
        Depends(audited("user_context_source_set", "user_context_source", principal_dep=get_current_tenant_user)),
    ],
)
@handle_db_errors("me.set_user_context_source")
async def set_user_context_source(
    source_key: str,
    req: ContextSourceModeUpdate,
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[ContextSourceResponseItem]:
    try:
        async with session.begin():
            service = AssistantContextSourceService(session)
            await service.set_user_override(
                current_user.organisation_id,
                current_user.account_id,
                source_key,
                req.source_mode,
            )
            config = await service.get_effective_config(current_user.organisation_id, current_user.account_id)
            user_overrides = await service.get_user_overrides(current_user.organisation_id, current_user.account_id)
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return service.build_effective_items(config.context_sources, user_overrides)


@router.delete(
    "/me/assistant/context-sources",
    status_code=status.HTTP_200_OK,
    dependencies=[
        require_feature("assistant"),
        require_assistant_capability(ASSISTANT_CAPABILITY_CHAT),
        Depends(
            audited(
                "user_context_sources_reset",
                "user_context_source",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            ),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        ),
    ],
)
@handle_db_errors("me.reset_user_context_sources")
async def reset_user_context_sources(
    current_user: TenantPrincipal = Depends(get_current_tenant_user),
    session: AsyncSession = Depends(get_db_session),
) -> list[ContextSourceResponseItem]:
    try:
        async with session.begin():
            service = AssistantContextSourceService(session)
            await service.reset_user_overrides(current_user.organisation_id, current_user.account_id)
            config = await service.get_effective_config(current_user.organisation_id, current_user.account_id)
    except ProgrammingError:
        logger.exception(_CODE_ROUTES_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_THIS_FEATURE_NOT_AVAILABLE,
        ) from None

    return service.build_effective_items(config.context_sources, {})
