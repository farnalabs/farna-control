"""Accepted runtime tool events and the per-run stream state.

An accepted row is always ``reported`` provenance: the runtime plugin runs in
the agent's address space, so the event is attributable to a run credential but
is never Farna Control-observed or Farna Control-attested evidence, and never an input to
enforcement or seam coverage.

``RunToolEventStream`` persists the per-run ordering/rejection state across
requests: the last accepted ``seq``, the accepted/rejected counters, and the
``unavailable`` reported fact. ``unavailable`` is a recoverable state: a later
genuinely accepted event clears it (and resets the rejection streak) so a quiet
spell cannot leave the stream permanently unavailable.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

__all__ = ["RunToolEvent", "RunToolEventStream"]


class RunToolEvent(OrgScoped):
    __tablename__ = "run_tool_events"
    __table_args__ = (
        CheckConstraint("direction IN ('before', 'after')", name="ck_run_tool_events_direction"),
        CheckConstraint("kind IN ('command', 'tool')", name="ck_run_tool_events_kind"),
        CheckConstraint("seam IN ('loop', 'ingestion_edge', 'node_output_edge')", name="ck_run_tool_events_seam"),
        CheckConstraint("provenance = 'reported'", name="ck_run_tool_events_provenance_reported"),
        CheckConstraint("seq > 0", name="ck_run_tool_events_seq_positive"),
        UniqueConstraint("run_id", "call_id", "direction", name="uq_run_tool_events_call_direction"),
        Index("ix_run_tool_events_run_seq", "organisation_id", "run_id", "seq"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    seq: Mapped[int] = mapped_column(Integer(), nullable=False)
    seam: Mapped[str] = mapped_column(String(32), nullable=False)
    runtime: Mapped[str] = mapped_column(String(128), nullable=False)
    tool: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[str] = mapped_column(Text(), nullable=False)
    args_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False)
    provenance: Mapped[str] = mapped_column(String(16), nullable=False, server_default="reported")
    witnessed_via: Mapped[str] = mapped_column(String(255), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())


class RunToolEventStream(OrgScoped):
    __tablename__ = "run_tool_event_streams"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_run_tool_event_streams_run"),
        CheckConstraint("last_seq >= 0", name="ck_run_tool_event_streams_last_seq"),
        CheckConstraint("accepted_count >= 0", name="ck_run_tool_event_streams_accepted_count"),
        CheckConstraint("rejected_count >= 0", name="ck_run_tool_event_streams_rejected_count"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    last_seq: Mapped[int] = mapped_column(Integer(), nullable=False, server_default="0")
    accepted_count: Mapped[int] = mapped_column(Integer(), nullable=False, server_default="0")
    rejected_count: Mapped[int] = mapped_column(Integer(), nullable=False, server_default="0")
    unavailable: Mapped[bool] = mapped_column(Boolean(), nullable=False, server_default=text("false"))
    unavailable_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unavailable_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
