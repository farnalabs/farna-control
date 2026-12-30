import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, Base, OrgScoped, TimestampMixin

#: Explicit attribution marker values for ``error_events.attribution``.
#:
#: ``organisation`` — an organisation-scoped error (``organisation_id`` set).
#: ``unattributed`` — a genuinely unattributed error (pre-auth / no org), with
#: ``organisation_id IS NULL``. The marker is a stated fact so the viewer never
#: has to infer "belongs to nobody" from a NULL organisation.
ATTRIBUTION_ORGANISATION = "organisation"
ATTRIBUTION_UNATTRIBUTED = "unattributed"

#: The exact predicate selecting unattributed error events. Both the ORM partial
#: index and the crud read path use this spelling so the index supports the scan.
UNATTRIBUTED_EVENT_PREDICATE = "attribution = 'unattributed' AND organisation_id IS NULL"


class ErrorEvent(OrgScoped):
    __tablename__ = "error_events"

    __table_args__ = (
        CheckConstraint("level IN ('error', 'warning', 'critical')", name="ck_error_events_level"),
        CheckConstraint("source IN ('backend', 'frontend', 'celery', 'saq')", name="ck_error_events_source"),
        CheckConstraint("status IN ('new', 'acknowledged', 'resolved', 'archived')", name="ck_error_events_status"),
        CheckConstraint(
            "attribution IN ('organisation', 'unattributed')",
            name="ck_error_events_attribution",
        ),
        CheckConstraint(
            "attribution IS NULL OR ((attribution = 'unattributed' AND organisation_id IS NULL) OR (attribution = 'organisation' AND organisation_id IS NOT NULL))",
            name="ck_error_events_attribution_consistent",
        ),
        Index("ix_error_events_org_fingerprint_created_at", "organisation_id", "fingerprint", "created_at"),
        # Supports the system-admin unattributed read (migration 0413). Partial
        # index whose predicate matches the exact read predicate.
        Index(
            "ix_error_events_unattributed_created_at",
            "created_at",
            postgresql_where=text(UNATTRIBUTED_EVENT_PREDICATE),
            sqlite_where=text(UNATTRIBUTED_EVENT_PREDICATE),
        ),
    )

    # Overridden from ``OrgScoped``: unattributed (pre-auth) errors have no
    # organisation, so the column is nullable. Org-scoped rows still set it and
    # the FK/RLS behaviour is unchanged for them. The base mixin types the
    # attribute non-nullable for every other model; this model deliberately
    # widens it (the CHECK constraint ties attribution to the NULL).
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(  # type: ignore[assignment]
        Uuid(),
        ForeignKey("organisations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    stacktrace: Mapped[str | None] = mapped_column(Text)
    context_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    environment: Mapped[str | None] = mapped_column(String(50))
    version: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="new")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Explicit attribution marker (see module-level constants). NULL on legacy
    # rows written before migration 0413.
    attribution: Mapped[str | None] = mapped_column(String(20))
    # Per-signal ingestion marker (FAR-151, §15.8): ``agent.failed``,
    # ``agent.no_op``, ``agent.stall``, ``contract.schema``, or a
    # harness/sandbox/connector error class. NULL for legacy events. The
    # fingerprint stays stable per (signal, pipeline_id); run_id lives in
    # ``context_json``, never in the fingerprint.
    signal: Mapped[str | None] = mapped_column(String(100))


class UnattributedErrorAggregate(TimestampMixin, Base):
    """Bounded dedupe counter for unattributed (pre-auth) error events.

    Pre-auth routes are internet-facing, so one row per hit would be a
    self-inflicted incident. Hits are collapsed by
    ``(dedupe_key, window_start)`` — where ``dedupe_key`` hashes
    ``route|status_code|error_class`` and ``window_start`` is the tumbling
    ``UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS`` bucket — holding an occurrence
    count and first/last seen timestamps. The unique constraint enforces the
    ceiling: at most one row per distinct key per window, no matter the rate.

    ``event_id`` points at the single unattributed ``error_events`` row created
    for the bucket. This table is instance-global (no organisation_id): the
    error payload itself stays in ``error_events`` under RLS, and both this
    table and the unattributed reads are written/read with the system
    (BYPASSRLS) role behind the system-admin gate.
    """

    __tablename__ = "unattributed_error_aggregates"

    __table_args__ = (
        UniqueConstraint("dedupe_key", "window_start", name="uq_unattributed_error_aggregates_key_window"),
        Index("ix_unattributed_error_aggregates_last_seen", "last_seen"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    route: Mapped[str] = mapped_column(String(512), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    error_class: Mapped[str] = mapped_column(String(255), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurrence_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("error_events.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
