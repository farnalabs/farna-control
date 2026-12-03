"""Persistence for the continuous-improvement entries (FAR-2939).

Two append-only records back the ``improve-codebase`` and ``bug-hunter``
entries:

``ContinuousImprovementFinding``
    The dedupe store. Every finding a run emits is recorded with a stable
    fingerprint, and, when the finding opened an artefact, the artefact kind
    (``pull_request`` / ``issue``), its reference and whether it is still open.
    A later run reads these rows to decide whether its candidate is already
    covered by an open artefact or a recent finding.
``ContinuousImprovementCoverage``
    One row per run, even a run that found nothing: the scopes it checked, the
    finding counts, and the outcome. This is the evidence that the run did work
    when it produced no artefact.

Tenancy
-------
Neither table carries its own ``organisation_id``. They are children of the
org-scoped ``pipelines`` row (and optionally a ``runs`` row), the same
aggregate-child shape as the licence-gate records: every read and write resolves
the pipeline under the caller's organisation context first, then filters by
``pipeline_id``. There is no direct by-id read exposed.

Both tables are append-only history: no ``updated_at`` and no soft delete. An
open artefact ages out of the dedupe window at read time; the underlying record
is never rewritten.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, Base

_UUID_DEFAULT_SQL = "gen_random_uuid()"

#: The closed artefact-kind vocabulary (mirrors the DB CHECK constraint).
ARTEFACT_KIND_VALUES: tuple[str, ...] = ("pull_request", "issue")
#: The closed coverage-outcome vocabulary (mirrors the DB CHECK constraint).
COVERAGE_OUTCOME_VALUES: tuple[str, ...] = ("found", "nothing_found", "duplicate_suppressed")


class ContinuousImprovementFinding(Base):
    """One recorded finding and, when it opened one, its artefact."""

    __tablename__ = "continuous_improvement_findings"
    __table_args__ = (
        CheckConstraint(
            "artefact_kind IS NULL OR artefact_kind IN ('pull_request', 'issue')",
            name="ck_ci_findings_artefact_kind",
        ),
        Index("ix_ci_findings_pipeline_fingerprint", "pipeline_id", "fingerprint"),
        Index("ix_ci_findings_pipeline_created", "pipeline_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(_UUID_DEFAULT_SQL),
    )
    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="CASCADE", name="fk_ci_findings_pipeline_id"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="SET NULL", name="fk_ci_findings_run_id"),
        nullable=True,
        index=True,
    )
    entry_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    signature: Mapped[str | None] = mapped_column(Text(), nullable=True)
    artefact_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    artefact_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )


class ContinuousImprovementCoverage(Base):
    """What one continuous-improvement run checked and produced."""

    __tablename__ = "continuous_improvement_coverage"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('found', 'nothing_found', 'duplicate_suppressed')",
            name="ck_ci_coverage_outcome",
        ),
        Index("ix_ci_coverage_pipeline_created", "pipeline_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(_UUID_DEFAULT_SQL),
    )
    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="CASCADE", name="fk_ci_coverage_pipeline_id"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="SET NULL", name="fk_ci_coverage_run_id"),
        nullable=True,
        index=True,
    )
    entry_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    checked: Mapped[Any] = mapped_column(JSONB_COL, nullable=False, default=list)
    findings_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    emitted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    suppressed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )
