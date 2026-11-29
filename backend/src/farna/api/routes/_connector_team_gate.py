"""Shared connector-team gate for graph-save paths that persist bindings.

FAR-1515 MAJOR 4: a graph-save path that accepts caller-supplied connector
bindings must refuse a team pipeline pinning ANOTHER team's team-private
connector. The rule and its team-visibility predicates live in
:mod:`farna.core.team_visibility`; this module is the single HTTP-facing
enforcement helper so every route that persists bindings (library import,
from-template materialisation, ...) applies the same named 409 instead of
copying the body, which lets one copy drift from the others.

An org-visibility connector is shared across the organisation and never
refused (FAR-1618). An empty binding list has nothing to judge and is a no-op.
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
    """Refuse bindings that pin another team's team-private connector.

    Raises the named 409 on an unresolvable binding
    (:class:`ConnectorBindingMissingError`) or on a team mismatch. Call it
    INSIDE the mutation transaction so the 409 rolls the whole write back rather
    than leaving half-created entities.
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
