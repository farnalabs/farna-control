"""run_trace_refs — typed pointers from a run node attempt to an external trace.

One row per ``(run_id, node_id, attempt, provider)``. Farna stores only the
small pointer (host, project, tags, observed session id and an optional
outbound link) — never trace content. The trace itself is harness-reported;
the session id is observed by Farna on the harness stdout stream; the tags are
derived. Those provenance classes are kept separate on the row.

Rows inherit their parent run's retention (``run_id`` is ``ON DELETE CASCADE``)
and are org-isolated by the ``rls_org_isolation`` policy created in migration
0413. The host and project id are snapshotted per row so a later configuration
change never rewrites an existing link.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

TRACE_PROVIDER_LANGFUSE: Final[str] = "langfuse"

TRACE_STATUS_CONFIGURED: Final[str] = "configured"
TRACE_STATUS_SESSION_SEEN: Final[str] = "session_seen"
TRACE_STATUS_CONFIRMED: Final[str] = "confirmed"
TRACE_STATUS_PENDING: Final[str] = "pending"
TRACE_STATUS_STALE: Final[str] = "stale"
TRACE_STATUS_ABSENT: Final[str] = "absent"
TRACE_STATUS_UNVERIFIABLE: Final[str] = "unverifiable"

TRACE_STATUS_LADDER: Final[tuple[str, ...]] = (
    TRACE_STATUS_CONFIGURED,
    TRACE_STATUS_SESSION_SEEN,
    TRACE_STATUS_CONFIRMED,
    TRACE_STATUS_PENDING,
    TRACE_STATUS_STALE,
    TRACE_STATUS_ABSENT,
    TRACE_STATUS_UNVERIFIABLE,
)

TRACE_LINK_KIND_SESSION: Final[str] = "session"
TRACE_LINK_KIND_TRACE: Final[str] = "trace"

_TRACE_STATUS_SQL: Final[str] = "status IN ('configured', 'session_seen', 'confirmed', 'pending', 'stale', 'absent', 'unverifiable')"
_LINK_KIND_SQL: Final[str] = "link_kind IS NULL OR link_kind IN ('session', 'trace')"

__all__ = [
    "TRACE_LINK_KIND_SESSION",
    "TRACE_LINK_KIND_TRACE",
    "TRACE_PROVIDER_LANGFUSE",
    "TRACE_STATUS_ABSENT",
    "TRACE_STATUS_CONFIGURED",
    "TRACE_STATUS_CONFIRMED",
    "TRACE_STATUS_LADDER",
    "TRACE_STATUS_PENDING",
    "TRACE_STATUS_SESSION_SEEN",
    "TRACE_STATUS_STALE",
    "TRACE_STATUS_UNVERIFIABLE",
    "RunTraceRef",
]


class RunTraceRef(OrgScoped):
    """One node attempt's pointer to its external trace (see module docstring)."""

    __tablename__ = "run_trace_refs"
    __table_args__ = (
        UniqueConstraint("run_id", "node_id", "attempt", "provider", name="uq_run_trace_refs_run_node_attempt_provider"),
        CheckConstraint("attempt >= 0", name="ck_run_trace_refs_attempt_non_negative"),
        CheckConstraint(_TRACE_STATUS_SQL, name="ck_run_trace_refs_status"),
        CheckConstraint(_LINK_KIND_SQL, name="ck_run_trace_refs_link_kind"),
        Index("ix_run_trace_refs_organisation_run", "organisation_id", "run_id"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    node_id: Mapped[str] = mapped_column(Text(), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer(), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default=TRACE_PROVIDER_LANGFUSE)
    host: Mapped[str | None] = mapped_column(String(512), nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_tag: Mapped[str] = mapped_column(String(255), nullable=False)
    node_tag: Mapped[str] = mapped_column(String(512), nullable=False)
    attempt_tag: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    link: Mapped[str | None] = mapped_column(Text(), nullable=True)
    link_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    provenance: Mapped[dict[str, str]] = mapped_column(JSONB_COL, nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
