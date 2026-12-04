"""Async DB adapter for the continuous-improvement dedupe and coverage records.

The engine node wrappers call these functions inside the run's own session. The
models are imported lazily so importing this module never registers mappers as a
side effect.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from farna.core.continuous_improvement.coverage import CoverageReport
from farna.core.continuous_improvement.dedupe import CandidateFinding, RecordedFinding

if TYPE_CHECKING:  # pragma: no cover - type-only
    from sqlalchemy.ext.asyncio import AsyncSession


async def load_recorded(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    fingerprints: set[str],
    since: datetime,
) -> list[RecordedFinding]:
    """Return recorded findings for *pipeline_id* matching *fingerprints* since *since*."""
    if not fingerprints:
        return []
    from farna.db.models.continuous_improvement import ContinuousImprovementFinding

    rows = (
        (
            await session.execute(
                select(ContinuousImprovementFinding)
                .where(
                    ContinuousImprovementFinding.pipeline_id == pipeline_id,
                    ContinuousImprovementFinding.fingerprint.in_(sorted(fingerprints)),
                    ContinuousImprovementFinding.created_at >= since,
                )
                .order_by(ContinuousImprovementFinding.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [
        RecordedFinding(
            fingerprint=row.fingerprint,
            # SQLite (test-only) drops the timezone on read; reattach UTC so the
            # window comparison never mixes naive and aware datetimes.
            created_at=row.created_at if row.created_at.tzinfo is not None else row.created_at.replace(tzinfo=UTC),
            artefact_kind=row.artefact_kind,
            artefact_ref=row.artefact_ref,
            is_open=bool(row.is_open),
        )
        for row in rows
    ]


async def record_finding(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID | None,
    entry_slug: str,
    candidate: CandidateFinding,
    artefact_kind: str | None,
    artefact_ref: str | None,
    is_open: bool,
    created_at: datetime,
) -> Any:
    """Insert one finding row and return it."""
    from farna.db.models.continuous_improvement import ContinuousImprovementFinding

    row = ContinuousImprovementFinding(
        id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        run_id=run_id,
        entry_slug=entry_slug,
        fingerprint=candidate.fingerprint(),
        path=candidate.path,
        title=candidate.title,
        signature=candidate.signature,
        artefact_kind=artefact_kind,
        artefact_ref=artefact_ref,
        is_open=is_open,
        created_at=created_at,
    )
    session.add(row)
    await session.flush()
    return row


async def record_coverage(
    session: AsyncSession,
    *,
    pipeline_id: uuid.UUID,
    run_id: uuid.UUID | None,
    entry_slug: str,
    report: CoverageReport,
    created_at: datetime,
) -> Any:
    """Insert one coverage row and return it."""
    from farna.db.models.continuous_improvement import ContinuousImprovementCoverage

    row = ContinuousImprovementCoverage(
        id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        run_id=run_id,
        entry_slug=entry_slug,
        checked=list(report.checked),
        findings_found=report.findings_found,
        emitted=report.emitted,
        suppressed=report.suppressed,
        outcome=report.outcome,
        created_at=created_at,
    )
    session.add(row)
    await session.flush()
    return row
