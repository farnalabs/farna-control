"""Shared connector team-binding gate for route writers.

Every route that persists connector bindings outside the graph-save command
(library import confirm, create-from-template) refuses a binding that crosses a
team boundary. The predicate itself lives in
:mod:`farna.core.team_visibility`; this module wraps it with the route-layer
HTTP refusal so the two callers share one implementation instead of copying the
same statement block and letting the copies drift.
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
    """Refuse a graph write that pins another team's team-private connector.

    An empty binding list is a no-op. A binding the org-scoped read cannot
    resolve raises the same named 409 as the graph-save paths
    (``ConnectorBindingMissingError``); a cross-team mismatch raises
    ``connector_team_mismatch``.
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
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=connector_team_mismatch_detail(mismatches))
