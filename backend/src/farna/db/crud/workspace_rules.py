"""Persistence seam for the read-only workspace rules state on the organisation row."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.organisation import Organisation
from farna.workspace_rules import WorkspaceRulesRecord, parse_workspace_rules_state

__all__ = ["load_workspace_rules"]


async def load_workspace_rules(session: AsyncSession, *, organisation_id: uuid.UUID) -> WorkspaceRulesRecord | None:
    """Return the organisation's parsed workspace rules state, or ``None`` when absent."""
    result = await session.execute(select(Organisation.workspace_rules_json).where(Organisation.id == organisation_id))
    payload = result.scalar_one_or_none()
    if payload is None:
        return None
    return parse_workspace_rules_state(payload)
