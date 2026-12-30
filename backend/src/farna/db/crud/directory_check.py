"""CRUD for directory membership checks.

Every function runs inside the caller's transaction. Org-scoped functions expect
the RLS context to be set and also filter on ``organisation_id``;
:func:`purge_expired_runs` and :func:`fail_stale_runs` without an organisation
are for the cross-organisation system cron.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.directory_check import (
    RUN_FAILED,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    DirectoryCheckRun,
    DirectoryConnection,
    DirectoryGroupLink,
)

RUN_RETENTION: Final[timedelta] = timedelta(days=90)
#: A run still ``running`` after this long lost its worker.
STALE_AFTER: Final[timedelta] = timedelta(minutes=15)
ERROR_STALE: Final[str] = "stale"


async def get_connection(session: AsyncSession, org_id: uuid.UUID) -> DirectoryConnection | None:
    result = await session.execute(select(DirectoryConnection).where(DirectoryConnection.organisation_id == org_id))
    return result.scalar_one_or_none()


async def delete_connection(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Remove the credential and the group links that only made sense with it."""
    connection = await get_connection(session, org_id)
    if connection is None:
        return False
    await delete_group_links(session, org_id)
    await session.delete(connection)
    return True


async def list_group_links(session: AsyncSession, org_id: uuid.UUID) -> Sequence[DirectoryGroupLink]:
    stmt = select(DirectoryGroupLink).where(DirectoryGroupLink.organisation_id == org_id)
    result = await session.execute(stmt.order_by(DirectoryGroupLink.team_id, DirectoryGroupLink.group_id))
    return result.scalars().all()


async def delete_group_links(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(delete(DirectoryGroupLink).where(DirectoryGroupLink.organisation_id == org_id))


async def replace_group_links(session: AsyncSession, org_id: uuid.UUID, links: Sequence[tuple[uuid.UUID, str]]) -> None:
    await delete_group_links(session, org_id)
    session.add_all([DirectoryGroupLink(organisation_id=org_id, team_id=team_id, group_id=group_id) for team_id, group_id in links])
    await session.flush()


async def create_run(session: AsyncSession, org_id: uuid.UUID, requested_by: uuid.UUID) -> DirectoryCheckRun:
    run = DirectoryCheckRun(organisation_id=org_id, status=RUN_RUNNING, started_at=datetime.now(UTC), requested_by=requested_by, counts_json={}, findings_json=[], truncated=False)
    session.add(run)
    await session.flush()
    return run


async def latest_run(session: AsyncSession, org_id: uuid.UUID) -> DirectoryCheckRun | None:
    stmt = select(DirectoryCheckRun).where(DirectoryCheckRun.organisation_id == org_id)
    result = await session.execute(stmt.order_by(DirectoryCheckRun.started_at.desc(), DirectoryCheckRun.id.desc()).limit(1))
    return result.scalar_one_or_none()


async def is_running(session: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID) -> bool:
    stmt = select(DirectoryCheckRun.id).where(DirectoryCheckRun.organisation_id == org_id, DirectoryCheckRun.id == run_id, DirectoryCheckRun.status == RUN_RUNNING)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _finish(session: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID, values: dict[str, Any]) -> bool:
    """Move a run out of ``running`` and say whether a row changed.

    A run already finished (stale) stays as it is and the update matches no row.
    """
    stmt = update(DirectoryCheckRun).where(DirectoryCheckRun.organisation_id == org_id, DirectoryCheckRun.id == run_id, DirectoryCheckRun.status == RUN_RUNNING).values(finished_at=datetime.now(UTC), **values).returning(DirectoryCheckRun.id)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def succeed_run(session: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID, *, counts: dict[str, int], findings: list[dict[str, Any]], truncated: bool) -> bool:
    return await _finish(session, org_id, run_id, {"status": RUN_SUCCEEDED, "counts_json": counts, "findings_json": findings, "truncated": truncated})


async def fail_run(session: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID, error_code: str) -> bool:
    return await _finish(session, org_id, run_id, {"status": RUN_FAILED, "error_code": error_code})


async def fail_stale_runs(session: AsyncSession, org_id: uuid.UUID | None = None) -> None:
    now = datetime.now(UTC)
    stmt = update(DirectoryCheckRun).where(DirectoryCheckRun.status == RUN_RUNNING, DirectoryCheckRun.started_at < now - STALE_AFTER)
    if org_id is not None:
        stmt = stmt.where(DirectoryCheckRun.organisation_id == org_id)
    await session.execute(stmt.values(status=RUN_FAILED, error_code=ERROR_STALE, finished_at=now))


async def purge_expired_runs(session: AsyncSession, org_id: uuid.UUID | None = None) -> None:
    stmt = delete(DirectoryCheckRun).where(DirectoryCheckRun.started_at < datetime.now(UTC) - RUN_RETENTION)
    if org_id is not None:
        stmt = stmt.where(DirectoryCheckRun.organisation_id == org_id)
    await session.execute(stmt)
