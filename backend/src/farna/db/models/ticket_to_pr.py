"""ticket_to_pr_deliveries — per-ticket governed delivery record (TRK-03).

One row per ``(organisation, ticket_ref, repository)`` records the single branch
and pull request the governed ticket-to-PR loop created for a ticket, the
per-field provenance evidence for the ticket linkage and pull request, and the
policy decision records that authorised the writes. The unique constraint is the
idempotency backstop for a repeated trigger: a second trigger for the same
ticket finds the existing row and records a deduplicated outcome without
creating another branch or pull request.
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
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

DELIVERY_STATUS_PENDING = "pending"
DELIVERY_STATUS_COMPLETED = "completed"
DELIVERY_STATUS_VALUES: tuple[str, ...] = (DELIVERY_STATUS_PENDING, DELIVERY_STATUS_COMPLETED)

_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{value}'" for value in DELIVERY_STATUS_VALUES) + ")"


class TicketToPrDelivery(OrgScoped):
    """The idempotent governed ticket-to-PR delivery record for one ticket/repo."""

    __tablename__ = "ticket_to_pr_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id",
            "ticket_ref",
            "repository",
            name="uq_ticket_to_pr_deliveries_org_ticket_repo",
        ),
        CheckConstraint(_STATUS_CHECK_SQL, name="ck_ticket_to_pr_deliveries_status"),
        Index("ix_ticket_to_pr_deliveries_org_created", "organisation_id", "created_at"),
    )

    #: The organisation FK is covered by the composite
    #: ``ix_ticket_to_pr_deliveries_org_created`` index (and the unique
    #: ``(organisation_id, ticket_ref, repository)`` constraint), so the model
    #: overrides ``OrgScoped.organisation_id`` without the mixin's single-column
    #: ``index=True`` -- matching migration 0392 exactly.
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("organisations.id", ondelete="CASCADE"),
        nullable=False,
    )

    ticket_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(64), nullable=False, default="main", server_default="main")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=DELIVERY_STATUS_PENDING, server_default=DELIVERY_STATUS_PENDING)
    branch_name: Mapped[str] = mapped_column(String(255), nullable=False)
    branch_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    branch_created: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    branch_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    pull_request_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    pull_request_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    pull_request_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ticket_link_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    ticket_linked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="SET NULL", name="fk_ticket_to_pr_deliveries_first_run_id"),
        nullable=True,
    )
    ticket_linkage_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict, server_default="{}")
    pull_request_evidence: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict, server_default="{}")
    policy_decision_ids: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list, server_default="[]")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)


__all__ = [
    "DELIVERY_STATUS_COMPLETED",
    "DELIVERY_STATUS_PENDING",
    "DELIVERY_STATUS_VALUES",
    "TicketToPrDelivery",
]
