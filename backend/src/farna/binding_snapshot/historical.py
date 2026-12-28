"""Historical read projection of the immutable run binding snapshot (SNAP-02, SNAP-05).

The run record, receipt and evidence export resolve binding values from the
minted ``run_binding_snapshots`` rows only. They never read a live adapter,
binding or configuration row and never mint a snapshot on a read path (minting
would read live configuration). The rendered payload also carries the snapshot
identity (owning run id, mint timestamp and content digest) with its per-field
provenance, so the receipt and signed evidence record identify the same frozen
snapshot the run record renders.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.binding_slots import BINDING_SNAPSHOT_SCHEMA_VERSION, BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot.onboarding_snapshot import read_onboarding_run_snapshot, verify_run_snapshot_digest
from farna.binding_snapshot.schema import BindingSnapshotValidationError, SlotBindingSnapshot, validate_complete_slot_set
from farna.binding_snapshot_identity import seal_binding_snapshot_payload, snapshot_identity_provenance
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


def binding_snapshot_content(snapshots: Sequence[SlotBindingSnapshot] | None) -> dict[str, Any] | None:
    """Build the ordered slot records with row-derived identity and provenance (unsealed).

    Returns ``None`` when the run has no minted snapshot. Callers that render a
    surface must mask this payload and then seal it exactly once
    (:func:`farna.core.binding_snapshot_render.render_binding_snapshot_payload`),
    so the digest is derived over masked bytes and no raw credential-bearing
    value is ever hashed for a rendered surface.
    """
    if snapshots is None:
        return None
    ordered = tuple(sorted(snapshots, key=lambda snapshot: _SLOT_ORDER[snapshot.slot]))
    validate_complete_slot_set(ordered)
    for snapshot in ordered:
        if snapshot.slot != "execution_environment":
            continue
        onboarding_snapshot = read_onboarding_run_snapshot(snapshot.to_record())
        if onboarding_snapshot is not None and not verify_run_snapshot_digest(onboarding_snapshot):
            raise BindingSnapshotValidationError("Run onboarding snapshot digest does not match its content.")
    identity = _snapshot_identity_values(ordered)
    return {
        "schema_version": BINDING_SNAPSHOT_SCHEMA_VERSION,
        "snapshot_identity": identity,
        "snapshot_identity_provenance": snapshot_identity_provenance(identity),
        "slots": [snapshot.to_record() for snapshot in ordered],
    }


def binding_snapshot_payload(snapshots: Sequence[SlotBindingSnapshot] | None) -> dict[str, Any] | None:
    """Render the unmasked snapshot values for a historical read (no live lookups).

    Returns ``None`` when the run has no minted snapshot. The slot records are
    ordered by the closed slot vocabulary so the payload is deterministic across
    the run record API, the receipt and the signed evidence record. The
    snapshot-level identity (owning run id, mint timestamp and derived content
    digest) and its per-field provenance sit alongside the slot records.
    """
    return seal_binding_snapshot_payload(binding_snapshot_content(snapshots))


def _snapshot_identity_values(snapshots: Sequence[SlotBindingSnapshot]) -> dict[str, Any]:
    """Read the snapshot-level identity values from the immutable row projection."""
    run_ids = sorted({snapshot.snapshot_run_id for snapshot in snapshots if snapshot.snapshot_run_id})
    if len(run_ids) > 1:
        raise BindingSnapshotValidationError("Binding snapshot rows belong to more than one run.")
    minted_values = sorted({snapshot.snapshot_minted_at for snapshot in snapshots if snapshot.snapshot_minted_at})
    identity: dict[str, Any] = {}
    if run_ids:
        identity["run_id"] = run_ids[0]
    if minted_values:
        identity["minted_at"] = minted_values[0]
    return identity


__all__ = [
    "binding_snapshot_content",
    "binding_snapshot_payload",
    "load_run_binding_snapshot_in_session",
    "load_run_binding_snapshots_in_session",
]
