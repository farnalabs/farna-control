"""run_binding_snapshots — immutable per-slot binding record for a run (SNAP-01).

One row per (run, closed port slot) recording contract version, adapter
identity, manifest digest, resolved capabilities and degrades, and model
identity provenance. A minted row is immutable: a DB trigger rejects UPDATE
and the ORM listener blocks ORM UPDATE before flush.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.binding_slots import BINDING_SNAPSHOT_SLOT_VALUES
from farna.db.models.base import JSONB_COL, UUID_DEFAULT_SQL, Base

_SLOT_CHECK_SQL = "slot IN (" + ", ".join(f"'{value}'" for value in BINDING_SNAPSHOT_SLOT_VALUES) + ")"


class RunBindingSnapshotImmutableError(RuntimeError):
    """Raised when an immutable run binding snapshot row is updated."""


class RunBindingSnapshot(Base):
    """Immutable mint-time binding snapshot for one run and one port slot."""

    __tablename__ = "run_binding_snapshots"
    __table_args__ = (
        UniqueConstraint("run_id", "slot", name="uq_run_binding_snapshots_run_slot"),
        CheckConstraint(_SLOT_CHECK_SQL, name="ck_run_binding_snapshots_slot"),
        Index("ix_run_binding_snapshots_run_id", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text(UUID_DEFAULT_SQL),
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="CASCADE", name="fk_run_binding_snapshots_run_id"),
        nullable=False,
    )
    slot: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_version: Mapped[str] = mapped_column(String(32), nullable=False)
    adapter_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    adapter_version: Mapped[str] = mapped_column(String(128), nullable=False)
    adapter_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    manifest_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    resolved_capabilities: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    capability_deltas: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_requested_classes: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_requested_identities: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_served_identities: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_identity_origins: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_identity_provenance: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    binding_config: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )


@event.listens_for(RunBindingSnapshot, "before_update")
def _block_run_binding_snapshot_update(_mapper: object, _connection: object, target: RunBindingSnapshot) -> None:
    raise RunBindingSnapshotImmutableError(f"RunBindingSnapshot {getattr(target, 'id', '?')} cannot be updated: run binding snapshots are immutable after mint")


__all__ = ["RunBindingSnapshot", "RunBindingSnapshotImmutableError"]
