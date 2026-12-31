"""Dedicated per-attempt agent bundle-fetch grant credential.

``agent_bundle_grants`` is a first-class credential type for the runner-facing
canonical bundle endpoint.  Each row binds the claims validated on every fetch:
organisation, run, snapshot, node, dispatch attempt, agent version, exact
``bundle_digest`` and audience.  The raw token is never stored; only its lookup
prefix and SHA-256 digest.  Grants are short-lived, non-refreshable, and revoked
on node completion, run finalisation, cancellation and by the compensating
sweep.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import OrgScoped

_GRANT_LIVE_PREDICATE = "revoked_at IS NULL"
AGENT_BUNDLE_GRANT_AUDIENCE = "agent-bundle-fetch"
AGENT_BUNDLE_GRANT_REVOCATION_REASONS: tuple[str, ...] = (
    "node_completed",
    "run_teardown",
    "sweep",
    "superseded",
)


class AgentBundleGrant(OrgScoped):
    """Short-TTL dedicated bundle-fetch credential bound to one dispatch attempt."""

    __tablename__ = "agent_bundle_grants"
    __table_args__ = (
        UniqueConstraint("lookup_prefix", name="uq_agent_bundle_grants_lookup_prefix"),
        ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            ondelete="CASCADE",
            name="fk_agent_bundle_grants_run",
        ),
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            ["agent_versions.id", "agent_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_bundle_grants_agent_version",
        ),
        ForeignKeyConstraint(
            ["snapshot_id", "organisation_id"],
            ["pipeline_snapshots.id", "pipeline_snapshots.organisation_id"],
            ondelete="CASCADE",
            name="fk_agent_bundle_grants_snapshot",
        ),
        CheckConstraint("length(bundle_digest) = 64", name="ck_agent_bundle_grants_bundle_digest_len"),
        CheckConstraint("length(lookup_prefix) = 8", name="ck_agent_bundle_grants_lookup_prefix_len"),
        CheckConstraint("length(hashed_secret) = 64", name="ck_agent_bundle_grants_hashed_secret_len"),
        CheckConstraint("attempt_id <> ''", name="ck_agent_bundle_grants_attempt_id_not_empty"),
        CheckConstraint("audience <> ''", name="ck_agent_bundle_grants_audience_not_empty"),
        CheckConstraint(
            "revoked_reason IS NULL OR revoked_reason IN ('node_completed', 'run_teardown', 'sweep', 'superseded')",
            name="ck_agent_bundle_grants_revoked_reason",
        ),
        Index(
            "uq_agent_bundle_grants_live_attempt",
            "organisation_id",
            "run_id",
            "node_id",
            "attempt_id",
            unique=True,
            postgresql_where=text(_GRANT_LIVE_PREDICATE),
            sqlite_where=text(_GRANT_LIVE_PREDICATE),
        ),
        Index(
            "ix_agent_bundle_grants_live_run",
            "organisation_id",
            "run_id",
            postgresql_where=text(_GRANT_LIVE_PREDICATE),
            sqlite_where=text(_GRANT_LIVE_PREDICATE),
        ),
        Index("ix_agent_bundle_grants_node", "organisation_id", "run_id", "node_id"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    node_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    bundle_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    audience: Mapped[str] = mapped_column(String(64), nullable=False, default=AGENT_BUNDLE_GRANT_AUDIENCE)
    lookup_prefix: Mapped[str] = mapped_column(String(8), nullable=False)
    hashed_secret: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    revoked_reason: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
