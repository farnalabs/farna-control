"""Run-scoped immutable binding snapshot context for dispatch."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from contextvars import ContextVar

from farna.binding_snapshot.schema import SlotBindingSnapshot

_RUN_BINDING_SNAPSHOT: ContextVar[tuple[SlotBindingSnapshot, ...] | None] = ContextVar(
    "run_binding_snapshot",
    default=None,
)
_ACTIVE_RUN_ID: ContextVar[uuid.UUID | None] = ContextVar("run_binding_snapshot_run_id", default=None)


def set_run_binding_snapshot(snapshots: tuple[SlotBindingSnapshot, ...] | None, *, run_id: uuid.UUID | None = None) -> None:
    """Bind the immutable snapshot for the current execution context."""
    _RUN_BINDING_SNAPSHOT.set(snapshots)
    _ACTIVE_RUN_ID.set(run_id if snapshots is not None else None)


def get_run_binding_snapshot() -> tuple[SlotBindingSnapshot, ...] | None:
    """Return the active run's immutable binding snapshot, if loaded."""
    return _RUN_BINDING_SNAPSHOT.get()


def get_run_binding_snapshot_run_id() -> uuid.UUID | None:
    """Return the run id the active binding snapshot belongs to."""
    return _ACTIVE_RUN_ID.get()


def clear_run_binding_snapshot() -> None:
    """Clear the run-scoped binding snapshot context."""
    _RUN_BINDING_SNAPSHOT.set(None)
    _ACTIVE_RUN_ID.set(None)


def slot_snapshot(slot: str) -> SlotBindingSnapshot | None:
    """Return one active slot snapshot by slot name."""
    snapshot = _RUN_BINDING_SNAPSHOT.get()
    if snapshot is None:
        return None
    for entry in snapshot:
        if entry.slot == slot:
            return entry
    return None


def snapshot_by_slot(snapshots: tuple[SlotBindingSnapshot, ...] | None) -> Mapping[str, SlotBindingSnapshot]:
    """Index a slot snapshot tuple by slot name."""
    if snapshots is None:
        return {}
    return {entry.slot: entry for entry in snapshots}


__all__ = [
    "clear_run_binding_snapshot",
    "get_run_binding_snapshot",
    "get_run_binding_snapshot_run_id",
    "set_run_binding_snapshot",
    "slot_snapshot",
    "snapshot_by_slot",
]
