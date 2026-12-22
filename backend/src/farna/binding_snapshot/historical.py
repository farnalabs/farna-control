"""Historical read projection of the immutable run binding snapshot (SNAP-02).

The run record, receipt and evidence export resolve binding values from the
minted ``run_binding_snapshots`` rows only. They never read a live adapter,
binding or configuration row and never mint a snapshot on a read path (minting
would read live configuration).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.binding_slots import BINDING_SNAPSHOT_SCHEMA_VERSION, BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot.schema import SlotBindingSnapshot, validate_complete_slot_set
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot

_SLOT_ORDER: dict[str, int] = {slot: index for index, slot in enumerate(BINDING_SNAPSHOT_SLOT_VALUES)}


async def load_run_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Read a run's minted binding snapshot without touching live configuration.

    Returns ``None`` when no snapshot rows exist (a legacy run minted before
    the snapshot shipped). Never mints: minting reads live model-backend,
    environment-profile, agent and connector rows, which a historical read
    must not do.
    """
    result = await session.execute(select(RunBindingSnapshot).join(Run, Run.id == RunBindingSnapshot.run_id).where(Run.id == run_id, Run.organisation_id == org_id).order_by(RunBindingSnapshot.slot.asc()))
    rows = list(result.scalars().all())
    if not rows:
        return None
    snapshots = tuple(SlotBindingSnapshot.from_record(row) for row in rows)
    validate_complete_slot_set(snapshots)
    return snapshots


async def load_run_binding_snapshots_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, tuple[SlotBindingSnapshot, ...] | None]:
    """Batch-read minted binding snapshots for *run_ids* in one query.

    Returns a mapping keyed by every supplied run id: runs with no minted rows
    map to ``None`` (legacy runs), while present rows are grouped per run,
    ordered by slot and validated as a complete slot set. Never reads live
    configuration and never mints.
    """
    if not run_ids:
        return {}
    stmt = select(RunBindingSnapshot).join(Run, Run.id == RunBindingSnapshot.run_id).where(Run.id.in_(list(run_ids)), Run.organisation_id == org_id).order_by(RunBindingSnapshot.run_id.asc(), RunBindingSnapshot.slot.asc())
    result = await session.execute(stmt)
    grouped: dict[uuid.UUID, list[RunBindingSnapshot]] = {}
    for row in result.scalars().all():
        grouped.setdefault(row.run_id, []).append(row)
    snapshots_by_run: dict[uuid.UUID, tuple[SlotBindingSnapshot, ...] | None] = {}
    for run_id in run_ids:
        rows = grouped.get(run_id)
        if not rows:
            snapshots_by_run[run_id] = None
            continue
        snapshots = tuple(SlotBindingSnapshot.from_record(row) for row in rows)
        validate_complete_slot_set(snapshots)
        snapshots_by_run[run_id] = snapshots
    return snapshots_by_run


def binding_snapshot_payload(snapshots: Sequence[SlotBindingSnapshot] | None) -> dict[str, Any] | None:
    """Render the snapshot values for a historical read (no live lookups).

    Returns ``None`` when the run has no minted snapshot. The slot records are
    ordered by the closed slot vocabulary so the payload is deterministic across
    the run record API, the receipt and the signed evidence record.
    """
    if snapshots is None:
        return None
    ordered = tuple(sorted(snapshots, key=lambda snapshot: _SLOT_ORDER[snapshot.slot]))
    validate_complete_slot_set(ordered)
    return {
        "schema_version": BINDING_SNAPSHOT_SCHEMA_VERSION,
        "slots": [snapshot.to_record() for snapshot in ordered],
    }


__all__ = [
    "binding_snapshot_payload",
    "load_run_binding_snapshot_in_session",
    "load_run_binding_snapshots_in_session",
]
