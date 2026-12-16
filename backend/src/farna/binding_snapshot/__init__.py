"""Immutable run binding snapshot (SNAP-01, SNAP-04)."""

from __future__ import annotations

from farna.binding_snapshot.build import (
    FrozenEnvironmentProfile,
    adapter_digest,
    base_cell_slot_manifests,
    build_slot_snapshots,
    frozen_environment_profile,
    frozen_model_backends,
)
from farna.binding_snapshot.mint import (
    ensure_run_binding_snapshot,
    ensure_run_binding_snapshot_in_session,
    load_complete_binding_snapshot_in_session,
    mint_run_binding_snapshot_in_session,
)
from farna.binding_snapshot.runtime import (
    clear_run_binding_snapshot,
    get_run_binding_snapshot,
    get_run_binding_snapshot_run_id,
    set_run_binding_snapshot,
    slot_snapshot,
    snapshot_by_slot,
)
from farna.binding_snapshot.schema import (
    SNAPSHOT_SLOT_FIELDS,
    BindingSnapshotError,
    BindingSnapshotIncompleteError,
    BindingSnapshotMintRefusedError,
    BindingSnapshotValidationError,
    CapabilityDeltaRecord,
    SlotBindingSnapshot,
    SnapshotProvenance,
    SnapshotProvenanceClass,
    validate_complete_slot_set,
)

__all__ = [
    "SNAPSHOT_SLOT_FIELDS",
    "BindingSnapshotError",
    "BindingSnapshotIncompleteError",
    "BindingSnapshotMintRefusedError",
    "BindingSnapshotValidationError",
    "CapabilityDeltaRecord",
    "FrozenEnvironmentProfile",
    "SlotBindingSnapshot",
    "SnapshotProvenance",
    "SnapshotProvenanceClass",
    "adapter_digest",
    "base_cell_slot_manifests",
    "build_slot_snapshots",
    "clear_run_binding_snapshot",
    "ensure_run_binding_snapshot",
    "ensure_run_binding_snapshot_in_session",
    "frozen_environment_profile",
    "frozen_model_backends",
    "get_run_binding_snapshot",
    "get_run_binding_snapshot_run_id",
    "load_complete_binding_snapshot_in_session",
    "mint_run_binding_snapshot_in_session",
    "set_run_binding_snapshot",
    "slot_snapshot",
    "snapshot_by_slot",
    "validate_complete_slot_set",
]
