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
from farna.binding_snapshot.schema import MODEL_IDENTITY_PROVENANCE_FIELDS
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
    "model_requested_classes",
    "model_requested_identities",
    "model_served_identities",
    "model_identity_origins",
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
    "model_requested_classes": {"model_requested_classes"},
    "model_requested_identities": {"model_requested_identities"},
    "model_served_identities": {"model_served_identities"},
    "model_identity_origins": {"model_identity_origins"},
    "model_identity_provenance": {"model_identity_provenance"},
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


def _snapshot_kwargs(base: SlotBindingSnapshot, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "slot": base.slot,
        "contract_version": base.contract_version,
        "adapter_identifier": base.adapter_identifier,
        "adapter_version": base.adapter_version,
        "adapter_digest": base.adapter_digest,
        "manifest_digest": base.manifest_digest,
        "resolved_capabilities": base.resolved_capabilities,
        "capability_deltas": base.capability_deltas,
        "model_requested_classes": base.model_requested_classes,
        "model_requested_identities": base.model_requested_identities,
        "model_served_identities": base.model_served_identities,
        "model_identity_origins": base.model_identity_origins,
        "model_identity_provenance": base.model_identity_provenance,
        "binding_config": {},
    }
    values.update(overrides)
    return values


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
        assert set(snapshot.model_identity_provenance) == set(MODEL_IDENTITY_PROVENANCE_FIELDS)
        for provenance in snapshot.model_identity_provenance.values():
            assert provenance.provenance_class in {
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
            "model_requested_classes",
            "model_requested_identities",
            "model_served_identities",
            "model_identity_origins",
            "model_identity_provenance",
        }
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_requested_classes == ("builder",)
    assert model_slot.model_requested_identities == ("planner-model",)
    assert not model_slot.model_served_identities
    assert model_slot.model_identity_origins == ("node_model_class",)
    assert model_slot.model_identity_provenance["model_requested_classes"].provenance_class == "derived"
    assert model_slot.model_identity_provenance["model_requested_classes"].method
    assert model_slot.model_identity_provenance["model_requested_identities"].provenance_class == "derived"
    assert model_slot.model_identity_provenance["model_requested_identities"].method != "binding_snapshot.mint_model_endpoint"
    assert model_slot.model_identity_provenance["model_identity_origins"].provenance_class == "derived"
    served_provenance = model_slot.model_identity_provenance["model_served_identities"]
    assert served_provenance.provenance_class == "unavailable"
    assert served_provenance.reason
    assert "observed" in served_provenance.reason
    backend_id = str(inputs["model_backend_pins_json"][0]["model_backend_id"])
    assert frozen_model_backends(model_slot)[backend_id]["model_id"] == "planner-model"
    assert model_slot.resolved_capabilities == ("completion.invoke", "completion.stream", "health.probe")
    model_delta_caps = {delta.capability for delta in model_slot.capability_deltas}
    assert model_delta_caps == {"completion.structured", "embeddings.create", "model.list", "usage.report"}
    assert all(not delta.required for delta in model_slot.capability_deltas)
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    frozen_profile = frozen_environment_profile(execution_slot)
    assert frozen_profile is not None
    assert frozen_profile.provider_type == "e2b"
    assert frozen_profile.image_ref == "python:3.12-slim"
    execution_baseline = (
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.file.write",
        "workspace.teardown",
    )
    assert execution_slot.resolved_capabilities == execution_baseline
    execution_deltas = {delta.capability: delta for delta in execution_slot.capability_deltas}
    assert set(execution_deltas) == {
        "egress.mediate",
        "isolation.enforce",
        "log.tail",
    }
    assert all(not delta.required for delta in execution_deltas.values())


def test_concrete_execution_capabilities_use_adapter_interface_not_profile_environment_caps() -> None:
    inputs = _mint_inputs()
    inputs["environment_profile"].capabilities_json = ["git", "docker", "network:github.com"]
    snapshots = build_slot_snapshots(**inputs)
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    assert execution_slot.resolved_capabilities == (
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.file.write",
        "workspace.teardown",
    )
    assert "docker" not in execution_slot.resolved_capabilities
    assert "git" not in execution_slot.resolved_capabilities
    assert {delta.capability for delta in execution_slot.capability_deltas} == {
        "egress.mediate",
        "isolation.enforce",
        "log.tail",
    }
    assert inputs["environment_profile"].capabilities_json
    assert execution_slot.binding_config["environment_profile"]["capabilities_json"] == ["git", "docker", "network:github.com"]


def test_frozen_model_backends_include_fallback_backend_entries() -> None:
    requested_backend = str(uuid.uuid4())
    fallback_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": requested_backend}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
            requested_backend: {
                "provider": "custom",
                "model_id": "requested-model",
                "default_params": {},
                "fallback_backend_ids": [fallback_backend],
            },
            fallback_backend: {
                "provider": "openai",
                "model_id": "fallback-model",
                "default_params": {},
                "fallback_backend_ids": None,
            },
        },
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    frozen = frozen_model_backends(model_slot)
    assert set(frozen) == {requested_backend, fallback_backend}
    assert frozen[fallback_backend]["provider"] == "openai"
    assert frozen[fallback_backend]["model_id"] == "fallback-model"
    assert model_slot.model_requested_identities == ("requested-model",)


def test_variant_override_model_backend_is_captured_in_snapshot_without_collapsing_identities() -> None:
    graph_backend = str(uuid.uuid4())
    override_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": graph_backend}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
            graph_backend: {
                "provider": "custom",
                "model_id": "graph-model",
                "default_params": {},
                "fallback_backend_ids": None,
            },
            override_backend: {
                "provider": "openai",
                "model_id": "override-model",
                "default_params": {},
                "fallback_backend_ids": None,
            },
        },
        extra_model_backend_ids=(override_backend,),
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert set(frozen_model_backends(model_slot)) == {graph_backend, override_backend}
    assert model_slot.model_requested_identities == ("graph-model", "override-model")


def test_multiple_model_classes_and_identities_are_not_collapsed() -> None:
    backend_a = str(uuid.uuid4())
    backend_b = str(uuid.uuid4())
    graph_json = {
        "nodes": [
            {"id": "n1", "model_class": "builder", "model_backend_id": backend_a, "_model_origin": "node_model_class"},
            {"id": "n2", "model_class": "reviewer", "model_backend_id": backend_b, "_model_origin": "model_backend_pin"},
        ],
        "edges": [],
    }
    pins = [
        {"agent_id": str(uuid.uuid4()), "model_backend_id": backend_a, "model_id": "model-a"},
        {"agent_id": str(uuid.uuid4()), "model_backend_id": backend_b, "model_id": "model-b"},
    ]
    lookup = {
        backend_a: {"provider": "custom", "model_id": "model-a", "default_params": {}, "fallback_backend_ids": None},
        backend_b: {"provider": "openai", "model_id": "model-b", "default_params": {}, "fallback_backend_ids": None},
    }
    snapshots = build_slot_snapshots(
        graph_json=graph_json,
        model_backend_pins_json=pins,
        model_backend_lookup=lookup,
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_requested_classes == ("builder", "reviewer")
    assert model_slot.model_requested_identities == ("model-a", "model-b")
    assert model_slot.model_identity_origins == ("model_backend_pin", "node_model_class")
    assert not model_slot.model_served_identities


def test_snapshot_rejects_unknown_slot_and_bad_digests() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    base = snapshots[0]
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(**_snapshot_kwargs(base, slot="not_a_port"))
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(**_snapshot_kwargs(base, adapter_digest="not-a-digest"))


def test_collapsed_provenance_is_rejected() -> None:
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.DERIVED.value)
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.REPORTED.value, method="not-allowed")
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.UNAVAILABLE.value)
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.OBSERVED.value, author="not-allowed")


def test_identity_provenance_must_be_per_field() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    base = snapshots[0]
    partial = {"model_served_identities": base.model_identity_provenance["model_served_identities"]}
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(**_snapshot_kwargs(base, model_identity_provenance=partial))


def test_unavailable_served_identity_cannot_carry_a_served_value() -> None:
    snapshots = build_slot_snapshots(**_mint_inputs())
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    with pytest.raises(BindingSnapshotValidationError):
        SlotBindingSnapshot(**_snapshot_kwargs(model_slot, model_served_identities=("claimed-model",)))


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


def test_unresolved_model_backend_pin_is_not_frozen_as_resolved() -> None:
    missing_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": missing_backend}], "edges": []},
        model_backend_pins_json=[{"node_id": "n1", "model_backend_id": missing_backend, "model_id": "ghost-model"}],
        model_backend_lookup={},
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert not frozen_model_backends(model_slot)
    assert model_slot.model_requested_identities == ("ghost-model",)
