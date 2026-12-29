from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.governance_posture import (
    FIELD_CREDENTIAL_SCOPE,
    FIELD_EGRESS_POSTURE,
    FIELD_LAUNCHED_CONFIG_VERIFICATION,
    FIELD_NODE_START_CONFORMANCE_REVALIDATION,
    FIELD_REQUESTED_TARGET,
    FIELD_RUN_SCOPE,
    GOVERNANCE_POSTURE_SCHEMA_VERSION,
    METHOD_CREDENTIAL_SCOPE,
    METHOD_EGRESS_POSTURE,
    METHOD_LAUNCHED_CONFIG_VERIFICATION,
    METHOD_RUN_SCOPE,
    REASON_AUTHORIZED_TARGETS_ABSENT,
    REASON_CONFORMANCE_NOT_RECORDED,
    REASON_MALFORMED_CREDENTIAL_SURFACES,
    REASON_MALFORMED_EGRESS_PROFILE,
    REASON_MALFORMED_SNAPSHOT_FOR_EGRESS,
    REASON_MALFORMED_SNAPSHOT_FOR_SCOPE,
    REASON_NO_EGRESS_PROFILE,
    REASON_NO_EXECUTION_CONFIG,
    REASON_NO_EXECUTION_CONFIG_FOR_EGRESS,
    REASON_NO_LAUNCHED_CONFIG_SOURCE,
    REASON_NO_SNAPSHOT_FOR_EGRESS,
    REASON_NO_SNAPSHOT_FOR_SCOPE,
    REASON_POSTURE_NOT_SUPPLIED,
    REASON_POSTURE_READ_FAILED,
    VERIFICATION_STATE_CONSISTENT,
    VERIFICATION_STATE_MISMATCH,
    VERIFICATION_STATE_UNVERIFIABLE,
    build_governance_posture,
    serialize_governance_posture,
)

_RUN_ID = uuid.uuid4()
_NODE_ID = "44444444-4444-4444-8444-444444444444"
_AGENT_ID = "11111111-1111-4111-8111-111111111111"
_VERSION_ID = "22222222-2222-4222-8222-222222222222"
_PROFILE_ID = "55555555-5555-4555-8555-555555555555"
_CONNECTOR_ID = "66666666-6666-4666-8666-666666666666"


def _run(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {"id": _RUN_ID}
    values.update(overrides)
    return SimpleNamespace(**values)


def _pin_entry(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "node_id": _NODE_ID,
        "agent_id": _AGENT_ID,
        "agent_version_id": _VERSION_ID,
        "resolved_digest": "a" * 64,
        "bundle_digest": "b" * 64,
        "environment_profile_id": _PROFILE_ID,
        "environment_profile_scope_source": "node",
        "environment_profile_runtime_digest": "c" * 64,
    }
    values.update(overrides)
    return values


def _agent_provenance(pins: list[Any] | None = None, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {"pins": pins if pins is not None else [_pin_entry()]}
    values.update(overrides)
    return values


def _agent_surface(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "agent_id": _AGENT_ID,
        "present": True,
        "registry_gated": False,
        "connector_type_refs": ["github", {"connector_type": "linear", "capabilities": ["read"]}],
    }
    values.update(overrides)
    return values


def _connector_surface(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "connector_instance_id": _CONNECTOR_ID,
        "present": True,
        "status": "active",
        "connector_type_id": "github",
        "allowed_operations": ["read", "write"],
    }
    values.update(overrides)
    return values


def _binding_snapshot(
    *,
    run_id: Any = None,
    minted_at: Any = "2026-12-05T12:00:00+00:00",
    digest: Any = "sha256:" + "d" * 64,
    profile: Any = None,
    agents: Any = None,
    connectors: Any = None,
    include_execution_slot: bool = True,
) -> dict[str, Any]:
    from farna.binding_snapshot.build import freeze_egress_mediation

    resolved_profile = profile if profile is not None else {"provider_type": "e2b", "network_policy": "none"}
    provider_type = resolved_profile.get("provider_type") if isinstance(resolved_profile, dict) else None
    config: dict[str, Any] = {
        "environment_profile": resolved_profile,
        "egress_mediation": freeze_egress_mediation(provider_type),
        "conformance_agents": agents if agents is not None else [_agent_surface()],
        "conformance_connectors": connectors if connectors is not None else [_connector_surface()],
    }
    slots: list[dict[str, Any]] = [{"slot": "model_endpoint", "binding_config": {"model_backends": []}}]
    if include_execution_slot:
        slots.append({"slot": "execution_environment", "binding_config": config})
    return {
        "schema_version": "1",
        "snapshot_identity": {
            "run_id": str(_RUN_ID) if run_id is None else run_id,
            "minted_at": minted_at,
            "snapshot_digest": digest,
        },
        "snapshot_identity_provenance": {},
        "slots": slots,
    }


def _by_field(posture: Any) -> dict[str, ProvenanceRecord]:
    records = (
        posture.requested_target,
        posture.credential_scope,
        posture.run_scope,
        posture.launched_config_verification,
        posture.egress_posture,
        posture.node_start_conformance_revalidation,
    )
    return {record.field: record for record in records}


def test_absent_sources_produce_honest_unavailable_fields_and_no_fake_verified_state() -> None:
    posture = build_governance_posture(_run())
    records = _by_field(posture)

    assert posture.schema_version == GOVERNANCE_POSTURE_SCHEMA_VERSION
    assert posture.run_id == str(_RUN_ID)
    assert records[FIELD_REQUESTED_TARGET].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_REQUESTED_TARGET].reason == REASON_AUTHORIZED_TARGETS_ABSENT
    assert records[FIELD_NODE_START_CONFORMANCE_REVALIDATION].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_NODE_START_CONFORMANCE_REVALIDATION].reason == REASON_CONFORMANCE_NOT_RECORDED
    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_NO_SNAPSHOT_FOR_SCOPE
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_NO_SNAPSHOT_FOR_SCOPE
    assert records[FIELD_LAUNCHED_CONFIG_VERIFICATION].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_LAUNCHED_CONFIG_VERIFICATION].reason == REASON_NO_LAUNCHED_CONFIG_SOURCE
    assert records[FIELD_EGRESS_POSTURE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_EGRESS_POSTURE].reason == REASON_NO_SNAPSHOT_FOR_EGRESS
    assert records[FIELD_REQUESTED_TARGET].value is None


@pytest.mark.parametrize(
    ("raw_id", "expected"),
    [(uuid.UUID("00000000-0000-4000-8000-000000000001"), "00000000-0000-4000-8000-000000000001"), ("run-1", "run-1")],
    ids=["uuid", "string"],
)
def test_run_id_renders_uuid_or_string(raw_id: Any, expected: str) -> None:
    assert build_governance_posture(_run(id=raw_id)).run_id == expected


@pytest.mark.parametrize("raw_id", [None, 7, "   "], ids=["none", "int", "blank"])
def test_absent_run_id_degrades_to_none(raw_id: Any) -> None:
    assert build_governance_posture(_run(id=raw_id)).run_id is None


def test_source_read_failure_uses_a_distinct_unavailable_reason() -> None:
    posture = build_governance_posture(_run(), source_unavailable_reason=REASON_POSTURE_READ_FAILED)
    records = _by_field(posture)

    for field in (FIELD_CREDENTIAL_SCOPE, FIELD_RUN_SCOPE, FIELD_LAUNCHED_CONFIG_VERIFICATION, FIELD_EGRESS_POSTURE):
        assert records[field].provenance_class is ProvenanceClass.UNAVAILABLE
        assert records[field].reason == REASON_POSTURE_READ_FAILED
    assert records[FIELD_REQUESTED_TARGET].reason == REASON_AUTHORIZED_TARGETS_ABSENT
    assert records[FIELD_NODE_START_CONFORMANCE_REVALIDATION].reason == REASON_CONFORMANCE_NOT_RECORDED


def test_unsupplied_posture_uses_a_not_supplied_reason() -> None:
    posture = build_governance_posture(_run(), source_unavailable_reason=REASON_POSTURE_NOT_SUPPLIED)
    records = _by_field(posture)

    for field in (FIELD_CREDENTIAL_SCOPE, FIELD_RUN_SCOPE, FIELD_LAUNCHED_CONFIG_VERIFICATION, FIELD_EGRESS_POSTURE):
        assert records[field].provenance_class is ProvenanceClass.UNAVAILABLE
        assert records[field].reason == REASON_POSTURE_NOT_SUPPLIED


def test_credential_scope_derived_from_frozen_binding_snapshot() -> None:
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot())
    record = _by_field(posture)[FIELD_CREDENTIAL_SCOPE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.method == METHOD_CREDENTIAL_SCOPE
    assert record.value["scope_source"] == "binding_snapshot.execution_environment"
    assert record.value["runtime_tier"] == "e2b"
    assert record.value["agents"] == [
        {
            "agent_id": _AGENT_ID,
            "present": True,
            "registry_gated": False,
            "granted_connector_types": ["github", "linear"],
        }
    ]
    assert record.value["connectors"] == [
        {
            "connector_instance_id": _CONNECTOR_ID,
            "present": True,
            "status": "active",
            "connector_type_id": "github",
            "allowed_operations": ["read", "write"],
        }
    ]


def test_credential_scope_absent_surface_lists_are_unavailable() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"].pop("conformance_agents")
    snapshot["slots"][1]["binding_config"].pop("conformance_connectors")
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


def test_credential_scope_explicit_empty_surface_lists_are_empty() -> None:
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=[], connectors=[]))
    record = _by_field(posture)[FIELD_CREDENTIAL_SCOPE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert not record.value["agents"]
    assert not record.value["connectors"]


def test_credential_scope_malformed_connector_type_refs_is_unavailable() -> None:
    agents = [_agent_surface(connector_type_refs=7)]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents))
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


def test_credential_scope_reads_supported_connector_ref_shapes() -> None:
    refs = ["github", {"type": "linear"}, {"connector_type_id": "slack"}, {"connector_type": "notion"}]
    agents = [_agent_surface(connector_type_refs=refs)]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents))
    record = _by_field(posture)[FIELD_CREDENTIAL_SCOPE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["agents"][0]["granted_connector_types"] == ["github", "linear", "notion", "slack"]


def test_credential_scope_gated_agent_contributes_no_grant_and_absent_agent_none() -> None:
    agents = [
        _agent_surface(agent_id="agent-gated", registry_gated=True),
        _agent_surface(agent_id="agent-absent", present=False),
    ]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents))
    agents_value = _by_field(posture)[FIELD_CREDENTIAL_SCOPE].value["agents"]

    by_id = {entry["agent_id"]: entry for entry in agents_value}
    assert by_id["agent-gated"]["registry_gated"] is True
    assert not by_id["agent-gated"]["granted_connector_types"]
    assert by_id["agent-absent"]["present"] is False
    assert not by_id["agent-absent"]["granted_connector_types"]


def test_credential_scope_allowed_operations_accepts_string_and_absent() -> None:
    connectors = [
        _connector_surface(connector_instance_id="c-2", allowed_operations="read"),
        _connector_surface(connector_instance_id="c-1", allowed_operations=None),
    ]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(connectors=connectors))
    connectors_value = _by_field(posture)[FIELD_CREDENTIAL_SCOPE].value["connectors"]

    assert [entry["connector_instance_id"] for entry in connectors_value] == ["c-1", "c-2"]
    assert connectors_value[0]["allowed_operations"] is None
    assert connectors_value[1]["allowed_operations"] == "read"


def test_credential_scope_unknown_tier_and_malformed_profile_are_honest() -> None:
    profile = {"provider_type": "quantum_entangler", "network_policy": "none"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))

    assert _by_field(posture)[FIELD_CREDENTIAL_SCOPE].value["runtime_tier"] == "quantum_entangler"


def test_credential_scope_profile_non_mapping_leaves_tier_none() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["environment_profile"] = "not-a-mapping"
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    assert _by_field(posture)[FIELD_CREDENTIAL_SCOPE].value["runtime_tier"] is None


@pytest.mark.parametrize("slot_key", ["conformance_agents", "conformance_connectors"])
def test_malformed_credential_surface_list_is_unavailable(slot_key: str) -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"][slot_key] = {"bad": "shape"}
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


@pytest.mark.parametrize("slot_key", ["conformance_agents", "conformance_connectors"])
def test_unrecognised_credential_surface_entry_is_unavailable(slot_key: str) -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"][slot_key] = [{"unexpected": "entry"}]
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


def test_absent_minimal_surface_entries_are_accepted() -> None:
    posture = build_governance_posture(
        _run(),
        binding_snapshot=_binding_snapshot(
            agents=[{"agent_id": "a-absent", "present": False}],
            connectors=[{"connector_instance_id": "c-absent", "present": False}],
        ),
    )
    record = _by_field(posture)[FIELD_CREDENTIAL_SCOPE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["agents"][0]["agent_id"] == "a-absent"
    assert record.value["connectors"][0]["connector_instance_id"] == "c-absent"


@pytest.mark.parametrize(
    ("agents", "connectors"),
    [
        ([{"agent_id": "a1", "present": True, "connector_type_refs": ["github"]}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False}], None),
        ([{"agent_id": "a1"}], None),
        ([{"agent_id": None, "present": True, "registry_gated": False, "connector_type_refs": []}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False, "connector_type_refs": [""]}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False, "connector_type_refs": [{"connector_type": 7}]}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False, "connector_type_refs": [{"type": ""}]}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False, "connector_type_refs": [{}]}], None),
        ([{"agent_id": "a1", "present": True, "registry_gated": False, "connector_type_refs": [7]}], None),
        (None, [{"connector_instance_id": "c1", "present": True}]),
        (None, [{"connector_instance_id": "c1", "present": True, "status": "active", "connector_type_id": "github"}]),
        (None, [{"connector_instance_id": "c1"}]),
        (None, [{"connector_instance_id": None, "present": True, "status": "active", "connector_type_id": "github", "allowed_operations": []}]),
        (None, [{"connector_instance_id": "c1", "present": True, "status": 7, "connector_type_id": "github", "allowed_operations": []}]),
        (None, [{"connector_instance_id": "c1", "present": True, "status": "active", "connector_type_id": None, "allowed_operations": []}]),
    ],
    ids=[
        "agent-missing-gated",
        "agent-missing-refs",
        "agent-missing-present",
        "agent-null-id",
        "agent-blank-ref",
        "agent-non-string-ref-type",
        "agent-blank-ref-type",
        "agent-empty-ref-mapping",
        "agent-non-string-ref",
        "connector-missing-fields",
        "connector-missing-allowed-operations",
        "connector-missing-present",
        "connector-null-id",
        "connector-invalid-status",
        "connector-null-type",
    ],
)
def test_present_surface_entry_missing_contract_fields_is_unavailable(
    agents: Any,
    connectors: Any,
) -> None:
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents, connectors=connectors))
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


def test_malformed_credential_surface_entry_is_unavailable() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["conformance_agents"] = ["not-a-mapping"]
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    assert _by_field(posture)[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        ({"slots": "not-a-list"}, "The run's binding snapshot carries no readable slot list for its frozen credential scope."),
        ({"slots": [{"slot": "model_endpoint", "binding_config": {}}]}, REASON_NO_EXECUTION_CONFIG),
        ({"slots": [{"slot": "execution_environment", "binding_config": "bad"}]}, REASON_NO_EXECUTION_CONFIG),
    ],
    ids=["slots-not-list", "missing-slot", "config-not-mapping"],
)
def test_credential_scope_source_shapes_are_unavailable(snapshot: dict[str, Any], reason: str) -> None:
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    assert _by_field(posture)[FIELD_CREDENTIAL_SCOPE].reason == reason


def test_run_scope_aggregates_grants_bound_ids_and_gated_agents_as_per_fact_fields() -> None:
    agents = [
        _agent_surface(agent_id="agent-a", connector_type_refs=["github", {"connector_type": "linear"}]),
        _agent_surface(agent_id="agent-b", registry_gated=True, connector_type_refs=["slack"]),
    ]
    connectors = [
        _connector_surface(connector_instance_id="inst-1", connector_type_id="github"),
        _connector_surface(connector_instance_id="inst-2", connector_type_id="linear"),
    ]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents, connectors=connectors))
    record = _by_field(posture)[FIELD_RUN_SCOPE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.method == METHOD_RUN_SCOPE
    assert record.value["scope_source"] == "binding_snapshot.execution_environment"
    assert record.value["granted_connector_types"] == ["github", "linear"]
    assert record.value["bound_connector_instance_ids"] == ["inst-1", "inst-2"]
    assert record.value["registry_gated_agent_ids"] == ["agent-b"]


def test_run_scope_omits_absent_connector_ids_and_absent_agents() -> None:
    agents = [_agent_surface(agent_id="agent-missing", present=False)]
    connectors = [_connector_surface(connector_instance_id="inst-missing", present=False)]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(agents=agents, connectors=connectors))
    value = _by_field(posture)[FIELD_RUN_SCOPE].value

    assert not value["bound_connector_instance_ids"]
    assert not value["granted_connector_types"]
    assert not value["registry_gated_agent_ids"]


@pytest.mark.parametrize("raw_operations", [["read", 7, None], ["read", None], 7])
def test_credential_scope_malformed_allowed_operations_is_unavailable(raw_operations: Any) -> None:
    connectors = [_connector_surface(allowed_operations=raw_operations)]
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(connectors=connectors))
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES
    assert records[FIELD_RUN_SCOPE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_RUN_SCOPE].reason == REASON_MALFORMED_CREDENTIAL_SURFACES


def test_launched_config_verification_is_consistent_when_pins_and_binding_agree() -> None:
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=_binding_snapshot())
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.method == METHOD_LAUNCHED_CONFIG_VERIFICATION
    assert record.value["verification_state"] == VERIFICATION_STATE_CONSISTENT
    assert record.value["snapshot_pins"][0]["node_id"] == _NODE_ID
    assert record.value["snapshot_pins"][0]["environment_profile_runtime_digest"] == "c" * 64
    assert record.value["binding_snapshot_identity"]["run_id"] == str(_RUN_ID)
    assert record.value["checks"]["binding_snapshot_run_matches"] is True
    assert record.value["checks"]["every_pinned_agent_in_frozen_surface"] is True


def test_launched_config_verification_mismatch_when_binding_snapshot_belongs_to_other_run() -> None:
    snapshot = _binding_snapshot(run_id=str(uuid.uuid4()))
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=snapshot)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_MISMATCH
    assert record.value["checks"]["binding_snapshot_run_matches"] is False


def test_launched_config_verification_mismatch_when_pinned_agent_is_not_in_frozen_surface() -> None:
    agents = [_agent_surface(agent_id="a-different-agent")]
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=_binding_snapshot(agents=agents))
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_MISMATCH
    assert record.value["checks"]["every_pinned_agent_in_frozen_surface"] is False


def test_launched_config_verification_is_unverifiable_with_pins_only() -> None:
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance())
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE
    assert record.value["binding_snapshot_identity"] is None
    assert record.value["checks"]["binding_snapshot_run_matches"] is None


def test_launched_config_verification_is_unverifiable_with_binding_only() -> None:
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot())
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE
    assert not record.value["snapshot_pins"]
    assert record.value["checks"]["every_pinned_agent_in_frozen_surface"] is None


def test_launched_config_verification_is_unverifiable_without_readable_frozen_agents() -> None:
    posture = build_governance_posture(
        _run(),
        agent_provenance=_agent_provenance(),
        binding_snapshot=_binding_snapshot(include_execution_slot=False),
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE
    assert record.value["checks"]["every_pinned_agent_in_frozen_surface"] is None


def test_launched_config_verification_is_unverifiable_without_pin_agent_id_or_identity_run() -> None:
    snapshot = _binding_snapshot(run_id=None)
    snapshot["snapshot_identity"]["run_id"] = None
    posture = build_governance_posture(
        _run(id=None),
        agent_provenance=_agent_provenance(pins=[_pin_entry(agent_id=None)]),
        binding_snapshot=snapshot,
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE
    assert record.value["binding_snapshot_identity"]["run_id"] is None
    assert not record.value["checks"]["pinned_agents_in_frozen_surface"]


def test_launched_config_verification_is_unverifiable_with_non_mapping_frozen_agents() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["conformance_agents"] = "bad-shape"
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=snapshot)

    assert _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION].value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


@pytest.mark.parametrize(
    "pins",
    [
        [_pin_entry(), "corrupt-entry"],
        [{"agent_id": _AGENT_ID}],
        [_pin_entry(node_id=None)],
        [_pin_entry(agent_version_id="   ")],
    ],
    ids=["non-mapping-entry", "only-agent-id", "missing-node-id", "blank-version-id"],
)
def test_launched_config_verification_is_unverifiable_when_a_pin_entry_is_malformed(pins: list[Any]) -> None:
    posture = build_governance_posture(
        _run(),
        agent_provenance=_agent_provenance(pins=pins),
        binding_snapshot=_binding_snapshot(),
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_when_pins_report_malformed_source() -> None:
    posture = build_governance_posture(
        _run(),
        agent_provenance=_agent_provenance(),
        binding_snapshot=_binding_snapshot(),
        agent_pins_malformed=True,
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_with_malformed_pins_and_no_snapshot() -> None:
    posture = build_governance_posture(_run(), agent_pins_malformed=True)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_when_a_pin_lacks_agent_id() -> None:
    posture = build_governance_posture(
        _run(),
        agent_provenance=_agent_provenance(pins=[_pin_entry(), _pin_entry(agent_id=None)]),
        binding_snapshot=_binding_snapshot(),
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["checks"]["binding_snapshot_run_matches"] is True
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_with_malformed_binding_snapshot_shapes() -> None:
    snapshot = {"slots": "not-a-list"}
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=snapshot)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


@pytest.mark.parametrize(
    ("agent_provenance", "binding_snapshot"),
    [
        ({"pins": []}, None),
        ({"pins": "not-a-list"}, None),
        ({"observed": {}}, None),
        ("not-a-mapping", None),
        (None, None),
    ],
    ids=["empty-pins", "pins-not-list", "no-pins-key", "not-a-mapping", "none"],
)
def test_launched_config_verification_unavailable_without_any_record(agent_provenance: Any, binding_snapshot: Any) -> None:
    posture = build_governance_posture(_run(), agent_provenance=agent_provenance, binding_snapshot=binding_snapshot)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == REASON_NO_LAUNCHED_CONFIG_SOURCE


def test_launched_config_verification_is_unverifiable_when_connector_surfaces_are_malformed() -> None:
    posture = build_governance_posture(
        _run(),
        agent_provenance=_agent_provenance(),
        binding_snapshot=_binding_snapshot(connectors=[{"bad": "shape"}]),
    )
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_when_egress_profile_is_malformed() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["environment_profile"] = {"provider_type": "e2b", "network_policy": 123}
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=snapshot)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_when_frozen_profile_is_absent() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["environment_profile"] = None
    posture = build_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=snapshot)
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_is_unverifiable_with_malformed_pins_and_no_record() -> None:
    posture = build_governance_posture(_run(), agent_provenance={"pins": ["not-a-mapping"]})
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


def test_launched_config_verification_accepts_a_pydantic_agent_provenance_model() -> None:
    from farna.core.run_field_provenance import AgentPinProvenance, RunAgentProvenance

    model = RunAgentProvenance(
        pins=[
            AgentPinProvenance(
                node_id=_NODE_ID,
                agent_id=_AGENT_ID,
                agent_version_id=_VERSION_ID,
                resolved_digest="a" * 64,
                bundle_digest="b" * 64,
            )
        ]
    )
    posture = build_governance_posture(_run(), agent_provenance=model, binding_snapshot=_binding_snapshot())
    record = _by_field(posture)[FIELD_LAUNCHED_CONFIG_VERIFICATION]

    assert record.value["verification_state"] == VERIFICATION_STATE_CONSISTENT
    assert record.value["snapshot_pins"][0]["agent_id"] == _AGENT_ID


def test_egress_posture_uses_frozen_mediation_after_the_live_env_flips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    profile = {"provider_type": "local_docker", "network_policy": "outbound"}
    snapshot = _binding_snapshot(profile=profile)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")

    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value
    assert value["mediated"] is False
    assert value["mediation_mode"] == "unmediated"
    assert value["posture"] == "none"


def test_egress_posture_missing_frozen_mediation_is_unavailable() -> None:
    snapshot = _binding_snapshot(profile={"provider_type": "local_docker", "network_policy": "outbound"})
    config = snapshot["slots"][1]["binding_config"]
    config.pop("egress_mediation")

    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    record = _by_field(posture)[FIELD_EGRESS_POSTURE]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "The run's binding snapshot carries no frozen egress mediation decision for an egress posture."


def test_egress_posture_malformed_frozen_mediation_is_unavailable() -> None:
    snapshot = _binding_snapshot(profile={"provider_type": "local_docker", "network_policy": "outbound"})
    snapshot["slots"][1]["binding_config"]["egress_mediation"] = ["not", "a", "mapping"]

    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    record = _by_field(posture)[FIELD_EGRESS_POSTURE]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "The run's binding snapshot carries a malformed frozen egress mediation decision for an egress posture."


def test_egress_posture_non_string_frozen_mediation_fields_are_unavailable() -> None:
    snapshot = _binding_snapshot(profile={"provider_type": "local_docker", "network_policy": "outbound"})
    snapshot["slots"][1]["binding_config"]["egress_mediation"] = {"mode": 42, "network": None}

    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    record = _by_field(posture)[FIELD_EGRESS_POSTURE]
    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == "The run's binding snapshot carries a malformed frozen egress mediation decision for an egress posture."


def test_egress_posture_uses_far_1690_typed_enum_for_restrictive_profile() -> None:
    profile = {"provider_type": "e2b", "network_policy": "none"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    record = _by_field(posture)[FIELD_EGRESS_POSTURE]

    assert record.provenance_class is ProvenanceClass.DERIVED
    assert record.method == METHOD_EGRESS_POSTURE
    assert record.value["scope"] == "frozen_environment_profile_default"
    assert record.value["runtime_tier"] == "e2b"
    assert record.value["profile_network_policy"] == "none"
    assert record.value["policy"] == "deny_all"
    assert record.value["posture"] == "enforced_by_substrate"
    assert record.value["refusal"] is None
    assert record.value["node_egress_overrides_included"] is False


def test_egress_posture_mediated_docker_default_policy_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_EGRESS_MEDIATION", raising=False)
    profile = {"provider_type": "local_docker", "network_policy": "outbound"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["runtime_tier"] == "docker"
    assert value["mediated"] is True
    assert value["mediation_error"] is None
    assert value["policy"] is None
    assert value["posture"] == "enforced_by_substrate"
    assert value["refusal"] is None


def test_egress_posture_unmediated_opt_out_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    profile = {"provider_type": "local_docker", "network_policy": "outbound"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["runtime_tier"] == "docker"
    assert value["mediated"] is False
    assert value["mediation_error"] is None
    assert value["policy"] is None
    assert value["posture"] == "none"
    assert value["refusal"] is None


def test_egress_posture_misconfigured_mediation_refuses_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "sometimes")
    profile = {"provider_type": "local_docker", "network_policy": "outbound"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["runtime_tier"] == "docker"
    assert value["mediated"] is False
    assert "FARNA_CONTROL_EGRESS_MEDIATION" in value["mediation_error"]
    assert value["posture"] == "none"
    assert value["refusal"] == value["mediation_error"]


def test_egress_posture_misconfigured_mediated_network_refuses_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "required")
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATED_NETWORK", "bad/name")
    profile = {"provider_type": "local_docker", "network_policy": "outbound"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["mediated"] is False
    assert "FARNA_CONTROL_EGRESS_MEDIATED_NETWORK" in value["mediation_error"]
    assert value["posture"] == "none"
    assert value["refusal"] == value["mediation_error"]


def test_egress_posture_kubernetes_declared_only_with_deployed_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = {"provider_type": "kubernetes", "network_policy": "none"}
    snapshot = _binding_snapshot(profile=profile)
    monkeypatch.delenv("FARNA_CONTROL_WORKSPACE_NETWORK_POLICY", raising=False)

    refused = build_governance_posture(_run(), binding_snapshot=snapshot)
    refused_value = _by_field(refused)[FIELD_EGRESS_POSTURE].value
    assert refused_value["posture"] == "none"
    assert refused_value["refusal"]

    monkeypatch.setenv("FARNA_CONTROL_WORKSPACE_NETWORK_POLICY", "enabled")
    declared = build_governance_posture(_run(), binding_snapshot=snapshot)
    declared_value = _by_field(declared)[FIELD_EGRESS_POSTURE].value
    assert declared_value["posture"] == "declared"
    assert declared_value["policy"] == "deny_all"
    assert declared_value["refusal"] is None


def test_non_mapping_binding_snapshot_is_unavailable_as_malformed() -> None:
    posture = build_governance_posture(_run(), binding_snapshot="not-a-mapping")
    records = _by_field(posture)

    assert records[FIELD_CREDENTIAL_SCOPE].reason == REASON_MALFORMED_SNAPSHOT_FOR_SCOPE
    assert records[FIELD_EGRESS_POSTURE].reason == REASON_MALFORMED_SNAPSHOT_FOR_EGRESS
    assert records[FIELD_LAUNCHED_CONFIG_VERIFICATION].value["verification_state"] == VERIFICATION_STATE_UNVERIFIABLE


@pytest.mark.parametrize("raw_policy", [123, None, "", "   ", ["none"]], ids=["int", "none", "empty", "blank", "list"])
def test_egress_posture_malformed_network_policy_is_unavailable(raw_policy: Any) -> None:
    snapshot = _binding_snapshot(profile={"provider_type": "e2b", "network_policy": raw_policy})
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)
    record = _by_field(posture)[FIELD_EGRESS_POSTURE]

    assert record.provenance_class is ProvenanceClass.UNAVAILABLE
    assert record.reason == REASON_MALFORMED_EGRESS_PROFILE


def test_egress_posture_unknown_tier_is_refused_fail_closed() -> None:
    profile = {"provider_type": "quantum_entangler", "network_policy": "none"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["runtime_tier"] == "quantum_entangler"
    assert value["posture"] == "none"
    assert value["refusal"]


def test_egress_posture_selected_profile_without_allowlist_is_refused() -> None:
    profile = {"provider_type": "e2b", "network_policy": "selected"}
    posture = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile=profile))
    value = _by_field(posture)[FIELD_EGRESS_POSTURE].value

    assert value["policy"] == "selected"
    assert value["posture"] == "none"
    assert value["refusal"]


def test_egress_posture_non_mapping_profile_is_unavailable_as_malformed() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["environment_profile"] = "not-a-mapping"
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)
    records = _by_field(posture)

    assert records[FIELD_EGRESS_POSTURE].provenance_class is ProvenanceClass.UNAVAILABLE
    assert records[FIELD_EGRESS_POSTURE].reason == REASON_MALFORMED_EGRESS_PROFILE
    assert records[FIELD_CREDENTIAL_SCOPE].value["runtime_tier"] is None


def test_egress_posture_missing_profile_or_provider_fails_closed() -> None:
    snapshot = _binding_snapshot()
    snapshot["slots"][1]["binding_config"]["environment_profile"] = None
    no_profile = build_governance_posture(_run(), binding_snapshot=snapshot)
    assert _by_field(no_profile)[FIELD_EGRESS_POSTURE].reason == REASON_NO_EGRESS_PROFILE

    no_provider = build_governance_posture(_run(), binding_snapshot=_binding_snapshot(profile={"network_policy": "none"}))
    value = _by_field(no_provider)[FIELD_EGRESS_POSTURE].value
    assert value["runtime_tier"] == "unknown"
    assert value["provider_type"] is None
    assert value["refusal"]


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        ({"slots": "not-a-list"}, "The run's binding snapshot carries no readable slot list for an egress posture."),
        ({"slots": []}, REASON_NO_EXECUTION_CONFIG_FOR_EGRESS),
        ({"slots": [{"slot": "execution_environment", "binding_config": None}]}, REASON_NO_EXECUTION_CONFIG_FOR_EGRESS),
    ],
    ids=["slots-not-list", "missing-slot", "config-not-mapping"],
)
def test_egress_posture_source_shapes_are_unavailable(snapshot: dict[str, Any], reason: str) -> None:
    posture = build_governance_posture(_run(), binding_snapshot=snapshot)

    assert _by_field(posture)[FIELD_EGRESS_POSTURE].reason == reason


def test_serialized_posture_round_trips_as_per_field_provenance_records() -> None:
    serialized = serialize_governance_posture(_run(), agent_provenance=_agent_provenance(), binding_snapshot=_binding_snapshot())

    assert serialized["schema_version"] == GOVERNANCE_POSTURE_SCHEMA_VERSION
    assert serialized["run_id"] == str(_RUN_ID)
    assert serialized["credential_scope"]["provenance_class"] == "derived"
    assert serialized["credential_scope"]["method"] == METHOD_CREDENTIAL_SCOPE
    assert serialized["requested_target"]["provenance_class"] == "unavailable"
    assert serialized["requested_target"]["reason"] == REASON_AUTHORIZED_TARGETS_ABSENT
    assert serialized["launched_config_verification"]["method"] == METHOD_LAUNCHED_CONFIG_VERIFICATION
    assert serialized["egress_posture"]["value"]["posture"] == "enforced_by_substrate"
    json.dumps(serialized)
    for field in (
        FIELD_REQUESTED_TARGET,
        FIELD_CREDENTIAL_SCOPE,
        FIELD_RUN_SCOPE,
        FIELD_LAUNCHED_CONFIG_VERIFICATION,
        FIELD_EGRESS_POSTURE,
        FIELD_NODE_START_CONFORMANCE_REVALIDATION,
    ):
        record = ProvenanceRecord.model_validate(serialized[field])
        assert record.field == field
