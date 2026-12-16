"""Persistence and mint orchestration for immutable run binding snapshots."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.binding_snapshot.build import build_slot_snapshots
from farna.binding_snapshot.schema import (
    BindingSnapshotMintRefusedError,
    SlotBindingSnapshot,
    validate_complete_slot_set,
)
from farna.db.background import background_session
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot


async def _select_run_slot_rows(session: AsyncSession, *, org_id: uuid.UUID, run_id: uuid.UUID) -> list[RunBindingSnapshot] | None:
    result = await session.execute(select(RunBindingSnapshot).join(Run, Run.id == RunBindingSnapshot.run_id).where(Run.id == run_id, Run.organisation_id == org_id).order_by(RunBindingSnapshot.slot.asc()))
    rows = result.scalars().all()
    if not isinstance(rows, list):
        return None
    return rows


def _backend_id_candidates(graph_json: Any, model_backend_pins_json: Any) -> list[str]:
    ids: set[str] = set()
    if isinstance(graph_json, Mapping):
        nodes = graph_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, Mapping):
                    value = node.get("model_backend_id")
                    if isinstance(value, str) and value.strip():
                        ids.add(value.strip())
    if isinstance(model_backend_pins_json, list):
        for pin in model_backend_pins_json:
            if isinstance(pin, Mapping):
                value = pin.get("model_backend_id")
                if isinstance(value, str) and value.strip():
                    ids.add(value.strip())
    return sorted(ids)


async def _load_model_backend_lookup(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph_json: Any,
    model_backend_pins_json: Any,
) -> dict[str, dict[str, Any]]:
    candidates = _backend_id_candidates(graph_json, model_backend_pins_json)
    backend_uuids: list[uuid.UUID] = []
    for raw in candidates:
        try:
            backend_uuids.append(uuid.UUID(raw))
        except (ValueError, AttributeError, TypeError):
            continue
    if not backend_uuids:
        return {}
    result = await session.execute(
        select(ModelBackend).where(
            ModelBackend.id.in_(backend_uuids),
            ModelBackend.organisation_id == org_id,
        )
    )
    rows = result.scalars().all()
    if not isinstance(rows, list):
        return {}
    lookup: dict[str, dict[str, Any]] = {}
    for row in rows:
        fallback_ids = getattr(row, "fallback_backend_ids", None)
        lookup[str(row.id)] = {
            "model_id": str(row.model_id),
            "provider": str(row.provider),
            "default_params": dict(row.default_params or {}),
            "fallback_backend_ids": [str(value) for value in fallback_ids] if isinstance(fallback_ids, list | tuple) else None,
        }
    return lookup


async def _load_environment_profile(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    environment_profile_id: Any,
) -> EnvironmentProfile | None:
    if not isinstance(environment_profile_id, uuid.UUID):
        return None
    result = await session.execute(
        select(EnvironmentProfile).where(
            EnvironmentProfile.id == environment_profile_id,
            EnvironmentProfile.organisation_id == org_id,
            EnvironmentProfile.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def mint_run_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    graph_json: Any,
    model_backend_pins_json: Any,
    environment_profile_id: Any,
) -> tuple[SlotBindingSnapshot, ...]:
    """Build and stage every slot snapshot row for one run (mint-time, same transaction)."""
    profile = await _load_environment_profile(session, org_id=org_id, environment_profile_id=environment_profile_id)
    if isinstance(environment_profile_id, uuid.UUID) and profile is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: bound environment profile {environment_profile_id} was not found.")
    lookup = await _load_model_backend_lookup(
        session,
        org_id=org_id,
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
    )
    snapshots = build_slot_snapshots(
        graph_json=graph_json,
        model_backend_pins_json=model_backend_pins_json,
        environment_profile=profile,
        model_backend_lookup=lookup,
    )
    validate_complete_slot_set(snapshots)
    for slot_snapshot in snapshots:
        session.add(RunBindingSnapshot(run_id=run_id, **slot_snapshot.to_record()))
    await session.flush()
    return snapshots


def _rows_to_slots(rows: list[RunBindingSnapshot]) -> tuple[SlotBindingSnapshot, ...]:
    slots = tuple(SlotBindingSnapshot.from_record(row) for row in rows)
    validate_complete_slot_set(slots)
    return slots


async def ensure_run_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Return a run's immutable binding snapshot, minting once only when absent."""
    rows = await _select_run_slot_rows(session, org_id=org_id, run_id=run_id)
    if rows is None:
        return None
    if rows:
        return _rows_to_slots(rows)
    run_result = await session.execute(select(Run).where(Run.id == run_id, Run.organisation_id == org_id))
    run = run_result.scalar_one_or_none()
    if run is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: run {run_id} was not found.")
    snapshot_result = await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.id == run.snapshot_id))
    snapshot = snapshot_result.scalar_one_or_none()
    if snapshot is None:
        raise BindingSnapshotMintRefusedError(f"Binding snapshot mint refused: run snapshot {run.snapshot_id} was not found.")
    try:
        async with session.begin_nested():
            return await mint_run_binding_snapshot_in_session(
                session,
                run_id=run_id,
                org_id=org_id,
                graph_json=getattr(snapshot, "graph_json", None),
                model_backend_pins_json=getattr(snapshot, "model_backend_pins_json", None),
                environment_profile_id=getattr(snapshot, "environment_profile_id", None),
            )
    except IntegrityError:
        rows_after = await _select_run_slot_rows(session, org_id=org_id, run_id=run_id)
        if not rows_after:
            raise
        return _rows_to_slots(rows_after)


async def ensure_run_binding_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Load or mint a run's immutable binding snapshot in a background transaction."""
    async with background_session(org_id, session_factory=session_factory) as session:
        return await ensure_run_binding_snapshot_in_session(session, org_id=org_id, run_id=run_id)


async def load_complete_binding_snapshot_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> tuple[SlotBindingSnapshot, ...] | None:
    """Load an existing run binding snapshot; fail closed if it is partial."""
    rows = await _select_run_slot_rows(session, org_id=org_id, run_id=run_id)
    if rows is None:
        return None
    if not rows:
        return None
    return _rows_to_slots(rows)


__all__ = [
    "ensure_run_binding_snapshot",
    "ensure_run_binding_snapshot_in_session",
    "load_complete_binding_snapshot_in_session",
    "mint_run_binding_snapshot_in_session",
]
