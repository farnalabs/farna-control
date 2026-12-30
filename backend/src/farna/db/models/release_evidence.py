"""Release sign-off decisions and the release packs they produced.

One append-only row per decision: ``signed`` rows carry the release pack,
``refused`` rows record why a sign-off was not allowed. Nothing updates or
deletes a row (no ``updated_at`` semantics, no soft delete).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base

__all__ = ["ReleaseEvidenceRecord"]


class ReleaseEvidenceRecord(Base):
    """One sign-off decision for a release range, with its pack when accepted."""

    __tablename__ = "release_evidence_records"
    __table_args__ = (
        CheckConstraint("outcome IN ('signed', 'refused')", name="ck_release_evidence_records_outcome"),
        CheckConstraint("(outcome = 'signed') = (pack_zip IS NOT NULL)", name="ck_release_evidence_records_pack"),
        Index("ix_release_evidence_records_org_created_at", "organisation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4, server_default=text(UUID_DEFAULT_SQL))
    organisation_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.current_timestamp(), nullable=False)
    from_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    to_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    head_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    policy: Mapped[str] = mapped_column(String(32), nullable=False)
    signer_identity: Mapped[str] = mapped_column(String(255), nullable=False)
    signer_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    second_approver_identity: Mapped[str | None] = mapped_column(String(255), nullable=True)
    second_approver_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    commit_shas: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False)
    tickets: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False)
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    pack_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pack_zip: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
