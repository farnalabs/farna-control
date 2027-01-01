"""CRUD for Team records."""

import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult, apply_updates
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline
from farna.db.models.team import Team
from farna.db.pipeline_ownership import reassign_pipeline_children_to_org


class TeamUpdateOutcome(Enum):
    """Result of an optimistic-concurrency team update."""

    UPDATED = "updated"
    NOT_FOUND = "not_found"
    STALE = "stale"


async def create_team(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    account_id: uuid.UUID,
    description: str | None = None,
) -> Team:
    team = Team(
        organisation_id=org_id,
        name=name,
        account_id=account_id,
        description=description,
    )
    session.add(team)
    await session.flush()
    return team


async def get_team(
    session: AsyncSession,
    team_id: uuid.UUID,
    *,
    organisation_id: uuid.UUID | None = None,
) -> Team | None:
    stmt = select(Team).where(Team.id == team_id, Team.deleted_at.is_(None))
    if organisation_id is not None:
        stmt = stmt.where(Team.organisation_id == organisation_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_team_for_update(session: AsyncSession, team_id: uuid.UUID) -> Team | None:
    """Load a live team while holding its row lock for the current transaction."""
    statement = select(Team).where(Team.id == team_id, Team.deleted_at.is_(None)).with_for_update().execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def get_team_by_name(session: AsyncSession, org_id: uuid.UUID, name: str) -> Team | None:
    result = await session.execute(
        select(Team).where(
            Team.organisation_id == org_id,
            Team.name == name,
            Team.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def list_teams(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    page: int = 1,
    page_size: int = 20,
) -> PageResult[Team]:
    count_q = select(func.count()).select_from(Team).where(Team.organisation_id == org_id, Team.deleted_at.is_(None))
    try:
        total_result = await session.execute(count_q)
        total = total_result.scalar() or 0
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)

    offset = (page - 1) * page_size
    try:
        query = select(Team).where(Team.organisation_id == org_id, Team.deleted_at.is_(None)).order_by(Team.created_at).offset(offset).limit(page_size)
        result = await session.execute(query)
        items = list(result.scalars().all())
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)

    has_more = (offset + len(items)) < total
    return PageResult(items=items, total=total, page=page, page_size=page_size, has_more=has_more)


async def update_team(
    session: AsyncSession,
    team_id: uuid.UUID,
    updates: dict[str, object],
) -> Team | None:
    team = await get_team(session, team_id)
    if team is None:
        return None
    apply_updates(team, updates)
    await session.flush()
    return team


async def update_team_if_unchanged(
    session: AsyncSession,
    team_id: uuid.UUID,
    updates: dict[str, object],
    expected_updated_at: str,
) -> tuple[TeamUpdateOutcome, Team | None]:
    """Optimistic-concurrency team update: the version check is part of the write.

    A single conditional UPDATE bumps ``updated_at`` and only matches rows whose
    ``updated_at`` still equals the caller's ``expected_updated_at``. Under
    READ COMMITTED two truly concurrent writers both run this UPDATE; the first
    to commit wins, and the second matches zero rows (the winner already bumped
    ``updated_at``) and is reported as STALE. This closes the lost-update race
    that a separate SELECT-then-UPDATE check-then-write leaves open.
    """
    try:
        expected = datetime.fromisoformat(expected_updated_at)
    except ValueError:
        return TeamUpdateOutcome.STALE, None
    result = await session.execute(update(Team).where(Team.id == team_id, Team.deleted_at.is_(None), Team.updated_at == expected).values(**updates, updated_at=datetime.now(UTC)).returning(Team))
    team = result.scalar_one_or_none()
    if team is not None:
        return TeamUpdateOutcome.UPDATED, team
    exists = await session.execute(select(Team.id).where(Team.id == team_id, Team.deleted_at.is_(None)))
    if exists.scalar_one_or_none() is None:
        return TeamUpdateOutcome.NOT_FOUND, None
    return TeamUpdateOutcome.STALE, None


async def delete_team(session: AsyncSession, team_id: uuid.UUID) -> bool:
    team = await get_team(session, team_id)
    if team is None:
        return False
    team.deleted_at = datetime.now(UTC)
    await session.flush()
    return True


# Shared implementation for both reassign endpoints (teams + admin). The four
# model classes all carry a check constraint
# ``'visibility = org OR owner_team_id IS NOT NULL'``, so clearing
# ``owner_team_id`` in isolation trips the constraint on rows whose
# ``visibility`` is still ``team``. The same UPDATE must therefore also set
# ``visibility = 'org'``.
_REASSIGN_MODELS: list[tuple[Any, str]] = [
    (Pipeline, "pipeline"),
    (ConnectorInstance, "connector"),
    (ModelBackend, "model backend"),
    (LibraryPrimitive, "library primitive"),
]

#: Resources that carry ``owner_team_id`` but NO ``visibility`` column. They are
#: reassigned by clearing the owner only (there is nothing to flip), so they
#: cannot join ``_REASSIGN_MODELS``' paired UPDATE. ``CollectionInstall`` is the
#: install provenance record: a team-owned install must move to org scope when
#: its team is deleted, exactly like the visibility-bearing resources.
_REASSIGN_OWNER_ONLY_MODELS: list[tuple[Any, str]] = [
    (CollectionInstall, "collection install"),
]


async def reassign_team_resources_to_org(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    team_id: uuid.UUID,
) -> tuple[int, list[str]]:
    """Bulk-reassign every resource owned by *team_id* to org-wide.

    PRD §9.3 team-deletion flow: before deleting a team, the admin reassigns
    all team-owned resources to org-wide (``owner_team_id -> NULL``,
    ``visibility -> 'org'``), after which deletion is no longer blocked by
    ``team_has_resources``. Idempotent: a team with no owned resources returns
    ``reassigned=0``; reassigning already-org resources succeeds.

    Returns a ``(reassigned, resource_types)`` tuple; ``resource_types`` lists
    the labels (pipeline / connector / model backend / library primitive) of
    the model classes that had at least one row reassigned.
    """
    reassigned = 0
    touched: list[str] = []
    for model_cls, label in _REASSIGN_MODELS:
        result = await session.execute(
            update(model_cls)
            .where(
                model_cls.organisation_id == org_id,
                model_cls.owner_team_id == team_id,
            )
            .values(owner_team_id=None, visibility="org")
        )
        count = max(int(result.rowcount or 0), 0)  # type: ignore[attr-defined]
        if count:
            reassigned += count
            touched.append(label)
    # Resources with an owner but no visibility column (FAR-2883). Like the
    # pipeline children below, a single owner-clearing UPDATE moves them to org
    # scope; they ARE counted because an owned install now blocks team deletion.
    for model_cls, label in _REASSIGN_OWNER_ONLY_MODELS:
        owner_result = await session.execute(
            update(model_cls)
            .where(
                model_cls.organisation_id == org_id,
                model_cls.owner_team_id == team_id,
            )
            .values(owner_team_id=None)
        )
        owner_count = max(int(owner_result.rowcount or 0), 0)  # type: ignore[attr-defined]
        if owner_count:
            reassigned += owner_count
            touched.append(label)
    # ADR 070 Phase 1A: the moved pipelines' live definition follows them. The
    # children are not part of the four-way delete-blocking set (they are not in
    # ``_REASSIGN_MODELS`` and carry no ``visibility`` column), so their owner is
    # rewritten by one UPDATE per child table and they are NOT counted in the
    # returned totals - the endpoint's contract (how many blockers were cleared)
    # is unchanged. Bounded on the child's own denormalised owner, so a re-run is
    # a no-op and it cannot touch another team's children.
    await reassign_pipeline_children_to_org(session, org_id=org_id, team_id=team_id)
    return reassigned, touched


async def count_owned_resources(
    session: AsyncSession,
    *,
    team_ids: list[uuid.UUID],
) -> dict[uuid.UUID, int]:
    """Count owned resources (the 4-way delete-blocking set) per team.

    Mirrors the resource check in the delete endpoints: a resource blocks
    deletion when its ``owner_team_id`` points at the team. The set is the
    same 4 types — pipeline, connector, model backend, library primitive —
    so the count shown in the team list is always consistent with what would
    block a delete.
    """
    if not team_ids:
        return {}

    from farna.db.models.connector_instance import ConnectorInstance
    from farna.db.models.library_primitive import LibraryPrimitive
    from farna.db.models.model_backend import ModelBackend
    from farna.db.models.pipeline import Pipeline

    counts: dict[uuid.UUID, int] = {}
    for model_cls in (Pipeline, ConnectorInstance, ModelBackend, LibraryPrimitive, CollectionInstall):
        owner_col = model_cls.__table__.c.owner_team_id
        rows = (await session.execute(select(owner_col, func.count()).where(owner_col.in_(team_ids)).group_by(owner_col))).all()
        for team_id, cnt in rows:
            if team_id is None:
                continue
            counts[team_id] = counts.get(team_id, 0) + int(cnt or 0)
    return counts
