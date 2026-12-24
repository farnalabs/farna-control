"""Edge-path coverage for the binding snapshot schema, builder, runtime and mint helpers."""

from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from farna.binding_slots import BINDING_SNAPSHOT_SCHEMA_VERSION
from farna.binding_snapshot import (
    BindingSnapshotIncompleteError,
    BindingSnapshotValidationError,
    FrozenEnvironmentProfile,
    SlotBindingSnapshot,
    SnapshotProvenance,
    SnapshotProvenanceClass,
    adapter_digest,
    build_slot_snapshots,
    clear_run_binding_snapshot,
    frozen_model_backends,
    get_run_binding_snapshot,
    get_run_binding_snapshot_run_id,
    set_run_binding_snapshot,
    slot_snapshot,
    snapshot_by_slot,
    validate_complete_slot_set,
)
from farna.binding_snapshot.mint import (
    _backend_id_candidates,
    _collect_model_backend_ids,
    _graph_connector_instance_uuids,
    _graph_node_uuids,
    _load_check_model_backend_ids,
    _load_conformance_agent_surfaces,
    _load_conformance_connector_surfaces,
    _load_environment_profile,
    _load_model_backend_lookup,
    _load_runner_binding_backend_surfaces,
    _select_run_slot_rows,
    _variant_model_backend_ids,
)


class _Result:
    def __init__(self, rows: Any) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._rows


class _FakeSession:
    def __init__(self, rows: Any) -> None:
        self._rows = rows

    async def execute(self, statement: Any) -> _Result:
        del statement
        return _Result(self._rows)


class _SequencedFakeSession:
    def __init__(self, results: list[_Result]) -> None:
        self._results = list(results)

    async def execute(self, statement: Any) -> _Result:
        del statement
        return self._results.pop(0)


def _slot(slot_name: str) -> SlotBindingSnapshot:
    return next(snapshot for snapshot in build_slot_snapshots() if snapshot.slot == slot_name)


def test_runtime_context_helpers_cover_unbound_bound_and_cleared_states() -> None:
    clear_run_binding_snapshot()
    run_id = uuid.uuid4()
    assert get_run_binding_snapshot() is None
    assert get_run_binding_snapshot_run_id() is None
    assert slot_snapshot("execution_environment") is None
    assert not snapshot_by_slot(None)
    snapshots = build_slot_snapshots()
    try:
        set_run_binding_snapshot(None, run_id=run_id)
        assert get_run_binding_snapshot() is None
        assert get_run_binding_snapshot_run_id() is None
        set_run_binding_snapshot(snapshots, run_id=run_id)
        assert get_run_binding_snapshot() == snapshots
        assert get_run_binding_snapshot_run_id() == run_id
        execution = slot_snapshot("execution_environment")
        assert execution is not None
        assert execution.slot == "execution_environment"
        assert slot_snapshot("missing_slot") is None
        indexed = snapshot_by_slot(snapshots)
        assert indexed["model_endpoint"].slot == "model_endpoint"
    finally:
        clear_run_binding_snapshot()
    assert get_run_binding_snapshot() is None
    assert get_run_binding_snapshot_run_id() is None


def test_snapshot_provenance_validates_class_and_field_contracts() -> None:
    with pytest.raises(BindingSnapshotValidationError) as excinfo:
        SnapshotProvenance(provenance_class="invented")
    assert "Unknown snapshot provenance class" in str(excinfo.value)
    observed = SnapshotProvenance(provenance_class=SnapshotProvenanceClass.OBSERVED.value)
    assert observed.to_dict() == {"provenance_class": "observed"}
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.OBSERVED.value, reason="not-allowed")
    reported = SnapshotProvenance(provenance_class=SnapshotProvenanceClass.REPORTED.value, author="agent")
    assert reported.author == "agent"
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.REPORTED.value, author="agent", method="not-allowed")
    with pytest.raises(BindingSnapshotValidationError):
        SnapshotProvenance(provenance_class=SnapshotProvenanceClass.REPORTED.value, author="agent", reason="not-allowed")


def test_snapshot_provenance_from_dict_rejects_non_mapping_payload() -> None:
    bad_payload = cast(Any, ["not", "a", "mapping"])
    with pytest.raises(BindingSnapshotValidationError) as excinfo:
        SnapshotProvenance.from_dict(bad_payload)
    assert "must be a mapping" in str(excinfo.value)


def test_slot_binding_snapshot_rejects_invalid_scalar_and_capability_shapes() -> None:
    base = _slot("execution_environment")
    with pytest.raises(BindingSnapshotValidationError):
        replace(base, binding_config=cast(Any, ["not", "a", "mapping"]))
    with pytest.raises(BindingSnapshotValidationError) as scalar_error:
        replace(base, contract_version="   ")
    assert "contract_version" in str(scalar_error.value)
    with pytest.raises(BindingSnapshotValidationError):
        replace(base, resolved_capabilities=cast(Any, ["workspace.exec"]))
    with pytest.raises(BindingSnapshotValidationError):
        replace(base, resolved_capabilities=(" ",))
    with pytest.raises(BindingSnapshotValidationError):
        replace(base, resolved_capabilities=("workspace.exec", "workspace.exec"))
    with pytest.raises(BindingSnapshotValidationError):
        replace(base, capability_deltas=cast(Any, []))


def test_slot_binding_snapshot_rejects_invalid_provenance_and_identity_shapes() -> None:
    model = _slot("model_endpoint")
    execution = _slot("execution_environment")
    with pytest.raises(BindingSnapshotValidationError) as provenance_error:
        replace(execution, model_identity_provenance=cast(Any, ["not", "a", "mapping"]))
    assert "per-field provenance mapping" in str(provenance_error.value)
    bad_provenance_value = dict(execution.model_identity_provenance)
    bad_provenance_value["model_requested_classes"] = cast(Any, {"provenance_class": "unavailable"})
    with pytest.raises(BindingSnapshotValidationError):
        replace(execution, model_identity_provenance=bad_provenance_value)
    with pytest.raises(BindingSnapshotValidationError):
        replace(model, model_requested_classes=cast(Any, ["builder"]))
    with pytest.raises(BindingSnapshotValidationError):
        replace(model, model_requested_classes=(" ",))
    with pytest.raises(BindingSnapshotValidationError):
        replace(model, model_requested_classes=("builder", "builder"))
    derived_provenance = dict(model.model_identity_provenance)
    derived_provenance["model_requested_classes"] = SnapshotProvenance(
        provenance_class=SnapshotProvenanceClass.DERIVED.value,
        method="derived-method",
    )
    with pytest.raises(BindingSnapshotValidationError):
        replace(model, model_identity_provenance=derived_provenance)


def test_non_model_slot_cannot_carry_model_identity_values() -> None:
    execution = _slot("execution_environment")
    provenance = dict(execution.model_identity_provenance)
    provenance["model_requested_classes"] = SnapshotProvenance(
        provenance_class=SnapshotProvenanceClass.DERIVED.value,
        method="derived-method",
    )
    with pytest.raises(BindingSnapshotValidationError) as excinfo:
        replace(
            execution,
            model_requested_classes=("builder",),
            model_identity_provenance=provenance,
        )
    assert "Only the model_endpoint slot snapshots" in str(excinfo.value)


def test_schema_version_property_and_unknown_extra_slot_rejection() -> None:
    snapshots = build_slot_snapshots()
    assert snapshots[0].schema_version == BINDING_SNAPSHOT_SCHEMA_VERSION
    ghost = cast(Any, SimpleNamespace(slot="ghost_slot"))
    with pytest.raises(BindingSnapshotIncompleteError) as excinfo:
        validate_complete_slot_set((*snapshots, ghost))
    assert "unknown slots" in str(excinfo.value)


def test_from_record_coerces_non_sequence_identity_fields_to_empty_tuples() -> None:
    model = _slot("model_endpoint")
    record = model.to_record()
    row = SimpleNamespace(
        slot=record["slot"],
        contract_version=record["contract_version"],
        adapter_identifier=record["adapter_identifier"],
        adapter_version=record["adapter_version"],
        adapter_digest=record["adapter_digest"],
        manifest_digest=record["manifest_digest"],
        resolved_capabilities=record["resolved_capabilities"],
        capability_deltas=[],
        model_requested_classes=None,
        model_requested_identities="not-a-list",
        model_served_identities=None,
        model_identity_origins=None,
        model_identity_provenance=record["model_identity_provenance"],
        binding_config=record["binding_config"],
    )
    rebuilt = SlotBindingSnapshot.from_record(row)
    assert not rebuilt.model_requested_classes
    assert not rebuilt.model_requested_identities
    assert not rebuilt.model_served_identities
    assert not rebuilt.model_identity_origins


def test_adapter_digest_is_deterministic_and_version_sensitive() -> None:
    first = adapter_digest("adapter-id", "1")
    second = adapter_digest("adapter-id", "1")
    third = adapter_digest("adapter-id", "2")
    assert first.startswith("sha256:")
    assert first == second
    assert first != third


def test_build_ignores_malformed_graph_nodes_and_extra_backend_ids() -> None:
    not_list = build_slot_snapshots(graph_json={"nodes": "not-a-list"})
    not_list_model = next(snapshot for snapshot in not_list if snapshot.slot == "model_endpoint")
    assert not not_list_model.model_requested_classes
    assert not not_list_model.model_requested_identities
    malformed_nodes = {
        "nodes": [
            "not-a-node",
            {
                "id": "node-1",
                "model_class": " ",
                "_model_origin": " ",
                "_resolved_model": " ",
                "model_backend_id": "",
            },
        ]
    }
    built = build_slot_snapshots(
        graph_json=malformed_nodes,
        extra_model_backend_ids=cast(Any, ("   ", 123)),
    )
    model = next(snapshot for snapshot in built if snapshot.slot == "model_endpoint")
    assert not model.model_requested_classes
    assert not model.model_requested_identities
    assert not model.model_identity_origins


def test_build_handles_malformed_pins_and_preserves_valid_pin_identity() -> None:
    backend_id = str(uuid.uuid4())
    pins = [
        "not-a-pin",
        {"agent_id": "missing-backend"},
        {"model_backend_id": backend_id, "model_id": "pinned-model"},
        {"model_backend_id": backend_id, "model_id": "   "},
    ]
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1"}], "edges": []},
        model_backend_pins_json=pins,
        model_backend_lookup={},
    )
    model = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert model.model_requested_identities == ("pinned-model",)
    assert model.model_identity_origins == ("model_backend_pin",)


def test_build_continues_for_unresolved_requested_backend_without_pin() -> None:
    missing_backend = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": missing_backend}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={},
    )
    model = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    assert not model.model_requested_identities
    assert model.model_identity_provenance["model_requested_identities"].provenance_class == "unavailable"


def test_build_accepts_resolved_backend_without_default_params() -> None:
    backend_id = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
            backend_id: {
                "provider": "custom",
                "model_id": "resolved-model",
                "fallback_backend_ids": None,
            }
        },
    )
    model = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    frozen = frozen_model_backends(model)
    assert frozen[backend_id]["model_id"] == "resolved-model"
    assert "default_params" not in frozen[backend_id]


def test_build_skips_self_referential_fallback_chain_entry() -> None:
    backend_id = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={
            backend_id: {
                "provider": "custom",
                "model_id": "resolved-model",
                "default_params": {},
                "fallback_backend_ids": [backend_id],
            }
        },
    )
    model = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    frozen = frozen_model_backends(model)
    assert set(frozen) == {backend_id}
    assert frozen[backend_id]["fallback_backend_ids"] == [backend_id]


def test_frozen_model_backends_rejects_none_and_non_model_slots() -> None:
    execution = _slot("execution_environment")
    assert not frozen_model_backends(None)
    assert not frozen_model_backends(execution)


def test_frozen_environment_profile_provider_hint_and_optional_int_edges() -> None:
    from_profile_hint = FrozenEnvironmentProfile.from_profile(SimpleNamespace(provider_hint="  profile-hint  "))
    assert from_profile_hint.provider_hint == "profile-hint"
    from_config_hint = FrozenEnvironmentProfile.from_profile(SimpleNamespace(config_json={"provider_hint": "  config-hint  "}))
    assert from_config_hint.provider_hint == "config-hint"
    non_mapping_config = FrozenEnvironmentProfile.from_profile(SimpleNamespace(config_json="not-a-mapping"))
    assert non_mapping_config.provider_hint is None
    assert not non_mapping_config.config_json
    assert FrozenEnvironmentProfile.from_binding_config(cast(Any, "not-a-mapping")) is None
    unparseable = FrozenEnvironmentProfile.from_binding_config({"max_node_seconds": "not-an-int"})
    assert unparseable is not None
    assert unparseable.max_node_seconds is None
    boolean_value = FrozenEnvironmentProfile.from_binding_config({"max_node_seconds": True})
    assert boolean_value is not None
    assert boolean_value.max_node_seconds is None
    numeric_string = FrozenEnvironmentProfile.from_binding_config({"max_node_seconds": " 120 "})
    assert numeric_string is not None
    assert numeric_string.max_node_seconds == 120


def test_variant_model_backend_ids_handles_non_mapping_and_blank_overrides() -> None:
    assert not _variant_model_backend_ids(None)
    assert not _variant_model_backend_ids({"_run_overrides": "not-a-mapping"})
    assert not _variant_model_backend_ids({"_run_overrides": {"model_backend_id": "   "}})
    assert _variant_model_backend_ids({"_run_overrides": {"model_backend_id": "  override-id  "}}) == ["override-id"]


def test_backend_id_candidates_skips_malformed_graph_pins_and_extra_ids() -> None:
    valid_a = str(uuid.uuid4())
    valid_b = str(uuid.uuid4())
    assert not _backend_id_candidates("not-a-mapping", "not-a-list", ())
    assert not _backend_id_candidates({"nodes": "not-a-list"}, [], ())
    graph = {
        "nodes": [
            "not-a-node",
            {"model_backend_id": 123},
            {"model_backend_id": "   "},
            {"model_backend_id": f" {valid_a} "},
        ]
    }
    pins = [
        "not-a-pin",
        {"model_backend_id": ""},
        {"model_backend_id": f" {valid_b} "},
    ]
    extra_ids = cast(Any, (None, "", "   ", f" {valid_b} "))
    result = _backend_id_candidates(graph, pins, extra_ids)
    assert result == sorted({valid_a, valid_b})


async def test_load_model_backend_lookup_skips_invalid_candidates_and_non_list_rows() -> None:
    empty = await _load_model_backend_lookup(
        cast(Any, None),
        org_id=uuid.uuid4(),
        graph_json={"nodes": [{"model_backend_id": "not-a-uuid"}]},
        model_backend_pins_json=[],
        extra_model_backend_ids=("also-not-a-uuid",),
    )
    assert not empty
    backend_id = str(uuid.uuid4())
    non_list_rows = await _load_model_backend_lookup(
        cast(Any, _FakeSession(rows=("not-a-list",))),
        org_id=uuid.uuid4(),
        graph_json={"nodes": [{"model_backend_id": backend_id}]},
        model_backend_pins_json=[],
    )
    assert not non_list_rows


async def test_select_run_slot_rows_returns_none_for_non_list_rows() -> None:
    non_list = await _select_run_slot_rows(
        cast(Any, _FakeSession(rows=())),
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )
    assert non_list is None
    as_list = await _select_run_slot_rows(
        cast(Any, _FakeSession(rows=[])),
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )
    assert not as_list


def test_graph_uuid_helpers_skip_malformed_graph_nodes() -> None:
    assert not _graph_node_uuids("not-a-mapping", "agent_id")
    assert not _graph_node_uuids({"nodes": "not-a-list"}, "agent_id")
    agent_id = uuid.uuid4()
    node_uuids = _graph_node_uuids(
        {
            "nodes": [
                "not-a-node",
                {"agent_id": "not-a-uuid"},
                {"agent_id": str(agent_id)},
                {"agent_id": str(agent_id)},
            ]
        },
        "agent_id",
    )
    assert node_uuids == [agent_id]
    assert not _graph_connector_instance_uuids("not-a-mapping")
    assert not _graph_connector_instance_uuids({"nodes": "not-a-list"})
    connector_id = uuid.uuid4()
    connector_uuids = _graph_connector_instance_uuids(
        {
            "nodes": [
                "not-a-node",
                {"connector_binding": "not-a-mapping"},
                {"connector_binding": {"instance_id": "not-a-uuid"}},
                {"connector_binding": {"instance_id": str(connector_id)}},
            ]
        }
    )
    assert connector_uuids == [connector_id]


async def test_conformance_agent_surfaces_handle_granted_install_and_missing_agent() -> None:
    agent_gated = uuid.uuid4()
    agent_granted = uuid.uuid4()
    agent_missing = uuid.uuid4()
    install_gated = uuid.uuid4()
    install_granted = uuid.uuid4()
    backend_id = uuid.uuid4()
    agent_rows = [
        SimpleNamespace(
            id=agent_gated,
            name="Gated Agent",
            required_environment_capabilities=["cap.one"],
            model_backend_id=backend_id,
            connector_type_refs=[{"type": "github"}],
            collection_install_id=install_gated,
        ),
        SimpleNamespace(
            id=agent_granted,
            name="Granted Agent",
            required_environment_capabilities=None,
            model_backend_id=None,
            connector_type_refs=None,
            collection_install_id=install_granted,
        ),
    ]
    binding_rows = [
        SimpleNamespace(agent_id=agent_gated, target_env_var="B_VAR", source_field="b", model_backend_id=backend_id),
        SimpleNamespace(agent_id=agent_gated, target_env_var="A_VAR", source_field="a", model_backend_id=backend_id),
        SimpleNamespace(agent_id=agent_missing, target_env_var="M_VAR", source_field="m", model_backend_id=backend_id),
    ]
    install_rows = [
        SimpleNamespace(install_id=install_gated, registry_sourced=True, agents_granted=False),
        SimpleNamespace(install_id=install_granted, registry_sourced=True, agents_granted=True),
    ]
    graph = {
        "nodes": [
            {"agent_id": str(agent_gated)},
            {"agent_id": str(agent_granted)},
            {"agent_id": str(agent_missing)},
        ]
    }
    session = _SequencedFakeSession([_Result(agent_rows), _Result(binding_rows), _Result(install_rows)])
    surfaces = await _load_conformance_agent_surfaces(
        cast(Any, session),
        org_id=uuid.uuid4(),
        graph_json=graph,
    )
    by_id = {entry["agent_id"]: entry for entry in surfaces}
    assert set(by_id) == {str(agent_gated), str(agent_granted), str(agent_missing)}
    gated = by_id[str(agent_gated)]
    assert gated["present"] is True
    assert gated["registry_gated"] is True
    assert gated["required_environment_capabilities"] == ["cap.one"]
    assert gated["runner_bindings"] == [
        {"target_env_var": "A_VAR", "source_field": "a", "model_backend_id": str(backend_id)},
        {"target_env_var": "B_VAR", "source_field": "b", "model_backend_id": str(backend_id)},
    ]
    granted = by_id[str(agent_granted)]
    assert granted["registry_gated"] is False
    assert not granted["connector_type_refs"]
    missing = by_id[str(agent_missing)]
    assert missing["present"] is False
    assert missing["runner_bindings"] == [{"target_env_var": "M_VAR", "source_field": "m", "model_backend_id": str(backend_id)}]


async def test_runner_binding_backend_surfaces_skip_malformed_entries() -> None:
    valid_id = str(uuid.uuid4())
    agents = (
        {"runner_bindings": None},
        {"runner_bindings": ["not-a-binding"]},
        {
            "runner_bindings": [
                {"model_backend_id": 123},
                {"model_backend_id": "not-a-uuid"},
                {"model_backend_id": valid_id},
                {"model_backend_id": valid_id},
            ]
        },
    )
    surfaces = await _load_runner_binding_backend_surfaces(
        cast(Any, _FakeSession(rows=[])),
        org_id=uuid.uuid4(),
        conformance_agents=agents,
    )
    assert not surfaces


async def test_conformance_connector_surfaces_cover_missing_and_operation_shapes() -> None:
    missing_id = uuid.uuid4()
    list_id = uuid.uuid4()
    none_id = uuid.uuid4()
    string_id = uuid.uuid4()
    graph = {
        "nodes": [
            {"connector_binding": {"instance_id": str(missing_id)}},
            {"connector_binding": {"instance_id": str(list_id)}},
            {"connector_binding": {"instance_id": str(none_id)}},
            {"connector_binding": {"instance_id": str(string_id)}},
        ]
    }
    rows = [
        SimpleNamespace(
            id=list_id,
            allowed_operations=["read", "write"],
            status="active",
            connector_type_id="github",
        ),
        SimpleNamespace(
            id=none_id,
            allowed_operations=None,
            status="",
            connector_type_id=None,
        ),
        SimpleNamespace(
            id=string_id,
            allowed_operations="read",
            status="disabled",
            connector_type_id="slack",
        ),
    ]
    surfaces = await _load_conformance_connector_surfaces(
        cast(Any, _FakeSession(rows=rows)),
        org_id=uuid.uuid4(),
        graph_json=graph,
    )
    by_id = {entry["connector_instance_id"]: entry for entry in surfaces}
    assert by_id[str(missing_id)]["present"] is False
    assert by_id[str(list_id)]["allowed_operations"] == ["read", "write"]
    assert by_id[str(list_id)]["connector_type_id"] == "github"
    assert by_id[str(none_id)]["allowed_operations"] is None
    assert by_id[str(none_id)]["status"] == "active"
    assert by_id[str(string_id)]["allowed_operations"] == "read"
    assert by_id[str(string_id)]["status"] == "disabled"


def test_collect_model_backend_ids_recurses_through_mappings_and_lists() -> None:
    found: set[str] = set()
    _collect_model_backend_ids(
        {
            "model_backend_id": " top ",
            "nested": [{"model_backend_id": " listed "}, "ignored", 42],
            "other": {"not_a_backend": "x"},
        },
        found,
    )
    assert found == {"top", "listed"}


async def test_mint_helpers_ignore_non_uuid_pipeline_and_profile_ids() -> None:
    check_ids = await _load_check_model_backend_ids(
        cast(Any, None),
        org_id=uuid.uuid4(),
        pipeline_id="not-a-uuid",
    )
    assert not check_ids
    profile = await _load_environment_profile(
        cast(Any, None),
        org_id=uuid.uuid4(),
        environment_profile_id="not-a-uuid",
    )
    assert profile is None
