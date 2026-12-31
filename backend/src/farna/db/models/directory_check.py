"""Directory membership checks.

``directory_connections`` holds the organisation's read-only directory
credential, encrypted with the Fernet key. It is write-only through the API,
left out of the organisation data export, re-encrypted by key rotation, and
deliberately not stored in the ``secrets`` table, which pipelines can reach.

``directory_check_runs.findings_json`` names people (email address, display
name). Runs are purged after
:data:`~farna.db.crud.directory_check.RUN_RETENTION`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, LargeBinary, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import FK_ACCOUNTS_ID, JSONB_COL, ONDELETE_SET_NULL, OrgScoped

RUN_RUNNING: Final[str] = "running"
RUN_SUCCEEDED: Final[str] = "succeeded"
RUN_FAILED: Final[str] = "failed"
_RUNNING_WHERE: Final[str] = "status = 'running'"


class DirectoryConnection(OrgScoped):
    __tablename__ = "directory_connections"
    __table_args__ = (
        UniqueConstraint("organisation_id", name="uq_directory_connections_organisation"),
        CheckConstraint("provider IN ('okta', 'entra')", name="ck_directory_connections_provider"),
        CheckConstraint("match_attribute IN ('id', 'mail_nickname')", name="ck_directory_connections_match_attribute"),
    )

    provider: Mapped[str] = mapped_column(String(10), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(253), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    client_id: Mapped[str] = mapped_column(String(255), nullable=False)
    key_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credential_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    match_attribute: Mapped[str] = mapped_column(String(20), nullable=False)


class DirectoryGroupLink(OrgScoped):
    """An administrator's explicit statement that a team mirrors a directory group."""

    __tablename__ = "directory_group_links"
    __table_args__ = (UniqueConstraint("organisation_id", "team_id", "group_id", name="uq_directory_group_links_team_group"),)

    team_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    group_id: Mapped[str] = mapped_column(String(100), nullable=False)


class DirectoryCheckRun(OrgScoped):
    __tablename__ = "directory_check_runs"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'succeeded', 'failed')", name="ck_directory_check_runs_status"),
        Index("ix_directory_check_runs_org_started", "organisation_id", "started_at"),
        Index("uq_directory_check_runs_one_running", "organisation_id", unique=True, postgresql_where=text(_RUNNING_WHERE), sqlite_where=text(_RUNNING_WHERE)),
    )

    status: Mapped[str] = mapped_column(String(10), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    counts_json: Mapped[dict[str, int]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    findings_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    requested_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL), nullable=True, default=None)
