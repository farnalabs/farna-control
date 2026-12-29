"""Rejected SCIM writes.

SCIM is push only: Farna Control cannot make an identity provider resend a
change. A write the provider sent and Farna Control rejected may therefore
leave a user or group out of step with the directory. Each row records that,
coalesced per (organisation, resource, method), so a retrying provider updates
one row instead of adding one per attempt.

A row never holds a token or a request body: only the identifiers needed to
find the resource, the response status, ``scimType`` and a truncated detail.

``userName`` (often an email address), ``externalId`` and ``displayName`` are
personal data. An unacknowledged row is kept until an administrator has checked
it; an acknowledged one is purged after
:data:`~farna.db.crud.scim_rejected_write.ACKNOWLEDGED_RETENTION`. Rows are part
of the organisation data export and are deleted with the organisation.

Refusals that hit the whole surface (throttling, the feature being unavailable)
are one row per organisation with ``resource_type`` ``Directory``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import FK_ACCOUNTS_ID, ONDELETE_SET_NULL, OrgScoped

RESOURCE_KEY_MAX_LENGTH: Final[int] = 300
USER_NAME_MAX_LENGTH: Final[int] = 320
IDENTIFIER_MAX_LENGTH: Final[int] = 255
SCIM_TYPE_MAX_LENGTH: Final[int] = 40
DETAIL_MAX_LENGTH: Final[int] = 500


class ScimRejectedWrite(OrgScoped):
    """One coalesced rejected SCIM write awaiting an administrator's check."""

    __tablename__ = "scim_rejected_writes"
    __table_args__ = (
        UniqueConstraint("organisation_id", "resource_type", "resource_key", "method", name="uq_scim_rejected_writes_target"),
        CheckConstraint("resource_type IN ('User', 'Group', 'Directory')", name="ck_scim_rejected_writes_resource_type"),
        CheckConstraint("method IN ('POST', 'PUT', 'PATCH', 'DELETE', 'ANY')", name="ck_scim_rejected_writes_method"),
        Index("ix_scim_rejected_writes_org_open", "organisation_id", "acknowledged_at", "last_failed_at"),
    )

    resource_type: Mapped[str] = mapped_column(String(10), nullable=False)
    resource_key: Mapped[str] = mapped_column(String(RESOURCE_KEY_MAX_LENGTH), nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    user_name: Mapped[str | None] = mapped_column(String(USER_NAME_MAX_LENGTH), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(IDENTIFIER_MAX_LENGTH), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(IDENTIFIER_MAX_LENGTH), nullable=True)
    method: Mapped[str] = mapped_column(String(6), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer(), nullable=False)
    scim_type: Mapped[str | None] = mapped_column(String(SCIM_TYPE_MAX_LENGTH), nullable=True)
    detail: Mapped[str] = mapped_column(String(DETAIL_MAX_LENGTH), nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    # Only ever increases. An acknowledgement must quote it, so a failure that
    # arrives after the administrator loaded the list is never cleared unseen.
    revision: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    first_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL), nullable=True, default=None)
