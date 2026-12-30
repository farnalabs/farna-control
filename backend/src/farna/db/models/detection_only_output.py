"""detection_only_outputs — recorded hook and projected-rule outputs (FLOOR-03).

In-harness hooks and projected rule files are detection or reported data only.
They are never sold, audited or tested as prevention. One row per recorded
output, keyed to its run; every row carries reported provenance naming its
author and the canonical detection-only label.

The database CHECK constraints make the detection-only, reported shape
structural: a row cannot persist a different provenance class, a false
detection_only flag, or a non-canonical label even through a writer that
bypasses the core contract.

Tenancy
-------
No ``organisation_id`` of its own. This is an aggregate child of the org-scoped
``runs`` row (the same shape as ``run_events`` and ``observation_captures``):
every read resolves the parent run under the caller's organisation context
first, then filters by ``run_id``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base
from farna.detection_only import DETECTION_ONLY_LABEL as _DETECTION_ONLY_LABEL
from farna.provenance_classes import ProvenanceClass

SOURCE_KIND_VALUES: tuple[str, ...] = (
    "in_harness_hook",
    "projected_rule_file",
)

_SOURCE_KIND_CHECK = "source_kind IN (" + ", ".join(f"'{value}'" for value in SOURCE_KIND_VALUES) + ")"
_REPORTED_CLASS = ProvenanceClass.REPORTED.value


class DetectionOnlyOutputRecord(Base):
    """One recorded detection-only hook or projected-rule output."""

    __tablename__ = "detection_only_outputs"
    __table_args__ = (
        CheckConstraint(_SOURCE_KIND_CHECK, name="ck_detection_only_outputs_source_kind"),
        CheckConstraint(f"provenance_class = '{_REPORTED_CLASS}'", name="ck_detection_only_outputs_provenance_class"),
        CheckConstraint("detection_only = true", name="ck_detection_only_outputs_detection_only"),
        CheckConstraint(f"label = '{_DETECTION_ONLY_LABEL}'", name="ck_detection_only_outputs_label"),
        Index("ix_detection_only_outputs_run_id", "run_id"),
        Index("ix_detection_only_outputs_run_kind", "run_id", "source_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(UUID_DEFAULT_SQL),
    )
    # Aggregate child: the run is the tenant anchor and the retention cascade.
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="CASCADE", name="fk_detection_only_outputs_run_id"),
        nullable=False,
    )
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_name: Mapped[str] = mapped_column(Text(), nullable=False)
    output: Mapped[Any] = mapped_column(JSONB_COL, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text(), nullable=True)
    author: Mapped[str] = mapped_column(Text(), nullable=False)
    provenance_class: Mapped[str] = mapped_column(String(16), nullable=False, server_default=_REPORTED_CLASS)
    detection_only: Mapped[bool] = mapped_column(Boolean(), nullable=False, server_default=text("true"))
    label: Mapped[str] = mapped_column(String(32), nullable=False, server_default=_DETECTION_ONLY_LABEL)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )
