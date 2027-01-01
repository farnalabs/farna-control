"""CRUD for persisted guardrail adversarial-evasion measurements.

Every function runs inside the caller's transaction. The caller is responsible
for the RLS context (``apply_background_grant`` for a background write, or the
org-scoped request context); the read also filters on ``organisation_id`` and
``pipeline_id`` explicitly. The DB layer imports no core modules — inputs are
plain primitives and details dicts.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.guardrail_evasion import GuardrailEvasionMeasurement

DETAILS_JSON_VERSION: Final[int] = 1

__all__ = [
    "DETAILS_JSON_VERSION",
    "EvasionEvidenceSummary",
    "get_latest_evasion_evidence",
    "persist_evasion_measurement",
]


@dataclass(frozen=True)
class EvasionEvidenceSummary:
    """Value-free summary of the latest measurement for one pipeline.

    This is the explicit read shape downstream autonomy gating
    consumes: ``sufficient`` says whether ``evasion_rate`` is meaningful, and
    ``evasion_rate`` is None whenever the sample was below ``sample_minimum``.
    """

    id: uuid.UUID
    organisation_id: uuid.UUID
    pipeline_id: uuid.UUID
    measured_at: datetime
    corpus_version: str
    envelope_version: str
    baseline_detected: int
    tested_variants: int
    evaded_variants: int
    evasion_rate: float | None
    sample_minimum: int
    sufficient: bool
    details: tuple[dict[str, Any], ...]


async def persist_evasion_measurement(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    measured_at: datetime,
    corpus_version: str,
    envelope_version: str,
    baseline_detected: int,
    tested_variants: int,
    evaded_variants: int,
    evasion_rate: float | None,
    sample_minimum: int,
    sufficient: bool,
    details: list[dict[str, Any]],
) -> GuardrailEvasionMeasurement:
    """Persist one org/pipeline-scoped measurement and flush it."""
    row = GuardrailEvasionMeasurement(
        organisation_id=organisation_id,
        pipeline_id=pipeline_id,
        measured_at=measured_at,
        corpus_version=corpus_version,
        envelope_version=envelope_version,
        baseline_detected=baseline_detected,
        tested_variants=tested_variants,
        evaded_variants=evaded_variants,
        evasion_rate=evasion_rate,
        sample_minimum=sample_minimum,
        sufficient=sufficient,
        details_json={"schema_version": DETAILS_JSON_VERSION, "guardrails": details},
    )
    session.add(row)
    await session.flush()
    return row


def _summary(row: GuardrailEvasionMeasurement) -> EvasionEvidenceSummary:
    raw_details = row.details_json.get("guardrails") if isinstance(row.details_json, dict) else None
    details = tuple(item for item in raw_details if isinstance(item, dict)) if isinstance(raw_details, list) else ()
    return EvasionEvidenceSummary(
        id=row.id,
        organisation_id=row.organisation_id,
        pipeline_id=row.pipeline_id,
        measured_at=row.measured_at,
        corpus_version=row.corpus_version,
        envelope_version=row.envelope_version,
        baseline_detected=row.baseline_detected,
        tested_variants=row.tested_variants,
        evaded_variants=row.evaded_variants,
        evasion_rate=row.evasion_rate,
        sample_minimum=row.sample_minimum,
        sufficient=row.sufficient,
        details=details,
    )


async def get_latest_evasion_evidence(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    pipeline_id: uuid.UUID,
) -> EvasionEvidenceSummary | None:
    """Read the newest measured evasion evidence for one org/pipeline."""
    stmt = (
        select(GuardrailEvasionMeasurement)
        .where(
            GuardrailEvasionMeasurement.organisation_id == organisation_id,
            GuardrailEvasionMeasurement.pipeline_id == pipeline_id,
        )
        .order_by(
            GuardrailEvasionMeasurement.measured_at.desc(),
            GuardrailEvasionMeasurement.created_at.desc(),
            GuardrailEvasionMeasurement.id.desc(),
        )
        .limit(1)
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    return None if row is None else _summary(row)
