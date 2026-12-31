"""observation_captures — durable allowlisted observation metadata (OBS-01).

One row per captured observation record, keyed to its run. The payload is
validated against the closed capture allowlist before insert, so only
metadata and configuration ever persist. This table is an aggregate child of
the org-scoped ``runs`` row: readers resolve the run under the caller's
organisation context first, then filter by ``run_id``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base

CAPTURE_CLASS_VALUES: tuple[str, ...] = (
    "configuration_snapshot",
    "governance_event",
    "tool_call_metadata",
    "model_call_metadata",
    "approval",
    "policy_decision",
)

_CAPTURE_CLASS_CHECK = "capture_class IN (" + ", ".join(f"'{value}'" for value in CAPTURE_CLASS_VALUES) + ")"


class ObservationCapture(Base):
    """One allowlisted observation capture record for a run."""

    __tablename__ = "observation_captures"
    __table_args__ = (
        CheckConstraint(_CAPTURE_CLASS_CHECK, name="ck_observation_captures_class"),
        Index("ix_observation_captures_run_id", "run_id"),
        Index("ix_observation_captures_run_class", "run_id", "capture_class"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(UUID_DEFAULT_SQL),
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="CASCADE", name="fk_observation_captures_run_id"),
        nullable=False,
    )
    capture_class: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False, server_default="1", default="1")
    payload: Mapped[Any] = mapped_column(JSONB_COL, nullable=False)
    capture_degraded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )
