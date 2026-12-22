"""Persistence seam for detection-only hook and projected-rule outputs (FLOOR-03).

Every durable row goes through the core detection-only contract first, so a
prevention claim is rejected with ``PreventionClaimError`` before anything is
added to the session, and every row persists reported provenance and the
canonical detection-only label.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.detection_only_output import DetectionOnlyOutputRecord
from farna.detection_only import (
    DetectionOnlyOutput,
    DetectionSourceKind,
    build_detection_only_output,
    record_hook_output,
    record_projected_rule_output,
)

__all__ = [
    "list_detection_only_outputs",
    "persist_detection_only_output",
    "record_detection_only_output",
    "record_hook_output_for_run",
    "record_projected_rule_output_for_run",
]


def persist_detection_only_output(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    record: DetectionOnlyOutput,
) -> DetectionOnlyOutputRecord:
    """Stage a validated detection-only record as a run-scoped row (no commit)."""
    row = DetectionOnlyOutputRecord(
        run_id=run_id,
        source_kind=record.source_kind.value,
        source_name=record.source_name,
        output=record.output,
        summary=record.summary,
        author=record.author,
        provenance_class=record.provenance_class,
        detection_only=record.detection_only,
        label=record.label,
    )
    session.add(row)
    return row


def record_detection_only_output(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    source_kind: DetectionSourceKind,
    source_name: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutputRecord:
    """Validate and stage one detection-only output for *run_id* (no commit)."""
    record = build_detection_only_output(
        source_kind=source_kind,
        source_name=source_name,
        output=output,
        author=author,
        summary=summary,
    )
    return persist_detection_only_output(session, run_id=run_id, record=record)


def record_hook_output_for_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    hook_name: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutputRecord:
    """Record one in-harness hook output for *run_id* (reported, detection-only)."""
    record = record_hook_output(hook_name=hook_name, output=output, author=author, summary=summary)
    return persist_detection_only_output(session, run_id=run_id, record=record)


def record_projected_rule_output_for_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    rule_path: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutputRecord:
    """Record one projected rule-file output for *run_id* (reported, detection-only)."""
    record = record_projected_rule_output(rule_path=rule_path, output=output, author=author, summary=summary)
    return persist_detection_only_output(session, run_id=run_id, record=record)


async def list_detection_only_outputs(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
) -> list[DetectionOnlyOutputRecord]:
    """Return every recorded detection-only output for *run_id* in recorded order."""
    stmt = select(DetectionOnlyOutputRecord).where(DetectionOnlyOutputRecord.run_id == run_id).order_by(DetectionOnlyOutputRecord.recorded_at.asc(), DetectionOnlyOutputRecord.id.asc())
    result = await session.execute(stmt)
    return list(result.scalars().all())
