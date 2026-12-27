"""Conformance fixture replay proofs for the Beta rules-projection binding."""

from __future__ import annotations

from dataclasses import replace

import pytest

from farna.composition_root import (
    BETA_RULES_PROJECTION_BINDING_NAME,
    build_rules_projection_adapter,
    register_rules_projection_adapter,
    require_rules_projection_binding,
)
from farna.core.capability_manifest import Port, port_contract
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    SEEDED_CONFORMANCE_CREDENTIAL,
    ConformanceKitRegistry,
    EdgeScenario,
    FaultScenario,
    KitComponent,
    ProvenanceClass,
    check_redaction_and_credentials,
    record_kit_result,
    run_conformance_kit,
)
from farna.ports import REFUSAL_PROBE_FAILED, BindingRefusedError
from farna.ports.rules_projection import (
    CAPABILITY_RULES_COMPILE,
    CAPABILITY_RULES_DIGEST_PIN,
    CAPABILITY_RULES_DRIFT_DETECT,
    CAPABILITY_RULES_PROJECT,
    RULES_PROJECTION_OPTIONAL_CAPABILITIES,
    RULES_PROJECTION_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_RULES_PROJECTION_BINDING,
    RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    reference_adapter_digest,
    reference_binding_payload,
    reference_capability_declarations,
)
from farna.version_manifest import load_manifest
from tests.unit.core.conformance_kit._rules_projection_conformance import (
    build_rules_projection_adapter_under_test,
    drift_wire_replays,
    load_reference_wire_fixtures,
    replay_rules_record,
)


def test_python_rules_projection_binding_passes_full_conformance_kit_and_registers() -> None:
    adapter_under_test, manifest, adapter = build_rules_projection_adapter_under_test()
    result = run_conformance_kit(adapter_under_test)
    assert result.passed is True
    assert tuple(component.component for component in result.components) == KIT_COMPONENTS
    assert manifest.port is Port.RULES_PROJECTION
    assert manifest.adapter.identifier == BETA_RULES_PROJECTION_BINDING_NAME
    assert manifest.adapter.digest == reference_adapter_digest(Port.RULES_PROJECTION)
    assert manifest.supported_capabilities == RULES_PROJECTION_REQUIRED_CAPABILITIES
    assert manifest.configuration_schema == {"type": "object", "properties": {}}
    assert adapter.stack_tuple == RULES_PROJECTION_SUPPORTED_STACK_TUPLE
    assert not manifest.credential_requirements
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    registration = register_rules_projection_adapter(registry)
    assert registration.port is Port.RULES_PROJECTION
    assert registration.adapter_identifier == BETA_RULES_PROJECTION_BINDING_NAME
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registration.kit_result_digest == result.kit_result_digest


def test_rules_projection_manifest_and_probe_are_closed_and_declare_python_stack() -> None:
    adapter = build_rules_projection_adapter()
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert manifest.required_capabilities == tuple(sorted(RULES_PROJECTION_REQUIRED_CAPABILITIES))
    assert manifest.optional_capabilities == tuple(sorted(RULES_PROJECTION_OPTIONAL_CAPABILITIES))
    assert manifest.supported_capabilities == frozenset(
        {
            CAPABILITY_RULES_COMPILE,
            CAPABILITY_RULES_DIGEST_PIN,
            CAPABILITY_RULES_DRIFT_DETECT,
            CAPABILITY_RULES_PROJECT,
        },
    )
    assert probe.succeeded is True
    assert probe.port == Port.RULES_PROJECTION.value
    assert probe.observed_capabilities == manifest.supported_capabilities
    assert tuple(sorted(manifest.observability_events)) == tuple(sorted(port_contract(Port.RULES_PROJECTION).governance_events))


def test_reference_wire_fixtures_declare_synthetic_provenance_and_cover_python_projection_operations() -> None:
    provenance, records = load_reference_wire_fixtures()
    assert provenance["kind"] == "synthetic_reference_wire_fixture"
    assert provenance["recorded_from_live_provider"] is False
    assert provenance["live_parity_claimed"] is False
    assert provenance["description"]
    assert provenance["source"]
    assert {record["operation"] for record in records} == {
        "compile_rules",
        "pin_digest",
        "detect_drift",
        "project_rules",
    }
    assert {record["arguments"]["stack_tuple"] for record in records} == {"python-uv-pytest"}
    assert "typescript" not in str(records).lower()
    drift_states = {record["response"]["state"] for record in records if record["operation"] == "detect_drift"}
    assert drift_states == {"in_sync", "source_changed"}
    projected = next(record["response"] for record in records if record["operation"] == "project_rules")
    assert [file["path"] for file in projected["files"]] == [".farna-guidance/architecture.md", ".farna-rules/fixer.md", "AGENTS.md"]
    assert projected["provenance_class"] == "reported"
    assert projected["detection_only"] is True
    assert projected["label"] == "detection-only"
    assert all(file["provenance_class"] == "reported" and file["detection_only"] is True and file["label"] == "detection-only" for file in projected["files"])


def test_reference_wire_fixtures_replay_through_the_real_adapter() -> None:
    _provenance, records = load_reference_wire_fixtures()
    for record in records:
        replay = replay_rules_record(record)
        assert replay.request == record["request"]
        assert replay.response == record["response"]
    adapter_under_test, _manifest, _adapter = build_rules_projection_adapter_under_test()
    assert tuple(fixture.name for fixture in adapter_under_test.wire_fixtures) == tuple(record["name"] for record in records)


@pytest.mark.parametrize("drift", ["request", "response"])
def test_reference_wire_fixture_drift_fails_the_conformance_kit(drift: str) -> None:
    adapter_under_test, _manifest, _adapter = build_rules_projection_adapter_under_test()
    drifted = replace(adapter_under_test, wire_replays=drift_wire_replays(adapter_under_test, drift=drift))
    result = run_conformance_kit(drifted)
    assert result.passed is False
    assert KitComponent.CAPTURED_WIRE_FIXTURES in result.failed_components
    diagnostics = {component.component: component.diagnostics for component in result.components}
    assert diagnostics[KitComponent.CAPTURED_WIRE_FIXTURES]


def test_rules_projection_fault_and_edge_outcomes_are_named_and_fail_closed() -> None:
    adapter_under_test, manifest, _adapter = build_rules_projection_adapter_under_test()
    assert set(adapter_under_test.fault_outcomes) == set(FaultScenario)
    for scenario, outcome in adapter_under_test.fault_outcomes.items():
        assert outcome.failed_closed is True
        assert outcome.error_code
        if scenario is FaultScenario.MISSING_REQUIRED_CAPABILITY:
            assert outcome.error_code == MISSING_REQUIRED_CAPABILITY_ERROR_CODE
    assert set(adapter_under_test.edge_outcomes) == set(EdgeScenario)
    for scenario, outcome in adapter_under_test.edge_outcomes.items():
        if scenario is EdgeScenario.EMPTY_INPUT:
            assert outcome.error_code
            assert outcome.external_writes == 0
            continue
        if scenario is EdgeScenario.BOUNDARY_SIZE:
            assert outcome.error_code is None
            continue
        assert outcome.idempotency_key
        assert outcome.external_writes <= 1
    assert manifest.adapter.digest == reference_adapter_digest(Port.RULES_PROJECTION)


def test_credential_seeded_adapter_outputs_pass_redaction_check_and_a_leak_fails_the_kit() -> None:
    adapter_under_test, _manifest, _adapter = build_rules_projection_adapter_under_test()
    assert not check_redaction_and_credentials(adapter_under_test)
    leaking_outcomes = dict(adapter_under_test.fault_outcomes)
    leaking_outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        leaking_outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail=f"leaked {SEEDED_CONFORMANCE_CREDENTIAL}",
    )
    diagnostics = check_redaction_and_credentials(replace(adapter_under_test, fault_outcomes=leaking_outcomes))
    assert diagnostics
    assert any("credential material was not redacted" in diagnostic for diagnostic in diagnostics)


def test_version_manifest_names_beta_rules_projection_binding_and_records_conformance_proof() -> None:
    manifest = load_manifest()
    bindings = {binding.port: binding for binding in manifest.bindings}
    capabilities = {entry.port: entry for entry in manifest.capabilities}
    assert Port.RULES_PROJECTION.value in bindings
    assert bindings[Port.RULES_PROJECTION.value].adapter == BETA_RULES_PROJECTION_BINDING_NAME
    assert bindings[Port.RULES_PROJECTION.value].role == "beta_proof"
    assert bindings[Port.RULES_PROJECTION.value].contract_version == "1.0"
    required, optional = reference_capability_declarations(Port.RULES_PROJECTION)
    entry = capabilities[Port.RULES_PROJECTION.value]
    assert entry.status == "supported"
    assert entry.contract_version == "1.0"
    assert entry.required == required
    assert entry.optional == optional
    assert entry.proof == f"conformance-kit:{Port.RULES_PROJECTION.value}:{reference_adapter_digest(Port.RULES_PROJECTION)}:1.0"
    assert reference_binding_payload(Port.RULES_PROJECTION)["adapter"]["identifier"] == BETA_RULES_PROJECTION_BINDING
    assert not reference_binding_payload(Port.RULES_PROJECTION)["credential_requirements"]


def test_typescript_stack_projection_is_refused_and_not_claimed() -> None:
    adapter = build_rules_projection_adapter(stack_tuple="typescript-pnpm-vitest")
    probe = adapter.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "typescript-pnpm-vitest" in probe.detail
    with pytest.raises(BindingRefusedError) as exc_info:
        require_rules_projection_binding(adapter)
    assert exc_info.value.code == REFUSAL_PROBE_FAILED
    manifest = load_manifest()
    typescript_stack = next(stack for stack in manifest.supported_stacks if stack.id == "typescript-pnpm-vitest")
    assert typescript_stack.status == "supported"
    assert typescript_stack.proof_cell == "typescript-pnpm-vitest-base"
    assert RULES_PROJECTION_SUPPORTED_STACK_TUPLE == "python-uv-pytest"
    _provenance, records = load_reference_wire_fixtures()
    assert all(record["arguments"]["stack_tuple"] == RULES_PROJECTION_SUPPORTED_STACK_TUPLE for record in records)
    assert all(record["arguments"]["stack_tuple"] != "typescript-pnpm-vitest" for record in records)


def test_real_adapter_projection_derives_provenance_and_governance_envelope() -> None:
    adapter_under_test, manifest, _adapter = build_rules_projection_adapter_under_test()
    observed_fields = {record.field for record in adapter_under_test.provenance_table if record.provenance_class is ProvenanceClass.OBSERVED}
    assert observed_fields == {f"capability.{capability}" for capability in manifest.supported_capabilities}
    reported = [record for record in adapter_under_test.provenance_table if record.provenance_class is ProvenanceClass.REPORTED]
    assert {record.field for record in reported} == {"adapter.version", "projected.rules"}
    assert all(record.author == manifest.adapter.identifier for record in reported)
    assert tuple(event.name for event in adapter_under_test.governance_envelope.events) == tuple(
        sorted(port_contract(Port.RULES_PROJECTION).governance_events),
    )
