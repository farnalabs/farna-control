"""ViewModel aggregate API.

GET /api/v1/me       — current user info (canonical; auth/me also works)
GET /api/v1/viewmodel/current — single-request aggregate for the frontend
GET /api/v1/plan     — caller-scoped effective plan/flag bootstrap (any member)
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_FEATURE_NOT_AVAILABLE
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import get_db_session
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.entitlements import all_entitlements, plan_entitlements
from farna.core.feature_flags import (
    PlanContext,
    effective_feature_flags,
    effective_flag_resolutions,
    feature_category,
    feature_display_name,
    feature_non_configurable_reason,
    feature_overrides_from_settings,
    org_flag_positions_from_settings,
    resolve_effective_license,
    resolve_plan_context,
)
from farna.db.crud.account import get_account_by_id
from farna.db.crud.base import PageResult
from farna.db.crud.observation_capture import CaptureDegradedSummary, summarize_capture_degradation_for_runs
from farna.db.crud.organisation import get_organisation
from farna.db.crud.pipeline import list_pipelines
from farna.db.crud.run import list_runs
from farna.db.crud.team_membership import list_team_memberships_for_account
from farna.db.models.account import Account
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.db.soft_delete import include_soft_deleted
from farna.lifecycle import HITL_ACTIONABLE_RUN_STATUSES
from farna.settings import Settings, get_settings

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_VIEWMODEL_PLAN_BOOTSTRAP = "viewmodel.plan_bootstrap"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_VIEWMODEL_VIEWMODEL_CURRENT = "viewmodel.viewmodel_current"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_VIEWMODEL_ME = "viewmodel.me"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_COMMUNITY = "community"

logger = logging.getLogger(__name__)

# Keys from settings_json that are safe to expose in the API response.
# Secret fields (license_key, smtp_password, api keys) are excluded.
_SAFE_ORG_SETTINGS_KEYS = frozenset(
    {
        "logo_url",
        "feature_overrides",
        "timezone",
        "locale",
    }
)

router = APIRouter(tags=["viewmodel"])

# ---------------------------------------------------------------------------
# Shared sub-schemas
# ---------------------------------------------------------------------------


class UserInfo(BaseModel):
    username: str


class OrganisationInfo(BaseModel):
    org_id: uuid.UUID
    org_name: str
    settings: dict[str, object]


class TeamMembershipInfo(BaseModel):
    team_id: uuid.UUID
    team_role: str


class MeResponse(BaseModel):
    user: UserInfo
    org: OrganisationInfo
    team_memberships: list[TeamMembershipInfo]
    team_memberships_truncated: bool
    org_role: str
    preferences: dict[str, Any] = Field(default_factory=dict)
    is_system_admin: bool = False
    must_change_password: bool = False


class PipelineSummary(BaseModel):
    id: uuid.UUID
    name: str
    visibility: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RunSummary(BaseModel):
    id: uuid.UUID
    pipeline_id: uuid.UUID
    status: str
    trigger_type: str
    # FAR-1141 / ADR-042: ``/viewmodel/current`` is a claim-ready run surface, so
    # it carries the run's execution origin ('dispatched' / NULL) exactly like the
    # REST list and detail. Additive + nullable: pre-column rows and runs Modulo
    # executed itself read NULL.
    execution_origin: str | None = None
    created_at: datetime
    # OBS-07: a capture-degraded complete run must never read as plain Complete
    # on the recent-runs surface; derived from observation_captures rows.
    capture_degraded: bool = False
    degraded_capture_count: int = 0
    degraded_capture_classes: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class PendingHitlReview(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    pipeline_id: uuid.UUID
    review_id: str
    claimed_by: uuid.UUID | None
    expires_at: datetime | None
    required_team_id: uuid.UUID | None = None
    required_team_name: str | None = None

    model_config = ConfigDict(from_attributes=True)


class LicenseInfo(BaseModel):
    tier: str = _DUP_COMMUNITY
    features: list[str] = Field(default_factory=list)
    is_valid: bool = True


class FeatureFlagInfo(BaseModel):
    name: str
    display_name: str | None = None
    description: str
    tier: str
    active: bool
    category: str | None = None
    non_configurable_reason: str | None = None


class PlanInfo(BaseModel):
    tier: str
    daily_spend_limit: float | None = None


class PlanLicenseInfo(BaseModel):
    """Effective-licence view served by ``GET /api/v1/plan`` (FAR-1806).

    ``tier`` is the plan context's resolved tier; ``expires_at`` / ``org_id``
    come from the same licence-ladder rung the admin ``/api/v1/admin/license``
    resolver walks, so a member reads the licence view without hitting an
    admin-permission-gated endpoint.
    """

    tier: str
    expires_at: str | None = None
    org_id: str | None = None


class PlanFlagInfo(BaseModel):
    """One effective feature flag in the ``/api/v1/plan`` payload.

    Mirrors the admin feature-flag list's ``flags[]`` vocabulary
    (``currently_active`` / ``depends_on`` included) so a client reading
    either endpoint maps the same field names.

    FAR-3311: ``source`` records WHERE the effective ``currently_active`` came
    from — ``instance`` (the instance layer decided it: the per-install kill
    switch ``feature_flag_catalog.is_active = false`` or a system-level test
    override), ``organisation`` (an org ``feature_overrides`` entry decided it)
    or ``default`` (the tier/entitlement/default-OFF state stands).
    ``currently_active`` folds the org override in, so without ``source`` a
    client could not tell "disabled on this instance" from "disabled for this
    organisation"; the remedies differ. It is derived from the same single
    resolver that produces ``currently_active``: instance provenance comes from
    the instance layer's own availability, not from the folded
    ``currently_active``.

    FAR-3345: ``organisation_position`` is the organisation's own enablement
    position for this flag — ``off`` / ``available`` / ``on`` — or ``None``
    when the organisation has no explicit entry (inherit the registry default).
    It is the raw organisation layer (legacy boolean entries read as ``on`` /
    ``off``), independent of the effective state: ``Available`` and ``On`` both
    make the flag allowed (``currently_active`` true) and differ only in the
    default sidebar membership, which the client decides from this field
    without a second request. The effective state still comes from the shared
    resolver, so an instance kill wins over any organisation position.

    FAR-3488: ``display_name``, ``category`` and ``non_configurable_reason`` are
    the backend-owned display and grouping metadata for the Admin Features
    page — never inferred from ``name`` by a client. ``display_name`` keeps true
    acronym casing; ``category`` is one of ``optional`` / ``core`` /
    ``not_configurable`` (fail-closed, so a category-less feature is never
    presented as configurable); ``non_configurable_reason`` is the enum key
    explaining a ``not_configurable`` grouping (``None`` for optional/core).
    """

    name: str
    display_name: str | None = None
    description: str
    tier: str
    currently_active: bool
    category: str | None = None
    non_configurable_reason: str | None = None
    depends_on: list[str] | None = None
    source: str
    organisation_position: str | None = None


class PlanEntitlementInfo(BaseModel):
    """One commercial entitlement in the ``/api/v1/plan`` payload (FAR-2665).

    ``granted`` is the licence answer; ``flags`` is the behaviour flags the
    entitlement covers. The client derives BOTH directions from this list — the
    granted set that gates a route, and the flag -> entitlement mapping that
    tells a commercial lock from an organisation-disabled flag — so the SPA
    never needs a second source (a manifest tier or a hardcoded map) that can
    drift from the backend.
    """

    key: str
    name: str
    description: str
    granted: bool
    flags: list[str]


class PlanBootstrapResponse(BaseModel):
    """Caller-scoped effective plan + feature bootstrap (FAR-1806).

    Readable by ANY authenticated member of their own org (no instance-admin
    permission), with the org ``feature_overrides`` overlay applied and the
    FULL known flag set present — inactive flags carry
    ``currently_active: false`` rather than being omitted.

    FAR-2665 adds ``entitlements``: the commercial capability set (Identity /
    Audit and evidence / Cost governance) with what the licence grants, so a
    commercial gate is answered from the plan payload rather than from a
    per-view tier prop.
    """

    license: PlanLicenseInfo
    dev_mode: bool
    flags: list[PlanFlagInfo]
    entitlements: list[PlanEntitlementInfo] = Field(default_factory=list)


class ViewModelCurrent(BaseModel):
    user: UserInfo
    org: OrganisationInfo
    org_role: str
    team_memberships: list[TeamMembershipInfo]
    team_memberships_truncated: bool
    preferences: dict[str, Any]
    feature_flags: list[FeatureFlagInfo]
    plan: PlanInfo
    pipelines: list[PipelineSummary]
    pipelines_total: int
    recent_runs: list[RunSummary]
    runs_total: int
    pending_hitl_reviews: list[PendingHitlReview]
    is_system_admin: bool = False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/api/v1/license")
@handle_db_errors("viewmodel.license_info")
async def license_info(
    settings: Settings = Depends(get_settings),
) -> LicenseInfo:
    try:
        return _resolve_license_info(settings)
    except Exception:
        logger.exception("license_info")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve license information",
        ) from None


def _resolve_license_info(settings: Settings) -> LicenseInfo:
    """Resolve the public licence view from the deployment-level licence ladder.

    FAR-1720: this endpoint is unauthenticated and org-less, so it mirrors
    rungs 2 and 3 of the shared ``core.feature_flags.resolve_effective_license``
    walk (called with no org, so the org-level rung does not apply):

    1. System-level in-memory licence (``store_license()``) — its tier and
       features are reported, ``is_valid=True``.
    2. System-level env-var licence (``settings.license_key``) — only
       reported when ``parse_and_verify`` confirms it; an unverifiable key
       falls through (never trusted on mere presence).
    3. No valid licence — ``tier="community"``, no features,
       ``is_valid=False``.

    The response shape stays ``LicenseInfo`` (tier / features / is_valid);
    neither the raw key nor org-scoped fields are exposed.
    """
    data = resolve_effective_license(settings, None)
    if data is None:
        return LicenseInfo(tier=_DUP_COMMUNITY, features=[], is_valid=False)
    return LicenseInfo(tier=data.tier, features=list(data.features), is_valid=True)


@router.get("/api/v1/me")
@handle_db_errors(_DUP_VIEWMODEL_ME)
async def me(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> MeResponse:
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            await set_rls_user_context(session, current_user.account_id, current_user.org_role or "admin")
            memberships = await list_team_memberships_for_account(session, current_user.account_id)
            account = await get_account_by_id(session, current_user.account_id)
    except ProgrammingError:
        logger.exception(_DUP_VIEWMODEL_ME)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _DUP_VIEWMODEL_ME)
        logger.exception("me.failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database error while loading user info.",
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("me.failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load user info.",
        ) from None

    return MeResponse(
        user=UserInfo(username=current_user.username),
        org=OrganisationInfo(
            org_id=current_user.organisation_id,
            org_name="Farna Control",
            settings={},
        ),
        team_memberships=[TeamMembershipInfo(team_id=m.team_id, team_role=m.role) for m in memberships],
        team_memberships_truncated=False,
        org_role=current_user.org_role,
        preferences=account.preferences if account is not None else {},
        is_system_admin=current_user.is_system_admin,
        must_change_password=bool(account.must_change_password) if account is not None else False,
    )


def _feature_flag_infos(plan_ctx: Any, org: Any) -> list[FeatureFlagInfo]:
    """The full known flag set with the org ``feature_overrides`` overlay."""
    # FAR-1806: the full known flag set with the org ``feature_overrides``
    # overlay — NOT ``list_enabled_features()`` (active-only, no overlay), which
    # disagreed with the admin endpoint on the same org and dropped default-OFF
    # flags the client needs to resolve chrome. Shared helper:
    # ``core.feature_flags.effective_feature_flags``.
    effective_features = effective_feature_flags(plan_ctx, _org_feature_overrides(org))
    return [
        FeatureFlagInfo(
            name=flag.name,
            display_name=feature_display_name(flag.name),
            description=flag.description,
            tier=flag.tier,
            active=flag.currently_active,
            category=feature_category(flag.name),
            non_configurable_reason=feature_non_configurable_reason(flag.name),
        )
        for flag in effective_features
    ]


def _org_info(org: Any, current_user: AuthenticatedPrincipal) -> OrganisationInfo:
    """The caller's org block, with the system-admin fallback."""
    org_id = org.id if org else current_user.organisation_id or uuid.uuid4()
    org_name = org.name if org else "System Admin"
    settings = {k: v for k, v in (org.settings_json or {}).items() if k in _SAFE_ORG_SETTINGS_KEYS} if org else {}
    return OrganisationInfo(org_id=org_id, org_name=org_name, settings=settings)


def _plan_info(settings: Settings, org: Any) -> PlanInfo:
    """The plan block, including the org's optional daily spend limit."""
    daily_spend_limit = float(org.daily_spend_limit) if org is not None and org.daily_spend_limit is not None else None
    return PlanInfo(tier=_resolve_tier(settings, org=org), daily_spend_limit=daily_spend_limit)


def _pipeline_summaries(pipelines_page: Any) -> tuple[list[PipelineSummary], int]:
    """Validated pipeline summaries plus the page total (empty when absent)."""
    if pipelines_page is None:
        return [], 0
    return [PipelineSummary.model_validate(p) for p in pipelines_page.items], pipelines_page.total


def _run_summaries(
    runs_page: Any,
    capture_by_run: dict[uuid.UUID, CaptureDegradedSummary] | None = None,
) -> tuple[list[RunSummary], int]:
    """Validated recent-run summaries plus the page total (empty when absent)."""
    if runs_page is None:
        return [], 0
    summaries: list[RunSummary] = []
    for run in runs_page.items:
        data = RunSummary.model_validate(run).model_dump()
        capture = (capture_by_run or {}).get(run.id, CaptureDegradedSummary())
        data["capture_degraded"] = capture.capture_degraded
        data["degraded_capture_count"] = capture.degraded_capture_count
        data["degraded_capture_classes"] = list(capture.degraded_capture_classes)
        summaries.append(RunSummary.model_validate(data))
    return summaries, runs_page.total


@router.get("/api/v1/viewmodel/current")
@handle_db_errors(_DUP_VIEWMODEL_VIEWMODEL_CURRENT)
async def viewmodel_current(
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    view_as_team: uuid.UUID | None = Query(None),
) -> ViewModelCurrent:
    if view_as_team is not None and current_user.org_role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can use view_as_team")

    try:
        fetched = await _fetch_viewmodel(session, current_user, settings, view_as_team)
    except ProgrammingError:
        logger.exception(_DUP_VIEWMODEL_VIEWMODEL_CURRENT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _DUP_VIEWMODEL_VIEWMODEL_CURRENT)
        logger.exception("viewmodel.current_failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database error while loading viewmodel data.",
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("viewmodel.current_failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load viewmodel data.",
        ) from None

    org = fetched.org
    pipelines, pipelines_total = _pipeline_summaries(fetched.pipelines_page)
    recent_runs, runs_total = _run_summaries(fetched.runs_page, fetched.capture_by_run)
    return ViewModelCurrent(
        user=UserInfo(username=current_user.username),
        org=_org_info(org, current_user),
        org_role=current_user.org_role or "",
        team_memberships=[TeamMembershipInfo(team_id=m.team_id, team_role=m.role) for m in fetched.memberships],
        team_memberships_truncated=False,
        preferences=fetched.account.preferences,
        feature_flags=_feature_flag_infos(fetched.plan_ctx, org),
        plan=_plan_info(settings, org),
        pipelines=pipelines,
        pipelines_total=pipelines_total,
        recent_runs=recent_runs,
        runs_total=runs_total,
        pending_hitl_reviews=[PendingHitlReview.model_validate(h) for h in fetched.pending_hitl],
        is_system_admin=current_user.is_system_admin,
    )


@router.get("/api/v1/plan")
@handle_db_errors(_DUP_VIEWMODEL_PLAN_BOOTSTRAP)
async def plan_bootstrap(
    session: AsyncSession = Depends(get_db_session),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> PlanBootstrapResponse:
    """Caller-scoped effective plan bootstrap, readable by any authenticated member.

    FAR-1806: the client's plan/tier/feature bootstrap previously read the
    instance-admin-only ``/api/v1/admin/feature-flags`` (and
    ``/api/v1/admin/license``), so every non-admin ran the app on permanently
    wrong defaults (tier ``community``, ``dev_mode`` false, no flags). This
    endpoint serves the same caller-scoped truth — effective tier, dev mode,
    licence view, and the FULL effective flag set with the org
    ``feature_overrides`` overlay — with no permission beyond authentication
    against the caller's own org. The admin endpoints keep their
    system-admin/permission gates for the inspection and toggle UI.

    Failure ladder mirrors ``viewmodel_current``: ProgrammingError -> 501,
    SQLAlchemyError -> 503, HTTPException re-raised, Exception -> 500.
    """
    try:
        async with session.begin():
            await set_rls_org(session, current_user.organisation_id)
            await set_rls_user_context(session, current_user.account_id, current_user.org_role or "")
            org = await _resolve_viewmodel_org(session, current_user)
            plan_ctx = await resolve_plan_context(settings, session, org=org)
    except ProgrammingError:
        logger.exception(_DUP_VIEWMODEL_PLAN_BOOTSTRAP)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _DUP_VIEWMODEL_PLAN_BOOTSTRAP)
        logger.exception("viewmodel.plan_failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database error while loading plan data.",
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("viewmodel.plan_failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load plan data.",
        ) from None

    org_positions = _org_feature_positions(org)
    resolutions = effective_flag_resolutions(plan_ctx, _org_feature_overrides(org))
    expires_at, license_org_id = _resolve_license_expiry(settings, org)
    granted = plan_entitlements(plan_ctx)
    return PlanBootstrapResponse(
        license=PlanLicenseInfo(tier=plan_ctx.tier(), expires_at=expires_at, org_id=license_org_id),
        dev_mode=bool(settings.dev_mode),
        entitlements=[
            PlanEntitlementInfo(
                key=entitlement.key,
                name=entitlement.name,
                description=entitlement.description,
                granted=entitlement.key in granted,
                flags=list(entitlement.flags),
            )
            for entitlement in all_entitlements()
        ],
        flags=[
            PlanFlagInfo(
                name=flag.name,
                display_name=flag.display_name,
                description=flag.description,
                tier=flag.tier,
                currently_active=flag.currently_active,
                category=flag.category,
                non_configurable_reason=flag.non_configurable_reason,
                depends_on=flag.depends_on,
                source=resolution.source,
                organisation_position=org_positions.get(flag.name),
            )
            for flag, resolution in resolutions
        ],
    )


def _org_feature_overrides(org: Organisation | None) -> dict[str, bool]:
    """The org's ``feature_overrides`` map (bool entries only); ``{}`` without an org.

    The read is in-memory — the caller already loaded the org row — so no
    extra DB round-trip. The bool-only / malformed-settings rule itself lives
    in the shared ``core.feature_flags.feature_overrides_from_settings`` —
    the same reader the admin feature-flag list uses — so this payload and the
    admin endpoint cannot drift: only ``bool`` entries count as an override
    (``1``/``0`` and other truthy junk are ignored), so a malformed settings
    entry can never flip a flag's reported state.
    """
    if org is None:
        return {}
    return feature_overrides_from_settings(getattr(org, "settings_json", None))


def _org_feature_positions(org: Organisation | None) -> dict[str, str]:
    """The org's ``feature_overrides`` entries as canonical positions FAR-3345.

    Same in-memory read and malformed-settings rule as ``_org_feature_overrides``,
    through the shared ``core.feature_flags.org_flag_positions_from_settings``
    reader (legacy booleans map ``true`` -> ``on``, ``false`` -> ``off``; an
    absent entry is absent from the map and surfaces as ``None`` on the plan
    payload, meaning inherit the registry default).
    """
    if org is None:
        return {}
    return org_flag_positions_from_settings(getattr(org, "settings_json", None))


def _resolve_license_expiry(settings: Settings, org: Organisation | None) -> tuple[str | None, str | None]:
    """``(expires_at, org_id)`` of the effective licence for ``GET /api/v1/plan``.

    Delegates the rung walk to the shared session-free
    ``core.feature_flags.resolve_effective_license`` — the same walk
    ``admin_license._resolve_effective_license`` and rungs 1-3 of
    ``core.feature_flags._resolve_paid_plan`` use: org-level key, then the
    in-memory licence, then the env-var key — every key verified, never
    trusted on mere presence (FAR-1733). Returns ``(None, None)`` when no
    valid licence resolves.

    Display-only: the payload's ``license.tier`` comes from the plan context,
    which walks the identical rungs, so tier and expiry always describe the
    same licence.
    """
    data = resolve_effective_license(settings, org)
    if data is None:
        return None, None
    return data.expires_at or None, data.org_id or None


def _resolve_tier(settings: Settings, org: Any | None = None) -> str:
    """Resolve the deployment tier for ``/viewmodel/current``'s ``plan.tier``.

    Delegates to the shared canonical licence ladder
    (``core.feature_flags.resolve_effective_license``): org-level key, then
    the in-memory licence, then the env-var key — each key trusted only after
    verification (never on mere presence, FAR-1733) so this resolver cannot
    disagree with ``_resolve_license_info`` / ``_resolve_license_expiry`` for
    the same deployment state. Falls back to ``community``.
    """
    data = resolve_effective_license(settings, org)
    return data.tier if data is not None else _DUP_COMMUNITY


# ---------------------------------------------------------------------------
# /viewmodel/current fetch helpers
# ---------------------------------------------------------------------------


@dataclass
class _ViewModelFetch:
    """DB-fetched inputs for one ``/viewmodel/current`` response."""

    org: Organisation | None
    account: Account
    memberships: list[TeamMembership]
    pipelines_page: PageResult[Pipeline] | None
    runs_page: PageResult[Run] | None
    pending_hitl: list[PendingHitlReview]
    plan_ctx: PlanContext
    capture_by_run: dict[uuid.UUID, CaptureDegradedSummary]


async def _fetch_viewmodel(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    settings: Settings,
    view_as_team: uuid.UUID | None,
) -> _ViewModelFetch:
    """Fetch everything ``/viewmodel/current`` aggregates, inside one transaction.

    ``HTTPException`` raised here (400/404 validation) propagates to the
    endpoint's exception ladder, which re-raises it untouched.
    """
    async with session.begin():
        await set_rls_org(session, current_user.organisation_id)
        await set_rls_user_context(session, current_user.account_id, current_user.org_role or "")

        await _require_view_as_team_scope(session, current_user, view_as_team)

        org = await _resolve_viewmodel_org(session, current_user)

        account = await get_account_by_id(session, current_user.account_id)
        if account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

        memberships = await list_team_memberships_for_account(session, current_user.account_id)

        pipelines_page: PageResult[Pipeline] | None
        runs_page: PageResult[Run] | None
        pending_hitl: list[PendingHitlReview]
        capture_by_run: dict[uuid.UUID, CaptureDegradedSummary]
        if current_user.organisation_id is not None:
            pipelines_page, runs_page, pending_hitl = await _load_org_dashboard(
                session,
                current_user.organisation_id,
                memberships,
            )
            recent_run_ids = [run.id for run in runs_page.items] if runs_page is not None else []
            capture_by_run = await summarize_capture_degradation_for_runs(session, run_ids=recent_run_ids) if recent_run_ids else {}
        else:
            pipelines_page = None
            runs_page = None
            pending_hitl = []
            capture_by_run = {}

        plan_ctx = await resolve_plan_context(settings, session, org=org)

    return _ViewModelFetch(
        org=org,
        account=account,
        memberships=memberships,
        pipelines_page=pipelines_page,
        runs_page=runs_page,
        pending_hitl=pending_hitl,
        plan_ctx=plan_ctx,
        capture_by_run=capture_by_run,
    )


async def _require_view_as_team_scope(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
    view_as_team: uuid.UUID | None,
) -> None:
    """Validate a ``view_as_team`` request: 400 without an org, 404 for an unknown team."""
    if view_as_team is None:
        return
    if current_user.organisation_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot use view_as_team without an organisation",
        )
    team_result = await session.execute(
        select(Team).where(
            Team.id == view_as_team,
            Team.organisation_id == current_user.organisation_id,
            Team.deleted_at.is_(None),
        )
    )
    if team_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")


async def _resolve_viewmodel_org(
    session: AsyncSession,
    current_user: AuthenticatedPrincipal,
) -> Organisation | None:
    """Load the caller's organisation (404 when missing); system admins may have none."""
    if current_user.organisation_id is None:
        if not current_user.is_system_admin:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")
        return None
    org = await get_organisation(session, current_user.organisation_id)
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")
    return org


async def _load_org_dashboard(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    memberships: list[TeamMembership],
) -> tuple[PageResult[Pipeline], PageResult[Run], list[PendingHitlReview]]:
    """Load the org-scoped dashboard slice: pipelines, runs, pending HITL reviews."""
    pipelines_page = await list_pipelines(session, page=1, page_size=20, organisation_id=organisation_id)
    runs_page = await list_runs(session, organisation_id=organisation_id, page=1, page_size=10)

    user_team_ids = [m.team_id for m in memberships]
    pending_hitl = await _fetch_pending_hitl_reviews(session, organisation_id, user_team_ids)

    return pipelines_page, runs_page, pending_hitl


async def _fetch_pending_hitl_reviews(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    user_team_ids: list[uuid.UUID],
) -> list[PendingHitlReview]:
    """Pending HITL claims visible to the user, restricted to actionable run statuses.

    FAR-645: join ``runs`` and filter to the actionable run statuses —
    identical semantics to the org pending list
    (``HITLManager.list_pending``). Without the filter, gates on
    terminal runs still rendered on the dashboard and claiming
    them 409'd.
    """
    hitl_query = (
        select(HitlClaim, Team.name.label("required_team_name"))
        .outerjoin(Team, HitlClaim.required_team_id == Team.id)
        .join(Run, HitlClaim.run_id == Run.id)
        .where(
            HitlClaim.organisation_id == organisation_id,
            HitlClaim.decision.is_(None),
            Run.status.in_(HITL_ACTIONABLE_RUN_STATUSES),
        )
    )
    hitl_query = hitl_query.where(HitlClaim.required_team_id.is_(None) | HitlClaim.required_team_id.in_(user_team_ids)) if user_team_ids else hitl_query.where(HitlClaim.required_team_id.is_(None))

    # FAR-1653: include_soft_deleted so a soft-deleted required
    # team's name still renders on this historical read (the
    # outer join would otherwise NULL the label via the global
    # soft-delete filter's ON-clause criteria).
    # ``Select[Any]`` cast: include_soft_deleted's ``T: Select[Any]``
    # bound rejects the concrete ``Select[HitlClaim, str]`` the
    # entity-plus-column select infers (SQLAlchemy's type parameters
    # are invariant) — same pattern as lifecycle_maps/pipelines
    # scope reads. Cast the helper's result back to the concrete
    # two-column shape so row unpacking keeps its element types.
    pending_hitl_result = await session.execute(cast("Select[HitlClaim, str]", include_soft_deleted(cast(Select[Any], hitl_query))))
    return [
        PendingHitlReview(
            id=h.id,
            run_id=h.run_id,
            pipeline_id=h.pipeline_id,
            review_id=h.review_id,
            claimed_by=h.account_id,
            expires_at=h.expires_at,
            required_team_id=h.required_team_id,
            required_team_name=team_name,
        )
        for h, team_name in pending_hitl_result.all()
    ]
