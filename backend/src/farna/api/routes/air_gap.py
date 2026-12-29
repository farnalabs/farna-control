"""Air-gap readiness REST API (FAR-1784, FAR-2978).

``GET /api/v1/admin/air-gap/readiness`` reports, per registration category,
which curated in-perimeter entries this instance can offer, plus the explicit
known gaps. The category payload itself is the STATIC curated registry
(``farna.core.air_gap``): a category lists ``available`` ids (what the instance
*can* offer in-perimeter), never ``configured`` ones. Every category in
``AIR_GAP_CATEGORIES`` appears exactly once; a category with no capable entry
carries its reason in ``gap`` and also appears in ``known_gaps``.

FAR-2978 adds ``incompatible_configured``: a factual count, per instance class,
of the org's existing connector instances / model backends / environment
profiles whose type is NOT air-gap capable. Those records are retained and stay
visible so audit and history keep resolving them; air-gap mode filters the
creation catalogues and refuses a non-in-perimeter dispatch substrate rather
than hiding or deleting a stored record. The counts are reported in both modes
because they describe configured state, not the switch. Nothing is mutated here.

Authz: ``org.config`` — the existing org-level configuration READ key (viewer
floor). Viewer breadth is deliberate and appropriate here: the category payload
is the same static catalogue ids and gap prose a member already reads from
``GET /api/v1/model-backends/presets`` and the connector-type catalogue, and the
``incompatible_configured`` counts are aggregate integers with no instance ids,
names, config, secrets or costs. The read-only ``/api/v1/admin/tiers`` route
(also a static catalogue read) rides the same key, so this surface adds no new
permission key and no wider access than the catalogue it summarises.

Credential kind: ``require_permission_any_credential`` — the same gate the
sibling catalogue read ``GET /api/v1/model-backends/presets`` uses, so an ``mk_``
org API key can read it too. That is also the read-credential ratchet's
documented preference for a NEW non-``mk_``-capable read (widen the route rather
than freeze another JWT-only entry), and nothing here is human-review-only.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission_any_credential
from farna.auth.dependencies import apply_principal_credential_scope
from farna.auth.jwt import TenantPrincipal
from farna.core.air_gap import (
    AIR_GAP_CAPABLE_CONNECTOR_TYPES,
    AIR_GAP_CAPABLE_MODEL_PROVIDERS,
    AIR_GAP_CAPABLE_PROVIDER_TYPES,
    AIR_GAP_CATEGORIES,
    AIR_GAP_KNOWN_GAPS,
    is_air_gap_mode_enabled,
)
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.rls import set_rls_org, set_rls_user_context

router = APIRouter(prefix="/api/v1/admin/air-gap", tags=["admin-air-gap"])

_CODE_AIR_GAP_READINESS = "air_gap.get_air_gap_readiness"


class AirGapCategoryReadiness(BaseModel):
    """One registration category's curated in-perimeter availability."""

    category: str
    #: The curated ids the instance CAN offer in-perimeter (sorted for a stable
    #: wire shape). Empty for a known-gap category.
    available: list[str] = Field(default_factory=list)
    #: The known-gap reason when the category has no capable entry, else null.
    gap: str | None = None


class AirGapIncompatibleConfigured(BaseModel):
    """How many existing instances of each class air-gap mode cannot use.

    These records are retained and remain visible for audit rather than hidden
    or deleted. The counts are aggregate integers — no ids, names or
    configuration cross the wire here.
    """

    connectors: int = 0
    model_backends: int = 0
    environment_profiles: int = 0


class AirGapReadinessResponse(BaseModel):
    #: Whether air-gap mode is currently on (the same hot-reloadable toggle the
    #: catalogue and profile listings read).
    enabled: bool
    categories: list[AirGapCategoryReadiness] = Field(default_factory=list)
    #: Every category with no capable entry, keyed by category, with its reason.
    known_gaps: dict[str, str] = Field(default_factory=dict)
    #: Existing instances whose type cannot run air-gapped, by class. Factual in
    #: both modes; the mode only decides whether their use is blocked.
    incompatible_configured: AirGapIncompatibleConfigured = Field(default_factory=AirGapIncompatibleConfigured)


async def _count_incompatible(session: AsyncSession, organisation_id: uuid.UUID) -> AirGapIncompatibleConfigured:
    """Count the org's non-deleted instances whose type is not air-gap capable.

    RLS must already be active on ``session`` (the caller scopes it inside the
    transaction) and each statement also carries an explicit org predicate, so
    the count is correct on every backend. Nothing is written.
    """
    connectors = (
        await session.execute(
            select(func.count())
            .select_from(ConnectorInstance)
            .where(
                ConnectorInstance.organisation_id == organisation_id,
                ConnectorInstance.deleted_at.is_(None),
                ConnectorInstance.connector_type_id.notin_(sorted(AIR_GAP_CAPABLE_CONNECTOR_TYPES)),
            )
        )
    ).scalar_one()
    model_backends = (
        await session.execute(
            select(func.count())
            .select_from(ModelBackend)
            .where(
                ModelBackend.organisation_id == organisation_id,
                ModelBackend.provider.notin_(sorted(AIR_GAP_CAPABLE_MODEL_PROVIDERS)),
            )
        )
    ).scalar_one()
    environment_profiles = (
        await session.execute(
            select(func.count())
            .select_from(EnvironmentProfile)
            .where(
                EnvironmentProfile.organisation_id == organisation_id,
                EnvironmentProfile.deleted_at.is_(None),
                EnvironmentProfile.provider_type.notin_(sorted(AIR_GAP_CAPABLE_PROVIDER_TYPES)),
            )
        )
    ).scalar_one()
    return AirGapIncompatibleConfigured(
        connectors=int(connectors),
        model_backends=int(model_backends),
        environment_profiles=int(environment_profiles),
    )


@router.get("/readiness")
@handle_db_errors(_CODE_AIR_GAP_READINESS)
async def get_air_gap_readiness(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: TenantPrincipal = require_permission_any_credential("org.config"),
) -> AirGapReadinessResponse:
    """Report per-category in-perimeter availability for this instance."""
    categories = [
        AirGapCategoryReadiness(
            category=category,
            available=sorted(entries),
            gap=AIR_GAP_KNOWN_GAPS.get(category),
        )
        for category, entries in AIR_GAP_CATEGORIES.items()
    ]
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await apply_principal_credential_scope(session, principal)
        incompatible = await _count_incompatible(session, principal.organisation_id)
    return AirGapReadinessResponse(
        enabled=is_air_gap_mode_enabled(),
        categories=categories,
        known_gaps=dict(AIR_GAP_KNOWN_GAPS),
        incompatible_configured=incompatible,
    )
