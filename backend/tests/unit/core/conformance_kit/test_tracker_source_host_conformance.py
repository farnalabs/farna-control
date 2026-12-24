"""Conformance fixture replay proofs for the Beta tracker and source-host bindings."""

from __future__ import annotations

from dataclasses import replace

import pytest

from farna.composition_root import (
    BETA_SOURCE_HOST_BINDING_NAME,
    BETA_TRACKER_BINDING_NAME,
    register_source_host_adapter,
    register_tracker_adapter,
)
from farna.core.capability_manifest import Port, port_contract
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    ConformanceKitRegistry,
    EdgeScenario,
    FaultScenario,
    KitComponent,
    ProvenanceClass,
    record_kit_result,
    run_conformance_kit,
)
from farna.ports.source_host import (
    CAPABILITY_BRANCH_CREATE,
    CAPABILITY_COMMIT_CREATE,
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_PULL_REQUEST_READ,
    CAPABILITY_REPO_READ,
    CAPABILITY_REPO_WRITE,
    SOURCE_HOST_OPTIONAL_CAPABILITIES,
    SOURCE_HOST_REQUIRED_CAPABILITIES,
)
from farna.ports.tracker import (
    CAPABILITY_TICKET_LINK,
    CAPABILITY_TICKET_READ,
    CAPABILITY_TICKET_WRITE,
    CAPABILITY_WORK_ITEM_LIST,
    TRACKER_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    reference_adapter_digest,
    reference_binding_payload,
    reference_capability_declarations,
)
from farna.version_manifest import load_manifest
from tests.unit.core.conformance_kit._tracker_source_host_conformance import (
    SOURCE_HOST_FIXTURE_PACKAGE,
    TRACKER_FIXTURE_PACKAGE,
    build_source_host_adapter_under_test,
    build_tracker_adapter_under_test,
    drift_wire_replays,
    load_reference_wire_fixtures,
    replay_source_host_record,
    replay_tracker_record,
)


def _exchanges(record: dict[str, object]) -> list[dict[str, object]]:
    request = record["request"]
    assert isinstance(request, dict)
    exchanges = request["exchanges"]
    assert isinstance(exchanges, list)
    return exchanges


def test_linear_tracker_binding_passes_full_conformance_kit_and_registers() -> None:
    adapter_under_test, manifest, _adapter, connector = build_tracker_adapter_under_test()
    result = run_conformance_kit(adapter_under_test)
    assert result.passed is True
    assert tuple(component.component for component in result.components) == KIT_COMPONENTS
    assert manifest.port is Port.TRACKER
    assert manifest.adapter.identifier == BETA_TRACKER_BINDING_NAME
    assert manifest.adapter.digest == reference_adapter_digest(Port.TRACKER)
    assert manifest.supported_capabilities == frozenset({CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE})
    assert CAPABILITY_WORK_ITEM_LIST not in manifest.supported_capabilities
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    registration = register_tracker_adapter(connector, registry)
    assert registration.port is Port.TRACKER
    assert registration.adapter_identifier == BETA_TRACKER_BINDING_NAME
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registration.kit_result_digest == result.kit_result_digest


def test_github_source_host_binding_passes_full_conformance_kit_and_registers() -> None:
    adapter_under_test, manifest, _adapter, connector = build_source_host_adapter_under_test()
    result = run_conformance_kit(adapter_under_test)
    assert result.passed is True
    assert tuple(component.component for component in result.components) == KIT_COMPONENTS
    assert manifest.port is Port.SOURCE_HOST
    assert manifest.adapter.identifier == BETA_SOURCE_HOST_BINDING_NAME
    assert manifest.adapter.digest == reference_adapter_digest(Port.SOURCE_HOST)
    assert manifest.supported_capabilities == frozenset(
        {
            CAPABILITY_BRANCH_CREATE,
            CAPABILITY_COMMIT_CREATE,
            CAPABILITY_PULL_REQUEST_CREATE,
            CAPABILITY_PULL_REQUEST_READ,
            CAPABILITY_REPO_READ,
            CAPABILITY_REPO_WRITE,
        },
    )
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    registration = register_source_host_adapter(connector, registry)
    assert registration.port is Port.SOURCE_HOST
    assert registration.adapter_identifier == BETA_SOURCE_HOST_BINDING_NAME
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registration.kit_result_digest == result.kit_result_digest


def test_real_adapter_projections_derive_manifest_probe_and_wire_fixtures() -> None:
    tracker_adapter, tracker_manifest, _tracker, _tracker_connector = build_tracker_adapter_under_test()
    source_host_adapter, source_host_manifest, _source_host, _source_host_connector = build_source_host_adapter_under_test()
    assert tracker_adapter.exercised_capabilities == (CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE)
    assert source_host_adapter.exercised_capabilities == tuple(
        sorted(
            {
                CAPABILITY_BRANCH_CREATE,
                CAPABILITY_COMMIT_CREATE,
                CAPABILITY_PULL_REQUEST_CREATE,
                CAPABILITY_PULL_REQUEST_READ,
                CAPABILITY_REPO_READ,
                CAPABILITY_REPO_WRITE,
            },
        ),
    )
    assert tuple(event.name for event in tracker_adapter.governance_envelope.events) == tuple(sorted(port_contract(Port.TRACKER).governance_events))
    assert tuple(event.name for event in source_host_adapter.governance_envelope.events) == tuple(
        sorted(port_contract(Port.SOURCE_HOST).governance_events),
    )
    observed_tracker_fields = {record.field for record in tracker_adapter.provenance_table if record.provenance_class is ProvenanceClass.OBSERVED}
    assert observed_tracker_fields == {f"capability.{capability}" for capability in tracker_adapter.exercised_capabilities}
    for adapter in (tracker_adapter, source_host_adapter):
        assert adapter.wire_fixtures
        for fixture in adapter.wire_fixtures:
            first = adapter.replay_wire_fixture(fixture)
            second = adapter.replay_wire_fixture(fixture)
            assert first == second
            assert first.request == fixture.request
            assert first.response == fixture.response
    assert tracker_manifest.manifest_digest != source_host_manifest.manifest_digest


def test_reference_wire_fixtures_declare_synthetic_provenance_and_cover_required_operations() -> None:
    tracker_provenance, tracker_records = load_reference_wire_fixtures(TRACKER_FIXTURE_PACKAGE)
    source_provenance, source_records = load_reference_wire_fixtures(SOURCE_HOST_FIXTURE_PACKAGE)
    for provenance in (tracker_provenance, source_provenance):
        assert provenance["kind"] == "synthetic_reference_wire_fixture"
        assert provenance["recorded_from_live_provider"] is False
        assert provenance["live_parity_claimed"] is False
        assert provenance["description"]
        assert provenance["source"]
    assert {record["operation"] for record in tracker_records} == {
        "read_ticket",
        "write_ticket_status",
        "write_ticket_comment",
        "link_ticket",
        "find_ticket_link",
    }
    assert {record["operation"] for record in source_records} == {
        "read_repository",
        "read_repository_file",
        "read_pull_request",
        "find_pull_request",
        "create_pull_request",
        "create_branch",
        "read_branch",
        "create_commit",
        "write_repository_file",
    }
    assert {
        CAPABILITY_TICKET_READ,
        CAPABILITY_TICKET_WRITE,
        CAPABILITY_TICKET_LINK,
    } >= TRACKER_REQUIRED_CAPABILITIES
    tracker_capabilities = {
        "read_ticket": CAPABILITY_TICKET_READ,
        "write_ticket_status": CAPABILITY_TICKET_WRITE,
        "write_ticket_comment": CAPABILITY_TICKET_WRITE,
        "link_ticket": CAPABILITY_TICKET_LINK,
        "find_ticket_link": CAPABILITY_TICKET_LINK,
    }
    source_capabilities = {
        "read_repository": CAPABILITY_REPO_READ,
        "read_repository_file": CAPABILITY_REPO_READ,
        "read_pull_request": CAPABILITY_PULL_REQUEST_READ,
        "find_pull_request": CAPABILITY_PULL_REQUEST_READ,
        "create_pull_request": CAPABILITY_PULL_REQUEST_CREATE,
        "create_branch": CAPABILITY_BRANCH_CREATE,
        "read_branch": CAPABILITY_BRANCH_CREATE,
        "create_commit": CAPABILITY_COMMIT_CREATE,
        "write_repository_file": CAPABILITY_REPO_WRITE,
    }
    assert {tracker_capabilities[record["operation"]] for record in tracker_records} == set(TRACKER_REQUIRED_CAPABILITIES)
    assert {source_capabilities[record["operation"]] for record in source_records} == {*SOURCE_HOST_REQUIRED_CAPABILITIES, *SOURCE_HOST_OPTIONAL_CAPABILITIES}


def test_reference_wire_fixtures_replay_through_the_real_connectors_with_method_path_shape_and_response_assertions() -> None:
    _tracker_provenance, tracker_records = load_reference_wire_fixtures(TRACKER_FIXTURE_PACKAGE)
    _source_provenance, source_records = load_reference_wire_fixtures(SOURCE_HOST_FIXTURE_PACKAGE)
    for record in tracker_records:
        exchanges = _exchanges(record)
        assert all(exchange["method"] == "POST" and exchange["path"] == "/graphql" for exchange in exchanges)
        assert all("variables" in exchange["body"] for exchange in exchanges if isinstance(exchange.get("body"), dict))
        replay = replay_tracker_record(record)
        assert replay.request == record["request"]
        assert replay.response == record["response"]
    for record in source_records:
        exchanges = _exchanges(record)
        assert all(isinstance(exchange["method"], str) and exchange["path"].startswith("/repos/farnalabs/farna-control") for exchange in exchanges)
        replay = replay_source_host_record(record)
        assert replay.request == record["request"]
        assert replay.response == record["response"]
    tracker_names = tuple(record["name"] for record in tracker_records)
    source_names = tuple(record["name"] for record in source_records)
    tracker_adapter, _tracker_manifest, _adapter, _connector = build_tracker_adapter_under_test()
    source_host_adapter, _source_host_manifest, _source_adapter, _connector = build_source_host_adapter_under_test()
    assert tuple(fixture.name for fixture in tracker_adapter.wire_fixtures) == tracker_names
    assert tuple(fixture.name for fixture in source_host_adapter.wire_fixtures) == source_names


@pytest.mark.parametrize(
    ("builder", "drift"),
    [
        (build_tracker_adapter_under_test, "request"),
        (build_tracker_adapter_under_test, "response"),
        (build_source_host_adapter_under_test, "request"),
        (build_source_host_adapter_under_test, "response"),
    ],
)
def test_reference_wire_fixture_drift_fails_the_conformance_kit(builder, drift: str) -> None:
    adapter_under_test, _manifest, _adapter, _connector = builder()
    drifted = replace(adapter_under_test, wire_replays=drift_wire_replays(adapter_under_test, drift=drift))
    result = run_conformance_kit(drifted)
    assert result.passed is False
    assert KitComponent.CAPTURED_WIRE_FIXTURES in result.failed_components
    diagnostics = {component.component: component.diagnostics for component in result.components}
    assert diagnostics[KitComponent.CAPTURED_WIRE_FIXTURES]


def test_tracker_adapter_manifest_and_probe_defect_fails_the_same_kit() -> None:
    adapter_under_test, _manifest, _adapter, _connector = build_tracker_adapter_under_test()
    broken = replace(
        adapter_under_test,
        exercised_capabilities=tuple(capability for capability in adapter_under_test.exercised_capabilities if capability != CAPABILITY_TICKET_READ),
    )
    result = run_conformance_kit(broken)
    assert result.passed is False
    assert KitComponent.CAPABILITY_PROBE in result.failed_components


def test_source_host_adapter_manifest_and_probe_defect_fails_the_same_kit() -> None:
    adapter_under_test, _manifest, _adapter, _connector = build_source_host_adapter_under_test()
    broken = replace(
        adapter_under_test,
        exercised_capabilities=tuple(capability for capability in adapter_under_test.exercised_capabilities if capability != CAPABILITY_PULL_REQUEST_CREATE),
    )
    result = run_conformance_kit(broken)
    assert result.passed is False
    assert KitComponent.CAPABILITY_PROBE in result.failed_components


@pytest.mark.parametrize("builder", [build_tracker_adapter_under_test, build_source_host_adapter_under_test])
def test_adapter_fault_and_edge_outcomes_are_named_and_fail_closed(builder) -> None:
    adapter_under_test, manifest, _adapter, _connector = builder()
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
    assert manifest.adapter.digest in {
        reference_adapter_digest(Port.TRACKER),
        reference_adapter_digest(Port.SOURCE_HOST),
    }


def test_version_manifest_names_beta_bindings_and_records_their_conformance_proof() -> None:
    manifest = load_manifest()
    bindings = {binding.port: binding for binding in manifest.bindings}
    capabilities = {entry.port: entry for entry in manifest.capabilities}
    deltas = [delta for delta in manifest.capability_deltas if delta.port == Port.TRACKER.value]
    assert set(bindings) == {Port.TRACKER.value, Port.SOURCE_HOST.value, Port.RULES_PROJECTION.value}
    assert bindings[Port.TRACKER.value].adapter == BETA_TRACKER_BINDING_NAME
    assert bindings[Port.SOURCE_HOST.value].adapter == BETA_SOURCE_HOST_BINDING_NAME
    assert bindings[Port.RULES_PROJECTION.value].adapter == "python-workspace-rules"
    assert bindings[Port.TRACKER.value].role == "beta_proof"
    assert bindings[Port.SOURCE_HOST.value].role == "beta_proof"
    assert bindings[Port.RULES_PROJECTION.value].role == "beta_proof"
    for port in (Port.TRACKER, Port.SOURCE_HOST):
        required, optional = reference_capability_declarations(port)
        entry = capabilities[port.value]
        assert entry.status == "supported"
        assert entry.contract_version == "1.0"
        assert entry.required == required
        assert entry.optional == optional
        assert entry.proof == f"conformance-kit:{port.value}:{reference_adapter_digest(port)}:1.0"
        reference_payload = reference_binding_payload(port)
        assert reference_payload["adapter"]["identifier"] == bindings[port.value].adapter
    assert deltas
    assert deltas[0].capability == CAPABILITY_WORK_ITEM_LIST
    assert deltas[0].requirement == "optional"


def test_real_bindings_record_reference_wire_fixtures_with_response_shapes_and_provenance() -> None:
    tracker_adapter, _tracker_manifest, _adapter, _connector = build_tracker_adapter_under_test()
    source_host_adapter, _source_manifest, _source_adapter, _connector = build_source_host_adapter_under_test()
    for adapter in (tracker_adapter, source_host_adapter):
        assert adapter.wire_fixtures
        assert all(isinstance(fixture.request, dict) for fixture in adapter.wire_fixtures)
        assert all(isinstance(fixture.response, dict) for fixture in adapter.wire_fixtures)
        assert all(isinstance(_exchanges({"request": fixture.request})[0].get("method"), str) for fixture in adapter.wire_fixtures)
