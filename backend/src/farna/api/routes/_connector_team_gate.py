"""The single connector-team gate every graph-write route enforces (FAR-1515).

A route that materialises a pipeline graph — a confirmed import, a
from-template instantiation, an onboarding/collection install — rewires each
node's ``connector_binding`` to a real org connector and persists the graph with
no team check of its own. Without this gate such a route could persist a
team-owned pipeline pinning ANOTHER TEAM's team-private connector, which every
graph-save path refuses. An org-visibility connector is shared across the
organisation and is never refused (FAR-1618), so only the team-PRIVATE
direction is a mismatch.

The gate reads the bindings the route is about to persist (the already-rewired
ones, in hand without a second read) and raises the same named ``409`` the
graph-save paths raise: ``connector_team_mismatch`` for a boundary crossing, and
the same ``409`` for a binding the team-blind org-scoped read cannot resolve
(``ConnectorBindingMissingError``, FAR-1515 CRITICAL 1). It runs INSIDE the
caller's transaction, so the named 409 rolls the whole write back rather than
leaving half-created entities. An empty binding list has nothing to judge.

This helper exists so the route modules share ONE copy: the predicate was
previously inlined verbatim in ``api/routes/library.py`` and
``api/routes/templates.py``, where a widening applied to one copy would have
silently left the other stale (the duplicate-validation gate caught it).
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
    """Refuse a graph write that pins another team's private connector.

    ``bindings`` are the connector bindings the caller is about to persist;
    ``owner_team_id`` is the pipeline's owner team (``None`` for an org-owned
    pipeline). An empty binding list is a no-op. A boundary crossing or an
    unresolvable binding raises the named ``409``.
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
