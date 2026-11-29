"""Air-gap readiness REST API (FAR-1784).

``GET /api/v1/admin/air-gap/readiness`` reports, per registration category,
which curated in-perimeter entries this instance can offer, plus the explicit
known gaps. The payload is the STATIC curated registry (``farna.core.air_gap``):
this slice does not query live connector instances or model backends, so a
category lists ``available`` ids (what the instance *can* offer in-perimeter),
never ``configured`` ones. Every category in ``AIR_GAP_CATEGORIES`` appears
exactly once; a category with no capable entry carries its reason in ``gap`` and
also appears in ``known_gaps``.

Authz: ``org.config`` — the existing org-level configuration READ key (viewer
floor). Viewer breadth is deliberate and appropriate here: the payload is the
same static catalogue ids and gap prose a member already reads from
``GET /api/v1/model-backends/presets`` and the connector-type catalogue, with no
org data, no instances, no secrets and no costs. The read-only
``/api/v1/admin/tiers`` route (also a static catalogue read) rides the same key,
so this surface adds no new permission key and no wider access than the
catalogue it summarises.

Credential kind: ``require_permission_any_credential`` — the same gate the
sibling catalogue read ``GET /api/v1/model-backends/presets`` uses, so an ``mk_``
org API key can read it too. That is also the read-credential ratchet's
documented preference for a NEW non-``mk_``-capable read (widen the route rather
than freeze another JWT-only entry), and nothing here is human-review-only.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from farna.api.dependencies import require_permission_any_credential
from farna.auth.jwt import TenantPrincipal
from farna.core.air_gap import (
    AIR_GAP_CATEGORIES,
    AIR_GAP_KNOWN_GAPS,
    is_air_gap_mode_enabled,
)

router = APIRouter(prefix="/api/v1/admin/air-gap", tags=["admin-air-gap"])


class AirGapCategoryReadiness(BaseModel):
    """One registration category's curated in-perimeter availability."""

    category: str
    #: The curated ids the instance CAN offer in-perimeter (sorted for a stable
    #: wire shape). Empty for a known-gap category.
    available: list[str] = Field(default_factory=list)
    #: The known-gap reason when the category has no capable entry, else null.
    gap: str | None = None


class AirGapReadinessResponse(BaseModel):
    #: Whether air-gap mode is currently on (the same hot-reloadable toggle the
    #: catalogue and profile listings read).
    enabled: bool
    categories: list[AirGapCategoryReadiness] = Field(default_factory=list)
    #: Every category with no capable entry, keyed by category, with its reason.
    known_gaps: dict[str, str] = Field(default_factory=dict)


@router.get("/readiness")
async def get_air_gap_readiness(
    _principal: TenantPrincipal = require_permission_any_credential("org.config"),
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
    return AirGapReadinessResponse(
        enabled=is_air_gap_mode_enabled(),
        categories=categories,
        known_gaps=dict(AIR_GAP_KNOWN_GAPS),
    )
