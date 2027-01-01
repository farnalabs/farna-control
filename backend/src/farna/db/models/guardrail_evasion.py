"""Persisted guardrail adversarial-evasion measurements.

One row per measurement of a pipeline's active guardrail set. The row carries
the aggregate counts/rate for the pipeline plus per-guardrail details in
``details_json``. Details contain counts, metadata and per-transformation
counts only — never raw corpus strings, raw payloads, regex patterns or
secrets.

``evasion_rate`` is nullable: it is set ONLY when ``tested_variants`` reaches
``sample_minimum`` (``sufficient`` is True); below the minimum the rate is NULL
and ``sufficient`` is False, so downstream autonomy gating can
refuse an insufficient sample rather than reading a missing rate as zero.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Uuid, desc
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

_SUFFICIENCY_SQL = "(sufficient AND tested_variants >= sample_minimum AND evasion_rate IS NOT NULL) OR (NOT sufficient AND tested_variants < sample_minimum AND evasion_rate IS NULL)"

__all__ = ["GuardrailEvasionMeasurement"]


class GuardrailEvasionMeasurement(OrgScoped):
    __tablename__ = "guardrail_evasion_measurements"
    __table_args__ = (
        CheckConstraint("baseline_detected >= 0", name="ck_guardrail_evasion_baseline_non_negative"),
        CheckConstraint("tested_variants >= 0", name="ck_guardrail_evasion_tested_non_negative"),
        CheckConstraint("evaded_variants >= 0", name="ck_guardrail_evasion_evaded_non_negative"),
        CheckConstraint("evaded_variants <= tested_variants", name="ck_guardrail_evasion_evaded_within_tested"),
        CheckConstraint("sample_minimum >= 1", name="ck_guardrail_evasion_sample_minimum_positive"),
        CheckConstraint(
            "evasion_rate IS NULL OR (evasion_rate >= 0 AND evasion_rate <= 1)",
            name="ck_guardrail_evasion_rate_range",
        ),
        CheckConstraint(_SUFFICIENCY_SQL, name="ck_guardrail_evasion_sufficiency"),
        Index(
            "ix_guardrail_evasion_measurements_org_pipeline_measured",
            "organisation_id",
            "pipeline_id",
            desc("measured_at"),
        ),
    )

    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="CASCADE"),
        nullable=False,
    )
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    corpus_version: Mapped[str] = mapped_column(String(32), nullable=False)
    envelope_version: Mapped[str] = mapped_column(String(32), nullable=False)
    baseline_detected: Mapped[int] = mapped_column(Integer(), nullable=False)
    tested_variants: Mapped[int] = mapped_column(Integer(), nullable=False)
    evaded_variants: Mapped[int] = mapped_column(Integer(), nullable=False)
    evasion_rate: Mapped[float | None] = mapped_column(Float(), nullable=True)
    sample_minimum: Mapped[int] = mapped_column(Integer(), nullable=False)
    sufficient: Mapped[bool] = mapped_column(Boolean(), nullable=False)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
