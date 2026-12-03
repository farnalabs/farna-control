"""Persistence for the licence and dependency gate (FAR-2935).

Three append-only records back the gate:

``LicenceGateBaseline``
    One accepted baseline per install: who accepted it, when, why, the policy
    version it was captured under, and a hash of the finding set. A baseline is
    a decision a named person made, so ``accepted_by_account_id`` is NOT NULL and
    the identity is snapshotted alongside it.
``LicenceGateWaiver``
    One row per suppressed finding. ``kind`` is ``baseline`` (captured with the
    install) or ``waiver`` (an explicit, operator-authored exception). Every row
    names an owner, a reason and an expiry; an expired row suppresses nothing.
``LicenceGateVerdict``
    One row per gate run: the policy version in force, the verdict, the
    deterministic verdict hash, the counts and the full report text. Recording
    the policy version with every verdict is what makes a decision reproducible.

Tenancy
-------
None of these tables carries its own ``organisation_id``: they are children of
``collection_install``, whose row is the org-scoped parent (the same shape as
``collection_install_entity``, FAR-1754). Access MUST resolve the install under
the caller's organisation context first; the DB helpers in
``farna.core.licence_gate.baseline`` do exactly that. A direct by-id read of a
child row would bypass the tenant boundary, so no such read is exposed.

All three tables are append-only history: no ``updated_at`` and no soft delete.
A waiver stops applying by expiry, never by mutation, so the audit trail is
never rewritten.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import Base

# Repeated DDL literals kept in ONE place so the model and the migration stay
# obviously aligned and Sonar's duplicated-literal rule has a single source.
_UUID_DEFAULT_SQL = "gen_random_uuid()"
_COLLECTION_INSTALL_INSTALL_ID = "collection_install.install_id"


class LicenceGateBaseline(Base):
    """The accepted baseline captured when the gate entry is installed."""

    __tablename__ = "licence_gate_baselines"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(_UUID_DEFAULT_SQL),
    )
    collection_install_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey(
            _COLLECTION_INSTALL_INSTALL_ID,
            ondelete="CASCADE",
            name="fk_licence_gate_baselines_collection_install_id",
        ),
        nullable=False,
        index=True,
    )
    accepted_by_account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("accounts.id", ondelete="RESTRICT", name="fk_licence_gate_baselines_accepted_by"),
        nullable=False,
        index=True,
    )
    accepted_by_identity: Mapped[str] = mapped_column(String(320), nullable=False)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    findings_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    waiver_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class LicenceGateWaiver(Base):
    """One accepted finding, either captured in the baseline or explicitly waived."""

    __tablename__ = "licence_gate_waivers"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('baseline', 'waiver')",
            name="ck_licence_gate_waivers_kind",
        ),
        CheckConstraint(
            "kind <> 'baseline' OR baseline_id IS NOT NULL",
            name="ck_licence_gate_waivers_baseline_linked",
        ),
        Index(
            "uq_licence_gate_waivers_install_finding_kind",
            "collection_install_id",
            "finding_key",
            "kind",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(_UUID_DEFAULT_SQL),
    )
    baseline_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey(
            "licence_gate_baselines.id",
            ondelete="CASCADE",
            name="fk_licence_gate_waivers_baseline_id",
        ),
        nullable=True,
        index=True,
    )
    collection_install_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey(
            _COLLECTION_INSTALL_INSTALL_ID,
            ondelete="CASCADE",
            name="fk_licence_gate_waivers_collection_install_id",
        ),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    finding_key: Mapped[str] = mapped_column(String(64), nullable=False)
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    licence: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    rule: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("accounts.id", ondelete="RESTRICT", name="fk_licence_gate_waivers_owner"),
        nullable=False,
        index=True,
    )
    owner_identity: Mapped[str] = mapped_column(String(320), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LicenceGateVerdict(Base):
    """One gate run: the policy version, the verdict and the full report."""

    __tablename__ = "licence_gate_verdicts"
    __table_args__ = (
        CheckConstraint(
            "verdict IN ('pass', 'fail')",
            name="ck_licence_gate_verdicts_verdict",
        ),
        Index(
            "ix_licence_gate_verdicts_install_created",
            "collection_install_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(_UUID_DEFAULT_SQL),
    )
    collection_install_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey(
            _COLLECTION_INSTALL_INSTALL_ID,
            ondelete="CASCADE",
            name="fk_licence_gate_verdicts_collection_install_id",
        ),
        nullable=False,
        index=True,
    )
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    verdict: Mapped[str] = mapped_column(String(10), nullable=False)
    verdict_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    blocking_count: Mapped[int] = mapped_column(Integer, nullable=False)
    waived_count: Mapped[int] = mapped_column(Integer, nullable=False)
    baseline_count: Mapped[int] = mapped_column(Integer, nullable=False)
    dependencies_count: Mapped[int] = mapped_column(Integer, nullable=False)
    output_text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
