"""Shared connector team-visibility gate for the graph-materialising routes.

FAR-1515 MAJOR 4: every path that persists connector bindings onto a pipeline
must refuse a team pipeline that pins ANOTHER team's team-private connector,
exactly as every graph-save path does. ``library`` (import / onboarding /
install) and ``templates`` (from-template) materialise the same bindings, so the
predicate lives here once instead of being inlined identically in both route
modules. An org-visibility connector is shared across the organisation and is
never refused (FAR-1618).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.team_visibility import (
    ConnectorBindingMissingError,
    connector_team_mismatch_detail,
    find_connector_team_mismatches,
)


async def enforce_connector_team_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    owner_team_id: uuid.UUID | None,
    bindings: list[dict[str, Any]],
) -> None:
    """Refuse a materialised graph that pins another team's private connector.

    ``bindings`` are the REWIRED bindings the materialiser just returned (in
    hand without a second read), and this runs INSIDE the materialising
    transaction, so the named 409 rolls the whole write back rather than leaving
    half-created entities. An unresolvable binding raises the same named 409 the
    graph-save paths raise (FAR-1515 CRITICAL 1). An empty binding list is a
    no-op — the gate has nothing to judge.
    """
    if not bindings:
        return
    try:
        mismatches = await find_connector_team_mismatches(
            session,
            org_id=org_id,
            pipeline_owner_team_id=owner_team_id,
            connector_bindings=bindings,
        )
    except ConnectorBindingMissingError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if mismatches:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=connector_team_mismatch_detail(mismatches),
        )
