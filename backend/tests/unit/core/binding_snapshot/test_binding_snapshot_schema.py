"""SNAP-01 schema contract: every slot field, base-cell population, immutability shape."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.binding_slots import BINDING_SNAPSHOT_SLOT_VALUES
from farna.binding_snapshot import (
    SNAPSHOT_SLOT_FIELDS,
    BindingSnapshotIncompleteError,
    BindingSnapshotValidationError,
    CapabilityDeltaRecord,
    SlotBindingSnapshot,
    SnapshotProvenance,
    SnapshotProvenanceClass,
    base_cell_slot_manifests,
    build_slot_snapshots,
    frozen_environment_profile,
    frozen_model_backends,
    validate_complete_slot_set,
)
from farna.core.capability_manifest import Port, contract_reference_manifest
from farna.db.models.run_binding_snapshot import RunBindingSnapshot

_REQUIRED_SLOT_ATTRIBUTES = (
    "slot",
    "contract_version",
    "adapter_identifier",
    "adapter_version",
    "adapter_digest",
    "manifest_digest",
    "resolved_capabilities",
    "capability_deltas",
    "model_requested_class",
    "model_requested_identity",
    "model_served_identity",
    "model_identity_origin",
    "model_identity_provenance",
    "binding_config",
)

_DB_COLUMNS_FOR_SLOT_FIELDS = {
    "slot": {"slot"},
    "contract_version": {"contract_version"},
    "adapter_identifier": {"adapter_identifier"},
    "adapter_version": {"adapter_version"},
    "adapter_digest": {"adapter_digest"},
    "manifest_digest": {"manifest_digest"},
    "resolved_capabilities": {"resolved_capabilities"},
    "capability_deltas": {"capability_deltas"},
    "model_requested_class": {"model_requested_class"},
    "model_requested_identity": {"model_requested_identity"},
    "model_served_identity": {"model_served_identity"},
    "model_identity_origin": {"model_identity_origin"},
    "model_identity_provenance": {
        "model_identity_provenance_class",
        "model_identity_provenance_method",
        "model_identity_provenance_author",
        "model_identity_provenance_reason",
    },
    "binding_config": {"binding_config"},
}


def _mint_inputs() -> dict[str, Any]:
    profile_id = uuid.uuid4()
    org_id = uuid.uuid4()
    backend_id = str(uuid.uuid4())
    profile = SimpleNamespace(
        id=profile_id,
        organisation_id=org_id,
        name="Base Cell Profile",
        provider_type="e2b",
        image_ref="python:3.12-slim",
        capabilities_json=["workspace.exec"],
        config_json={"timeout_seconds": 600},
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=1800,
        visibility="org",
        owner_team_id=None,
        status="active",
    )
    graph_json = {
        "nodes": [
            {
                "id": "node-1",
                "node_type": "agent",
                "model_class": "builder",
                "model_backend_id": backend_id,
                "_model_origin": "node_model_class",
                "_resolved_model": "planner-model",
            }
        ],
        "edges": [],
    }
    pins = [{"agent_id": str(uuid.uuid4()), "model_backend_id": backend_id, "model_id": "planner-model"}]
    lookup = {
        backend_id: {
            "provider": "custom",
            "model_id": "planner-model",
            "default_params": {"fixture_map": {"hi": "hello"}},
            "fallback_backend_ids": None,
        }
    }
    return {
        "graph_json": graph_json,
        "model_backend_pins_json": pins,
        "environment_profile": profile,
        "model_backend_lookup": lookup,
    }


def test_snapshot_slot_vocabulary_matches_closed_port_set() -> None:
    assert tuple(port.value for port in Port) == BINDING_SNAPSHOT_SLOT_VALUES


def test_schema_declares_every_slot_field_on_the_contract_and_the_table() -> None:
    assert SNAPSHOT_SLOT_FIELDS == _REQUIRED_SLOT_ATTRIBUTES
    table_columns = set(RunBindingSnapshot.__table__.c.keys())
    for field_name in SNAPSHOT_SLOT_FIELDS:
        expected_columns = _DB_COLUMNS_FOR_SLOT_FIELDS[field_name]
        assert expected_columns <= table_columns, f"{field_name} missing from run_binding_snapshots"
    assert {"id", "run_id", "created_at"} <= table_columns


def test_base_cell_slot_manifests_cover_every_closed_port() -> None:
    manifests = base_cell_slot_manifests()
    assert set(manifests) == set(BINDING_SNAPSHOT_SLOT_VALUES)


def test_reference_manifest_matches_core_contract_reference_manifest() -> None:
    manifests = base_cell_slot_manifests()
    for port in Port:
        core_manifest = contract_reference_manifest(port)
        ours = manifests[port.value]
        assert ours.manifest_digest == core_manifest.manifest_digest
        assert ours.adapter_identifier == core_manifest.adapter.identifier
        assert ours.adapter_version == core_manifest.adapter.version
        assert ours.adapter_digest == core_manifest.adapter.digest
        assert ours.supported_capabilities == tuple(sorted(core_manifest.supported_capabilities))


def test_base_cell_run_populates_every_slot_field() -> None:
    inputs = _mint_inputs()
    snapshots = build_slot_snapshots(**inputs)
    validate_complete_slot_set(snapshots)
    assert tuple(snapshot.slot for snapshot in snapshots) == BINDING_SNAPSHOT_SLOT_VALUES
    for snapshot in snapshots:
        for attribute in _REQUIRED_SLOT_ATTRIBUTES:
            assert hasattr(snapshot, attribute)
        assert snapshot.contract_version == "1.0"
        assert snapshot.adapter_identifier
        assert snapshot.adapter_version
        assert snapshot.adapter_digest.startswith("sha256:")
        assert snapshot.manifest_digest.startswith("sha256:")
        assert snapshot.resolved_capabilities
        assert isinstance(snapshot.capability_deltas, tuple)
        assert snapshot.model_identity_provenance.provenance_class in {
            "observed",
            "derived",
            "reported",
            "unavailable",
        }
        record = snapshot.to_record()
        assert set(record) >= {
            "slot",
            "contract_version",
            "adapter_identifier",
            "adapter_version",
            "adapter_digest",
            "manifest_digest",
            "resolved_capabilities",
            "capability_deltas",
            "model_identity_provenance_class",
        }
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_requested_class == "builder"
    assert model_slot.model_requested_identity == "planner-model"
    assert model_slot.model_served_identity == "planner-model"
    assert model_slot.model_identity_origin == "node_model_class"
    assert model_slot.model_identity_provenance.provenance_class == "derived"
    assert model_slot.model_identity_provenance.method
    backend_id = str(inputs["model_backend_pins_json"][0]["model_backend_id"])
    assert frozen_model_backends(model_slot)[backend_id]["model_id"] == "planner-model"
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    frozen_profile = frozen_environment_profile(execution_slot)
    assert frozen_profile is not None
    assert frozen_profile.provider_type == "e2b"
    assert frozen_profile.image_ref == "python:3.12-slim"


def test_snapshot_rejects_unknown_slot_and_bad_digests() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    base = snapshots[0]
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(
            slot="not_a_port",
            contract_version=base.contract_version,
            adapter_identifier=base.adapter_identifier,
            adapter_version=base.adapter_version,
            adapter_digest=base.adapter_digest,
            manifest_digest=base.manifest_digest,
            resolved_capabilities=base.resolved_capabilities,
            capability_deltas=base.capability_deltas,
            model_requested_class=base.model_requested_class,
            model_requested_identity=base.model_requested_identity,
            model_served_identity=base.model_served_identity,
            model_identity_origin=base.model_identity_origin,
            model_identity_provenance=base.model_identity_provenance,
            binding_config={},
        )
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(
            slot=base.slot,
            contract_version=base.contract_version,
            adapter_identifier=base.adapter_identifier,
            adapter_version=base.adapter_version,
            adapter_digest="not-a-digest",
            manifest_digest=base.manifest_digest,
            resolved_capabilities=base.resolved_capabilities,
            capability_deltas=base.capability_deltas,
            model_requested_class=base.model_requested_class,
            model_requested_identity=base.model_requested_identity,
            model_served_identity=base.model_served_identity,
            model_identity_origin=base.model_identity_origin,
            model_identity_provenance=base.model_identity_provenance,
            binding_config={},
        )


def test_collapsed_provenance_is_rejected() -> None:
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.DERIVED.value)
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.REPORTED.value, method="not-allowed")
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value)
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.OBSERVED.value, author="not-allowed")


def test_unavailable_provenance_cannot_carry_a_served_identity() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    base = next(snapshot for snapshot in snapshots if snapshot.slot != "model_endpoint")
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(
            slot=base.slot,
            contract_version=base.contract_version,
            adapter_identifier=base.adapter_identifier,
            adapter_version=base.adapter_version,
            adapter_digest=base.adapter_digest,
            manifest_digest=base.manifest_digest,
            resolved_capabilities=base.resolved_capabilities,
            capability_deltas=base.capability_deltas,
            model_requested_class=None,
            model_requested_identity=None,
            model_served_identity="claimed-model",
            model_identity_origin=None,
            model_identity_provenance=base.model_identity_provenance,
            binding_config={},
        )


def test_capability_delta_record_round_trip() -> None:
    delta = CapabilityDeltaRecord(
        port="execution_environment",
        contract_version="1.0",
        adapter_identifier="execution_environment/e2b",
        adapter_version="1",
        capability="log.tail",
        required=False,
        reason="not_declared",
        effect="No live log tail.",
        reference="snapshot:execution_environment",
    )
    assert CapabilityDeltaRecord.from_dict(delta.to_dict()) == delta


def test_complete_slot_set_rejects_missing_and_duplicate_slots() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    with pytest.raises(BindingSnapshotIncompleteError):
        validate_complete_slot_set(snapshots[:-1])
    with pytest.raises(BindingSnapshotIncompleteError):
        validate_complete_slot_set((*snapshots, snapshots[0]))
