"""Immutable run binding snapshot (SNAP-01, SNAP-04)."""

from __future__ import annotations

from farna.binding_snapshot.build import (
    FrozenEnvironmentProfile,
    adapter_digest,
    base_cell_slot_manifests,
    build_slot_snapshots,
    frozen_conformance_agent_entries,
    frozen_endpoint_profile,
    frozen_environment_profile,
    frozen_model_backends,
    frozen_runner_binding_backends,
)
from farna.binding_snapshot.historical import (
    binding_snapshot_payload,
    load_run_binding_snapshot_in_session,
    load_run_binding_snapshots_in_session,
)
from farna.binding_snapshot.mint import (
    RunSnapshotReference,
    ensure_run_binding_snapshot,
    ensure_run_binding_snapshot_in_session,
    mint_run_binding_snapshot_in_session,
)
from farna.binding_snapshot.onboarding_snapshot import (
    ONBOARDING_RUN_SNAPSHOT_KEY,
    build_onboarding_run_snapshot,
    read_onboarding_run_snapshot,
    snapshot_content_digest,
    verify_run_snapshot_digest,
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
    MODEL_IDENTITY_PROVENANCE_FIELDS,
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
    "MODEL_IDENTITY_PROVENANCE_FIELDS",
    "ONBOARDING_RUN_SNAPSHOT_KEY",
    "SNAPSHOT_SLOT_FIELDS",
    "BindingSnapshotError",
    "BindingSnapshotIncompleteError",
    "BindingSnapshotMintRefusedError",
    "BindingSnapshotValidationError",
    "CapabilityDeltaRecord",
    "FrozenEnvironmentProfile",
    "RunSnapshotReference",
    "SlotBindingSnapshot",
    "SnapshotProvenance",
    "SnapshotProvenanceClass",
    "adapter_digest",
    "base_cell_slot_manifests",
    "binding_snapshot_payload",
    "build_onboarding_run_snapshot",
    "build_slot_snapshots",
    "clear_run_binding_snapshot",
    "ensure_run_binding_snapshot",
    "ensure_run_binding_snapshot_in_session",
    "frozen_conformance_agent_entries",
    "frozen_endpoint_profile",
    "frozen_environment_profile",
    "frozen_model_backends",
    "frozen_runner_binding_backends",
    "get_run_binding_snapshot",
    "get_run_binding_snapshot_run_id",
    "load_run_binding_snapshot_in_session",
    "load_run_binding_snapshots_in_session",
    "mint_run_binding_snapshot_in_session",
    "read_onboarding_run_snapshot",
    "set_run_binding_snapshot",
    "slot_snapshot",
    "snapshot_by_slot",
    "snapshot_content_digest",
    "validate_complete_slot_set",
    "verify_run_snapshot_digest",
]
