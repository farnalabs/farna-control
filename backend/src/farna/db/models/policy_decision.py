"""Policy decisions recorded by the control-plane policy decision point."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base

POLICY_DECISION_OUTCOMES: tuple[str, ...] = ("allow", "deny")
DECISION_POINT_VALUES: tuple[str, ...] = ("control_plane",)


class PolicyDecisionRecord(Base):
    """An immutable record of one policy decision owned by the control plane."""

    __tablename__ = "policy_decisions"
    __table_args__ = (
        CheckConstraint("outcome IN ('allow', 'deny')", name="ck_policy_decisions_outcome"),
        CheckConstraint("decision_point = 'control_plane'", name="ck_policy_decisions_decision_point"),
        Index("ix_policy_decisions_org_created", "organisation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(UUID_DEFAULT_SQL),
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("organisations.id", ondelete="CASCADE", name="fk_policy_decisions_organisation_id"),
        nullable=False,
    )
    decision_point: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(512), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text(), nullable=False)
    policy_bundle_id: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_bundle_version: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_bundle_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_json: Mapped[Any] = mapped_column(JSONB_COL, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )


__all__ = ["DECISION_POINT_VALUES", "POLICY_DECISION_OUTCOMES", "PolicyDecisionRecord"]
