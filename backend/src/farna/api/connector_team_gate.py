"""Shared HTTP connector-team gate for route write paths (FAR-1515, FAR-1618).

``farna.core.team_visibility`` owns the team-visibility predicate and the
``ConnectorBindingMissingError`` / mismatch-detail machinery, but it is pure
logic — it never raises an HTTP error. Every graph-write route that persists
connector bindings must convert that outcome into the SAME named 409
``connector_team_mismatch`` inside its own transaction (FAR-1515 MAJOR 4), so
the refusal rolls the whole write back instead of leaving half-created
entities. This module is the single HTTP-level wrapper every one of those
routes delegates to — pipeline graph saves
(``routes.pipelines._enforce_connector_team_bindings``), trigger connector
scope (``routes.triggers._validate_connector_instance_team_scope``), and the
library/template import gates (``routes.library``, ``routes.templates``) — so
the conversion cannot drift between them; a widening applied here reaches every
caller at once. (The MCP graph-write tool maps the same outcome to its own dict
result and the connector-visibility downgrade recomputes its own mismatches, so
neither inlines this HTTP conversion.)

Only the team-PRIVATE direction is refused: a ``visibility: team`` connector
may only bind to a pipeline owned by the same team. An org-visibility connector
is shared across the organisation and binds to ANY pipeline, team-owned or not
(FAR-1618 removed the reverse direction FAR-1515 had added). A binding the
team-blind org-scoped read cannot resolve (``ConnectorBindingMissingError``,
FAR-1515 CRITICAL 1) is the same named 409: a binding the gate cannot validate
never saves.
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.team_visibility import (
    ConnectorBindingMissingError,
    ConnectorTeamMismatch,
    connector_team_mismatch_detail,
)


# ``find_connector_team_mismatches`` returns the cross-team violations; the
# callers inject their own module-level binding so an existing monkeypatch of
# ``routes.<module>.find_connector_team_mismatches`` still intercepts the gate.
class ConnectorTeamMismatchFinder(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        pipeline_owner_team_id: uuid.UUID | None,
        connector_bindings: list[dict[str, Any]],
    ) -> list[ConnectorTeamMismatch]: ...


async def enforce_connector_team_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    owner_team_id: uuid.UUID | None,
    bindings: list[dict[str, Any]],
    find_mismatches: ConnectorTeamMismatchFinder,
) -> None:
    """Refuse a graph write that pins another team's private connector.

    Raises a 409 ``connector_team_mismatch`` for a team-private connector bound
    to a pipeline owned by a different team (or an org pipeline with no owner
    team), and the same named 409 for a binding the team-blind org-scoped read
    cannot resolve. Runs inside the caller's transaction, so the raised error
    rolls the write back. An empty binding list is a no-op — there is nothing
    to judge. ``find_mismatches`` is the caller's
    ``find_connector_team_mismatches`` binding, threaded through so the gate
    keeps a single test seam in the route module that owns it.
    """
    if not bindings:
        return
    try:
        mismatches = await find_mismatches(
            session,
            org_id=org_id,
            pipeline_owner_team_id=owner_team_id,
            connector_bindings=bindings,
        )
    except ConnectorBindingMissingError as exc:
        # FAR-1515 CRITICAL 1: same named 409 as the graph-save paths — an
        # unresolvable binding must not import any more than it must save.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if mismatches:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=connector_team_mismatch_detail(mismatches),
        )
