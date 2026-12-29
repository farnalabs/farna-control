"""Parent-run team-ownership resolution for the runs family (ADR 070 Phase 1A/1B).

Every runs-family child row carries ``owner_team_id``, stamped at write time from
its parent **run** so the Phase 1B team predicate can key on the child row itself
instead of joining to ``runs`` (or ``pipelines``) on a hot path.

The parent run is the only source of truth here. A child row must never derive
its team from the live pipeline: ``pipelines.owner_team_id`` can be reassigned
after a run was created (``db/crud/pipeline._enforce_team_ownership_move``), so
copying it would silently move a historical run's visibility - and therefore its
logs, node outputs and evidence - to the reassigned team.

The runs-family child tables that flip in ADR 070 Phase 1B also carry the
parent's LEGACY-UNOWNED marker (``owner_unresolved``, migration
0407_runs_family_child_owner_unresolved) so the
team predicate can tell a proven org-level child from a legacy-unowned one
without a subquery into ``runs``.

Four shapes, one rule:

* :func:`resolve_run_owner_team_id` - one ``SELECT`` for writers whose table
  carries only the team column (``node_observations``, ``evidence``).
* :func:`resolve_run_ownership` - one ``SELECT`` for writers whose table
  carries BOTH ``owner_team_id`` and ``owner_unresolved``.
* :func:`run_owner_team_id_subquery` - a scalar subquery for writers that build
  a Core ``INSERT`` and must not spend a round trip (``run_node_outputs`` is
  written on every node completion).
* :func:`run_owner_unresolved_subquery` - the matching marker subquery.

All are transaction-scoped reads of ``runs`` and therefore see the row under the
caller's RLS organisation context, exactly like the write they feed. A missing
run yields ``NULL`` (the FK on the child then rejects the insert, as it does
today), never a fabricated owner.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.run import Run

__all__ = [
    "resolve_run_owner_team_id",
    "resolve_run_ownership",
    "run_owner_team_id_subquery",
    "run_owner_unresolved_subquery",
]


async def resolve_run_owner_team_id(session: AsyncSession, run_id: uuid.UUID) -> uuid.UUID | None:
    """Return the parent run's ``owner_team_id`` (``None`` when unowned or absent).

    ``runs.owner_team_id`` IS NULL for a run of an org-level pipeline and for a
    legacy run whose owner could not be resolved from the audit history; both are
    legitimate values, and the child row inherits whichever applies.
    """
    return await session.scalar(select(Run.owner_team_id).where(Run.id == run_id))


async def resolve_run_ownership(session: AsyncSession, run_id: uuid.UUID) -> tuple[uuid.UUID | None, bool | None]:
    """Return the parent run's ``(owner_team_id, owner_unresolved)`` in one read.

    A missing run yields ``(None, None)``.
    """
    row = (await session.execute(select(Run.owner_team_id, Run.owner_unresolved).where(Run.id == run_id))).first()
    if row is None:
        return None, None
    return row.owner_team_id, row.owner_unresolved


def run_owner_team_id_subquery(run_id: uuid.UUID) -> Any:
    """Scalar subquery yielding the parent run's ``owner_team_id``.

    Used as an ``INSERT ... VALUES (..., (SELECT runs.owner_team_id ...))``
    column expression so a Core writer stamps the owner without a second round
    trip. It is statement-scoped (not a bind parameter), so it composes with
    ``executemany`` and with ``ON CONFLICT DO UPDATE`` unchanged.
    """
    return select(Run.owner_team_id).where(Run.id == run_id).scalar_subquery()


def run_owner_unresolved_subquery(run_id: uuid.UUID) -> Any:
    """Scalar subquery yielding the parent run's ``owner_unresolved`` marker.

    The marker half of :func:`run_owner_team_id_subquery`; statement-scoped, so
    it composes with ``executemany`` and ``ON CONFLICT DO UPDATE`` unchanged.
    """
    return select(Run.owner_unresolved).where(Run.id == run_id).scalar_subquery()
