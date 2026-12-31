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
    frozen_conformance_agent_entries,
    frozen_environment_profile,
    frozen_model_backends,
    frozen_runner_binding_backends,
    validate_complete_slot_set,
)
from farna.binding_snapshot.schema import MODEL_IDENTITY_PROVENANCE_FIELDS
from farna.core.capability_manifest import Port, contract_reference_manifest
from farna.db.models.environment_profile import PROVIDER_TYPES
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.port_contracts import port_contract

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
                "_model_requested_class": "builder",
                "_model_served_identity": "planner-model",
                "_model_served_origin": "gateway_served_class",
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
        if snapshot.slot in {"model_endpoint", "execution_environment"}:
            assert snapshot.resolved_capabilities
        elif snapshot.slot in {"policy_decision", "policy_enforcement"}:
            assert snapshot.resolved_capabilities
            assert snapshot.adapter_identifier == "farna-control-floor"
            assert snapshot.binding_config["policy_bundle"]["read_only"] is True
            assert len(snapshot.binding_config["policy_bundle"]["digest"]) == 64
        else:
            assert not snapshot.resolved_capabilities
            assert snapshot.adapter_identifier == f"unbound:{snapshot.slot}"
            assert {delta.capability for delta in snapshot.capability_deltas} == port_contract(Port(snapshot.slot)).capabilities
            assert all(delta.reason == "unbound" for delta in snapshot.capability_deltas)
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
    assert model_slot.model_served_identities == ("planner-model",)
    assert model_slot.model_identity_origins == (
        "gateway_served_class",
        "graph_resolved_model",
        "model_backend_pin",
        "node_model_class",
    )
    assert model_slot.model_identity_provenance["model_requested_classes"].provenance_class == "derived"
    assert model_slot.model_identity_provenance["model_requested_classes"].method
    assert model_slot.model_identity_provenance["model_requested_identities"].provenance_class == "derived"
    assert model_slot.model_identity_provenance["model_requested_identities"].method != "binding_snapshot.mint_model_endpoint"
    assert model_slot.model_identity_provenance["model_identity_origins"].provenance_class == "derived"
    served_provenance = model_slot.model_identity_provenance["model_served_identities"]
    assert served_provenance.provenance_class == "derived"
    assert served_provenance.method == "run_snapshot.node_model_served_identity_resolution"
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
    assert execution_slot.adapter_identifier == "e2b"
    assert execution_slot.resolved_capabilities == (
        "isolation.enforce",
        "log.tail",
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.file.write",
        "workspace.teardown",
    )
    execution_deltas = {delta.capability: delta for delta in execution_slot.capability_deltas}
    assert set(execution_deltas) == {"egress.mediate"}
    assert all(not delta.required for delta in execution_deltas.values())


def test_concrete_execution_capabilities_use_adapter_interface_not_profile_environment_caps() -> None:
    inputs = _mint_inputs()
    inputs["environment_profile"].capabilities_json = ["git", "docker", "network:github.com"]
    snapshots = build_slot_snapshots(**inputs)
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    assert execution_slot.resolved_capabilities == (
        "isolation.enforce",
        "log.tail",
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.file.write",
        "workspace.teardown",
    )
    assert "docker" not in execution_slot.resolved_capabilities
    assert "git" not in execution_slot.resolved_capabilities
    assert {delta.capability for delta in execution_slot.capability_deltas} == {"egress.mediate"}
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
    assert model_slot.model_identity_origins == ("extra_model_backend_id", "graph_resolved_model")


def test_extra_model_backend_only_identity_origin_is_not_labeled_graph_resolved() -> None:
    override_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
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
    assert model_slot.model_requested_identities == ("override-model",)
    assert model_slot.model_identity_origins == ("extra_model_backend_id",)


def test_pin_model_identity_survives_missing_backend_lookup() -> None:
    backend_id = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[{"agent_id": str(uuid.uuid4()), "model_backend_id": backend_id, "model_id": "pinned-model"}],
        model_backend_lookup={},
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_requested_identities == ("pinned-model",)
    assert model_slot.model_identity_origins == ("model_backend_pin",)


def test_graph_resolved_model_identity_origin_is_recorded_without_node_origin() -> None:
    graph_backend = str(uuid.uuid4())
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
        },
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_requested_identities == ("graph-model",)
    assert model_slot.model_identity_origins == ("graph_resolved_model",)


def test_multiple_model_classes_and_identities_are_not_collapsed() -> None:
    backend_a = str(uuid.uuid4())
    backend_b = str(uuid.uuid4())
    graph_json = {
        "nodes": [
            {
                "id": "n1",
                "model_class": "builder",
                "model_backend_id": backend_a,
                "_model_origin": "node_model_class",
                "_model_served_identity": "model-a",
                "_model_served_origin": "gateway_served_class",
            },
            {
                "id": "n2",
                "model_class": "reviewer",
                "model_backend_id": backend_b,
                "_model_origin": "model_backend_pin",
                "_model_served_identity": "model-b",
                "_model_served_origin": "gateway_served_class",
            },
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
    assert model_slot.model_served_identities == ("model-a", "model-b")
    assert model_slot.model_identity_origins == (
        "gateway_served_class",
        "graph_resolved_model",
        "model_backend_pin",
        "node_model_class",
    )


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
    inputs = _mint_inputs()
    node = inputs["graph_json"]["nodes"][0]
    node.pop("model_class")
    node.pop("_model_requested_class")
    node.pop("_model_served_identity")
    node.pop("_model_served_origin")
    snapshots = build_slot_snapshots(**inputs)
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.model_identity_provenance["model_served_identities"].provenance_class == "unavailable"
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
    assert CapabilityDeltaRecord.model_validate(delta.model_dump(mode="json")) == delta


@pytest.mark.parametrize("field", ["contract_version", "adapter_identifier", "adapter_version", "capability", "reason", "effect", "reference"])
def test_capability_delta_rejects_empty_named_fields(field: str) -> None:
    delta = {
        "port": "execution_environment",
        "contract_version": "1.0",
        "adapter_identifier": "execution_environment/e2b",
        "adapter_version": "1",
        "capability": "log.tail",
        "required": False,
        "reason": "not_declared",
        "effect": "No live log tail.",
        "reference": "snapshot:execution_environment",
    }
    delta[field] = " "
    with pytest.raises(ValueError, match="non-empty named values"):
        CapabilityDeltaRecord.model_validate(delta)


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


@pytest.mark.parametrize(
    ("provider_type", "adapter_identifier", "expected_capabilities", "expected_deltas"),
    [
        (
            "runner_docker",
            "runner_docker",
            (
                "workspace.create",
                "workspace.exec",
                "workspace.file.read",
                "workspace.file.write",
                "workspace.teardown",
            ),
            {"egress.mediate", "isolation.enforce", "log.tail"},
        ),
        (
            "local",
            "local",
            (
                "isolation.enforce",
                "log.tail",
                "workspace.create",
                "workspace.exec",
                "workspace.file.read",
                "workspace.file.write",
                "workspace.teardown",
            ),
            {"egress.mediate"},
        ),
    ],
)
def test_execution_environment_capabilities_follow_concrete_provider_class(
    provider_type: str,
    adapter_identifier: str,
    expected_capabilities: tuple[str, ...],
    expected_deltas: set[str],
) -> None:
    inputs = _mint_inputs()
    inputs["environment_profile"].provider_type = provider_type
    snapshots = build_slot_snapshots(**inputs)
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    assert execution_slot.adapter_identifier == adapter_identifier
    assert execution_slot.resolved_capabilities == expected_capabilities
    assert {delta.capability for delta in execution_slot.capability_deltas} == expected_deltas


def test_execution_environment_slot_pins_identity_digest_contract_capabilities_and_degrades() -> None:
    from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

    inputs = _mint_inputs()
    inputs["environment_profile"].provider_type = "e2b"
    slot = next(snapshot for snapshot in build_slot_snapshots(**inputs) if snapshot.slot == "execution_environment")
    assert slot.slot == "execution_environment"
    assert slot.contract_version == "1.0"
    assert slot.adapter_identifier == "e2b"
    assert slot.adapter_version
    assert slot.adapter_digest.startswith("sha256:")
    assert slot.manifest_digest.startswith("sha256:")
    assert set(slot.resolved_capabilities) >= EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
    assert "log.tail" in slot.resolved_capabilities
    assert slot.capability_deltas
    for delta in slot.capability_deltas:
        assert delta.port == Port.EXECUTION_ENVIRONMENT
        assert delta.contract_version == slot.contract_version
        assert delta.adapter_identifier == slot.adapter_identifier
        assert delta.adapter_version == slot.adapter_version
        assert delta.reason
        assert delta.effect
        assert delta.reference
    assert {delta.capability for delta in slot.capability_deltas} == {"egress.mediate"}

    docker_inputs = _mint_inputs()
    docker_inputs["environment_profile"].provider_type = "runner_docker"
    docker_slot = next(snapshot for snapshot in build_slot_snapshots(**docker_inputs) if snapshot.slot == "execution_environment")
    assert docker_slot.adapter_identifier == "runner_docker"
    docker_degrades = {delta.capability: delta for delta in docker_slot.capability_deltas}
    assert set(docker_degrades) == {"egress.mediate", "isolation.enforce", "log.tail"}
    assert docker_degrades["log.tail"].required is False
    assert docker_degrades["log.tail"].reason == "not_declared"


def test_unresolved_execution_environment_provider_records_unbound_state() -> None:
    inputs = _mint_inputs()
    inputs["environment_profile"].provider_type = "not-a-real-provider"
    snapshots = build_slot_snapshots(**inputs)
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    assert execution_slot.adapter_identifier == "unbound:execution_environment"
    assert not execution_slot.resolved_capabilities
    assert {delta.capability for delta in execution_slot.capability_deltas} == port_contract(Port.EXECUTION_ENVIRONMENT).capabilities
    assert frozen_environment_profile(execution_slot).provider_type == "not-a-real-provider"


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_model_endpoint_capabilities_include_structured_when_adapter_declares_it(provider: str) -> None:
    inputs = _mint_inputs()
    backend_id = inputs["model_backend_pins_json"][0]["model_backend_id"]
    inputs["model_backend_lookup"][backend_id]["provider"] = provider
    snapshots = build_slot_snapshots(**inputs)
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert "completion.structured" in model_slot.resolved_capabilities
    assert "completion.structured" not in {delta.capability for delta in model_slot.capability_deltas}


def test_model_endpoint_capabilities_intersect_mixed_bound_providers() -> None:
    requested_backend = str(uuid.uuid4())
    fallback_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": requested_backend}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
            requested_backend: {
                "provider": "openai",
                "model_id": "requested-model",
                "default_params": {},
                "fallback_backend_ids": [fallback_backend],
            },
            fallback_backend: {
                "provider": "custom",
                "model_id": "fallback-model",
                "default_params": {},
                "fallback_backend_ids": None,
            },
        },
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model_slot.resolved_capabilities == ("completion.invoke", "completion.stream", "health.probe")
    assert "completion.structured" in {delta.capability for delta in model_slot.capability_deltas}


def test_default_run_pins_default_execution_adapter_and_records_honest_unbound_slots() -> None:
    from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

    snapshots = build_slot_snapshots()
    execution = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    assert execution.adapter_identifier == "e2b"
    assert set(execution.resolved_capabilities) >= EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
    for snapshot in snapshots:
        if snapshot.slot in {"policy_decision", "policy_enforcement"}:
            assert snapshot.adapter_identifier == "farna-control-floor"
            assert snapshot.binding_config["policy_bundle"]["read_only"] is True
            continue
        if snapshot.slot == "execution_environment":
            continue
        assert snapshot.adapter_identifier == f"unbound:{snapshot.slot}"
        assert not snapshot.resolved_capabilities
        assert {delta.capability for delta in snapshot.capability_deltas} == port_contract(Port(snapshot.slot)).capabilities
        assert all(delta.reason == "unbound" for delta in snapshot.capability_deltas)


def test_frozen_runner_binding_helpers_read_only_execution_slot() -> None:
    from farna.binding_snapshot import frozen_conformance_agent_entries, frozen_runner_binding_backends

    agent_id = str(uuid.uuid4())
    backend_id = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        conformance_agents=(
            {
                "agent_id": agent_id,
                "present": True,
                "name": "Bound Agent",
                "runner_bindings": [
                    {
                        "target_env_var": "OPENCODE_API_KEY",
                        "source_field": "api_key",
                        "model_backend_id": backend_id,
                    }
                ],
            },
        ),
        runner_binding_backends=(
            {
                "model_backend_id": backend_id,
                "name": "bound-backend",
                "provider": "openai",
                "model_id": "bound-model",
                "default_params": {},
                "fallback_backend_ids": [],
            },
        ),
    )
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    agents = frozen_conformance_agent_entries(execution_slot)
    assert agents[agent_id]["runner_bindings"][0]["model_backend_id"] == backend_id
    backends = frozen_runner_binding_backends(execution_slot)
    assert backends[backend_id]["model_id"] == "bound-model"
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert not frozen_conformance_agent_entries(None)
    assert not frozen_runner_binding_backends(None)
    assert not frozen_conformance_agent_entries(model_slot)
    assert not frozen_runner_binding_backends(model_slot)


def test_frozen_slot_helpers_tolerate_malformed_binding_config() -> None:
    snapshots = build_slot_snapshots()
    execution_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "execution_environment")
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert frozen_environment_profile(None) is None
    assert frozen_environment_profile(model_slot) is None
    malformed_execution = SlotBindingSnapshot(
        **_snapshot_kwargs(
            execution_slot,
            binding_config={
                "environment_profile": "not-a-mapping",
                "conformance_agents": "not-a-list",
                "runner_binding_backends": "not-a-list",
            },
        )
    )
    assert frozen_environment_profile(malformed_execution) is None
    assert not frozen_conformance_agent_entries(malformed_execution)
    assert not frozen_runner_binding_backends(malformed_execution)
    mixed_execution = SlotBindingSnapshot(
        **_snapshot_kwargs(
            execution_slot,
            binding_config={
                "conformance_agents": ["not-a-mapping", {"agent_id": None}, {"agent_id": "a", "name": "A"}],
                "runner_binding_backends": ["not-a-mapping", {"model_backend_id": None}, {"model_backend_id": " b ", "name": "B"}],
            },
        )
    )
    assert set(frozen_conformance_agent_entries(mixed_execution)) == {"a"}
    assert set(frozen_runner_binding_backends(mixed_execution)) == {"b"}
    malformed_model = SlotBindingSnapshot(**_snapshot_kwargs(model_slot, binding_config={"model_backends": "not-a-list"}))
    assert not frozen_model_backends(malformed_model)
    mixed_model = SlotBindingSnapshot(
        **_snapshot_kwargs(
            model_slot,
            binding_config={"model_backends": ["not-a-mapping", {"model_backend_id": None}, {"model_backend_id": " m "}]},
        )
    )
    assert set(frozen_model_backends(mixed_model)) == {"m"}


def test_execution_environment_capability_helpers_handle_missing_provider() -> None:
    from unittest.mock import patch

    from farna.execution_environment_capabilities import (
        declared_optional_capabilities_for_provider_class,
        execution_environment_capabilities_for_provider_class,
        execution_environment_capabilities_for_provider_type,
        provider_identity_for_class,
        runtime_provider_class_for_type,
    )

    assert runtime_provider_class_for_type(None) is None
    assert provider_identity_for_class(None, fallback="none") == "none"

    class _AnonymousProvider:
        pass

    assert provider_identity_for_class(_AnonymousProvider, fallback="x") == "_AnonymousProvider"
    assert not declared_optional_capabilities_for_provider_class(None)
    assert not execution_environment_capabilities_for_provider_class(None)
    assert "log.tail" in execution_environment_capabilities_for_provider_type("e2b")
    with patch("farna.execution_environment_capabilities.importlib.import_module", side_effect=ImportError("missing")):
        assert runtime_provider_class_for_type("e2b") is None
    with patch("farna.execution_environment_capabilities.importlib.import_module") as import_module:
        import_module.return_value = SimpleNamespace(E2BRuntimeProvider="not-a-class")
        assert runtime_provider_class_for_type("e2b") is None
    with patch("farna.execution_environment_capabilities.importlib.import_module") as import_module:
        import_module.return_value = SimpleNamespace(E2BRuntimeProvider=SimpleNamespace(provider_id="x"))
        assert runtime_provider_class_for_type("e2b") is None


@pytest.mark.parametrize("provider_type", sorted(PROVIDER_TYPES))
def test_execution_environment_capabilities_parity_across_provider_types(provider_type: str) -> None:
    from farna.core.runtime_provider import RuntimeProvider
    from farna.core.runtime_provider import runtime_provider_class_for_type as core_provider_class_for_type
    from farna.core.runtime_provider.execution_environment_capabilities import (
        build_execution_environment_manifest,
    )
    from farna.execution_environment_capabilities import (
        EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
        declared_optional_capabilities_for_provider_class,
        execution_environment_capabilities_for_provider_class,
        execution_environment_capabilities_for_provider_type,
        runtime_provider_class_for_type,
    )

    provider_cls = runtime_provider_class_for_type(provider_type)
    assert provider_cls is not None
    assert issubclass(provider_cls, RuntimeProvider)
    assert provider_type in {provider_cls.provider_id, *provider_cls.provider_aliases}
    assert provider_cls is core_provider_class_for_type(provider_type)
    manifest = build_execution_environment_manifest(
        object.__new__(provider_cls),
        adapter_identity=provider_type,
    )
    assert manifest.required_capabilities == tuple(sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES))
    assert manifest.optional_capabilities == declared_optional_capabilities_for_provider_class(provider_cls)
    expected = frozenset(execution_environment_capabilities_for_provider_class(provider_cls))
    assert manifest.supported_capabilities == expected
    assert manifest.supported_capabilities == frozenset(execution_environment_capabilities_for_provider_type(provider_type))
    assert set(manifest.required_capabilities) <= set(manifest.supported_capabilities)


def test_policy_slots_pin_the_bundle_identity_and_digest() -> None:
    from farna.policy_bundle_pin import PolicyBundlePin

    pin = PolicyBundlePin(bundle_id="pinned-floor", version="2026.12.7", digest="a" * 64)
    snapshots = build_slot_snapshots(policy_bundle_pin=pin)
    for slot in ("policy_decision", "policy_enforcement"):
        snapshot = next(item for item in snapshots if item.slot == slot)
        assert snapshot.adapter_identifier == pin.bundle_id
        assert snapshot.adapter_version == pin.version
        assert snapshot.adapter_digest == f"sha256:{pin.digest}"
        assert snapshot.binding_config["policy_bundle"] == pin.to_dict()
        assert snapshot.binding_config["read_only"] is True
        assert not snapshot.capability_deltas
