"""Shared lookup of active pipelines for background sweeps.

Returns every non-deleted pipeline whose owning organisation is active, as
``(pipeline_id, organisation_id)`` pairs. Both the autonomy signal sweep and
the guardrail evasion sweep iterate the same target set.
"""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa

from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline

__all__ = ["list_active_pipeline_org_pairs"]


async def list_active_pipeline_org_pairs(session: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Return ``(pipeline_id, organisation_id)`` for active orgs' live pipelines."""
    rows = (
        await session.execute(
            sa.select(Pipeline.id, Pipeline.organisation_id)
            .join(Organisation, Organisation.id == Pipeline.organisation_id)
            .where(
                Organisation.status == "active",
                Pipeline.deleted_at.is_(None),
            )
        )
    ).all()
    return [(row[0], row[1]) for row in rows]
