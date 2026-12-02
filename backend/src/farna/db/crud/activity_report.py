"""Database reads for the agent activity report."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import Account
from farna.db.models.audit_event import AuditEvent
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run


async def list_activity_runs(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    date_from: datetime,
    date_to: datetime,
) -> Sequence[tuple[Run, PipelineSnapshot]]:
    """Return runs and their immutable configuration snapshots in a period."""
    stmt = (
        select(Run, PipelineSnapshot)
        .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
        .where(
            Run.organisation_id == organisation_id,
            Run.created_at >= date_from,
            Run.created_at < date_to,
        )
        .order_by(Run.created_at, Run.id)
    )
    return list((await session.execute(stmt)).all())


async def list_activity_approvals(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
) -> Sequence[tuple[HitlClaim, Account | None]]:
    """Return decisions and the account that made each decision."""
    if not run_ids:
        return []
    stmt = (
        select(HitlClaim, Account)
        .outerjoin(Account, Account.id == HitlClaim.decided_by)
        .where(
            HitlClaim.organisation_id == organisation_id,
            HitlClaim.run_id.in_(run_ids),
            HitlClaim.decision.is_not(None),
        )
        .order_by(HitlClaim.decision_at, HitlClaim.id)
    )
    return list((await session.execute(stmt)).all())


async def list_activity_autonomy_events(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
) -> Sequence[AuditEvent]:
    """Return autonomy decisions recorded on the audit chain."""
    if not run_ids:
        return []
    stmt = (
        select(AuditEvent)
        .where(
            AuditEvent.organisation_id == organisation_id,
            AuditEvent.resource_type == "run",
            AuditEvent.resource_id.in_(run_ids),
            AuditEvent.event_type == "run.autonomy_level_applied",
        )
        .order_by(AuditEvent.created_at, AuditEvent.id)
    )
    return list((await session.execute(stmt)).scalars().all())
