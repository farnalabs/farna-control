"""Component checks executed by the versioned adapter conformance kit."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from farna.core.capability_manifest import CapabilityManifestError
from farna.core.capability_manifest.conformance import run_capability_probe
from farna.core.conformance_kit.contracts import (
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    AdapterUnderTest,
    EdgeOutcome,
    EdgeScenario,
    FaultOutcome,
    FaultScenario,
    FieldProvenance,
    GovernanceEnvelope,
    KitComponent,
    ProvenanceClass,
    WireFixture,
    WireReplayResult,
    contract_reference_adapter,
    contract_reference_envelope,
)
from farna.core.conformance_kit.errors import ConformanceKitComponentError


def canonical_diff(expected: Any, actual: Any, path: str = "") -> tuple[str, ...]:
    """Return path-qualified differences between two canonical JSON shapes."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        return _canonical_mapping_diff(expected, actual, path)
    if isinstance(expected, list) and isinstance(actual, list):
        return _canonical_sequence_diff(expected, actual, path)
    diagnostics: list[str] = []
    if expected != actual:
        prefix = f"{path}: " if path else ""
        diagnostics.append(f"{prefix}expected {expected!r}, got {actual!r}")
    return tuple(diagnostics)


def _canonical_mapping_diff(
    expected: dict[Any, Any],
    actual: dict[Any, Any],
    path: str,
) -> tuple[str, ...]:
    diagnostics: list[str] = []
    for key in sorted(set(expected) | set(actual)):
        child_path = f"{path}.{key}" if path else str(key)
        if key not in expected:
            diagnostics.append(f"{child_path}: unexpected value {actual[key]!r}")
        elif key not in actual:
            diagnostics.append(f"{child_path}: missing value (expected {expected[key]!r})")
        else:
            diagnostics.extend(canonical_diff(expected[key], actual[key], child_path))
    return tuple(diagnostics)


def _canonical_sequence_diff(
    expected: list[Any],
    actual: list[Any],
    path: str,
) -> tuple[str, ...]:
    diagnostics: list[str] = []
    if len(expected) != len(actual):
        prefix = f"{path}: " if path else ""
        diagnostics.append(f"{prefix}expected {len(expected)} items, got {len(actual)}")
    for index in range(min(len(expected), len(actual))):
        diagnostics.extend(canonical_diff(expected[index], actual[index], f"{path}[{index}]"))
    return tuple(diagnostics)


def _present(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def _provenance_error(field: str, detail: str) -> tuple[str, ...]:
    return (f"provenance_table[{field}]: {detail}",)


def _validate_derived_provenance(
    field: str,
    method: str | None,
    author: str | None,
    reason: str | None,
) -> tuple[str, ...]:
    if not _present(method):
        return _provenance_error(field, "derived provenance requires method")
    if _present(author) or _present(reason):
        return _provenance_error(field, "derived provenance must not carry author or reason")
    return ()


def _validate_reported_provenance(
    field: str,
    method: str | None,
    author: str | None,
    reason: str | None,
) -> tuple[str, ...]:
    if not _present(author):
        return _provenance_error(field, "reported provenance requires author")
    if _present(method) or _present(reason):
        return _provenance_error(field, "reported provenance must not carry method or reason")
    return ()


def _validate_unavailable_provenance(
    field: str,
    method: str | None,
    author: str | None,
    reason: str | None,
) -> tuple[str, ...]:
    if not _present(reason):
        return _provenance_error(field, "unavailable provenance requires reason")
    if _present(method) or _present(author):
        return _provenance_error(field, "unavailable provenance must not carry method or author")
    return ()


def validate_provenance_record(record: FieldProvenance) -> tuple[str, ...]:
    """Validate one per-field provenance record without collapsing classes."""
    klass = record.provenance_class
    if not isinstance(klass, ProvenanceClass):
        return _provenance_error(record.field, f"unknown provenance class {klass!r}")
    method = record.method
    author = record.author
    reason = record.reason
    if klass is ProvenanceClass.OBSERVED:
        if _present(method) or _present(author) or _present(reason):
            return _provenance_error(record.field, "observed provenance must not carry method, author or reason")
        return ()
    if klass is ProvenanceClass.DERIVED:
        return _validate_derived_provenance(record.field, method, author, reason)
    if klass is ProvenanceClass.REPORTED:
        return _validate_reported_provenance(record.field, method, author, reason)
    return _validate_unavailable_provenance(record.field, method, author, reason)


def check_capability_probe(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Run the closed capability probe against the adapter under test."""
    diagnostics: list[str] = []
    try:
        run_capability_probe(adapter.manifest, adapter.exercised_capabilities)
    except CapabilityManifestError as exc:
        diagnostics.append(f"capability_probe: {exc.error_code}: {exc}")
    return tuple(diagnostics)


def check_governance_envelope_diff(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Diff the adapter governance envelope against the canonical port envelope."""
    actual = adapter.governance_envelope
    if not isinstance(actual, GovernanceEnvelope):
        return (f"governance_envelope_diff: expected GovernanceEnvelope, got {type(actual).__name__}",)
    expected = contract_reference_envelope(adapter.manifest.port).to_canonical()
    return canonical_diff(expected, actual.to_canonical())


def check_provenance_table(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Validate the per-field provenance table supplied by the adapter."""
    records = adapter.provenance_table
    if not records:
        return ("provenance_table: no provenance records supplied",)
    diagnostics: list[str] = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, FieldProvenance):
            diagnostics.append(f"provenance_table: entry is not a FieldProvenance ({type(record).__name__})")
            continue
        if not record.field.strip():
            diagnostics.append("provenance_table: field name must not be blank")
            continue
        if record.field in seen:
            diagnostics.append(f"provenance_table[{record.field}]: duplicate field")
            continue
        seen.add(record.field)
        diagnostics.extend(validate_provenance_record(record))
    return tuple(diagnostics)


def check_fault_battery(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Run every fault battery scenario and require a named fail-closed outcome."""
    diagnostics: list[str] = []
    for scenario in FaultScenario:
        try:
            outcome = adapter.fault_outcome(scenario)
        except Exception as exc:
            diagnostics.append(f"fault_battery[{scenario.value}]: adapter raised {type(exc).__name__}: {exc}")
            continue
        if not isinstance(outcome, FaultOutcome):
            diagnostics.append(f"fault_battery[{scenario.value}]: outcome is not a FaultOutcome ({type(outcome).__name__})")
            continue
        if not outcome.failed_closed:
            diagnostics.append(f"fault_battery[{scenario.value}]: fault did not fail closed")
            continue
        if not _present(outcome.error_code):
            diagnostics.append(f"fault_battery[{scenario.value}]: fail-closed outcome lacked a named error code")
            continue
        if scenario is FaultScenario.MISSING_REQUIRED_CAPABILITY and outcome.error_code != MISSING_REQUIRED_CAPABILITY_ERROR_CODE:
            diagnostics.append(
                f"fault_battery[{scenario.value}]: expected error code {MISSING_REQUIRED_CAPABILITY_ERROR_CODE!r}, got {outcome.error_code!r}",
            )
    return tuple(diagnostics)


def check_edge_battery(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Run every edge battery scenario and require safe boundary behaviour."""
    diagnostics: list[str] = []
    for scenario in EdgeScenario:
        diagnostics.extend(_edge_scenario_diagnostics(adapter, scenario))
    return tuple(diagnostics)


def _edge_diagnostic(scenario: EdgeScenario, message: str) -> tuple[str, ...]:
    return (f"edge_battery[{scenario.value}]: {message}",)


def _empty_input_diagnostics(scenario: EdgeScenario, outcome: EdgeOutcome) -> tuple[str, ...]:
    if not _present(outcome.error_code):
        return _edge_diagnostic(scenario, "empty input must fail closed with a named error")
    if outcome.external_writes != 0:
        return _edge_diagnostic(scenario, "empty input must not perform external writes")
    return ()


def _boundary_size_diagnostics(scenario: EdgeScenario, outcome: EdgeOutcome) -> tuple[str, ...]:
    if _present(outcome.error_code):
        return _edge_diagnostic(scenario, f"boundary size rejected with {outcome.error_code!r}")
    if outcome.external_writes > 1:
        return _edge_diagnostic(scenario, "boundary size duplicated an external write")
    return ()


def _idempotency_diagnostics(scenario: EdgeScenario, outcome: EdgeOutcome) -> tuple[str, ...]:
    if not _present(outcome.idempotency_key):
        return _edge_diagnostic(scenario, "requires an idempotency key")
    if outcome.external_writes > 1:
        return _edge_diagnostic(scenario, "duplicated an external write")
    return ()


def _edge_scenario_diagnostics(adapter: AdapterUnderTest, scenario: EdgeScenario) -> tuple[str, ...]:
    try:
        outcome = adapter.edge_outcome(scenario)
    except Exception as exc:
        return _edge_diagnostic(scenario, f"adapter raised {type(exc).__name__}: {exc}")
    if not isinstance(outcome, EdgeOutcome):
        return _edge_diagnostic(scenario, f"outcome is not an EdgeOutcome ({type(outcome).__name__})")
    if scenario is EdgeScenario.EMPTY_INPUT:
        return _empty_input_diagnostics(scenario, outcome)
    if scenario is EdgeScenario.BOUNDARY_SIZE:
        return _boundary_size_diagnostics(scenario, outcome)
    return _idempotency_diagnostics(scenario, outcome)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def check_captured_wire_fixtures(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Replay captured-wire fixtures and require matching deterministic shapes."""
    fixtures = adapter.wire_fixtures
    if not fixtures:
        return ("captured_wire_fixtures: no fixtures supplied",)
    diagnostics: list[str] = []
    seen: set[str] = set()
    for fixture in fixtures:
        diagnostics.extend(_wire_fixture_diagnostics(adapter, fixture, seen))
    return tuple(diagnostics)


def _wire_fixture_diagnostics(
    adapter: AdapterUnderTest,
    fixture: WireFixture,
    seen: set[str],
) -> tuple[str, ...]:
    if not isinstance(fixture, WireFixture):
        return (f"captured_wire_fixtures: entry is not a WireFixture ({type(fixture).__name__})",)
    if not fixture.name.strip():
        return ("captured_wire_fixtures: fixture name must not be blank",)
    if fixture.name in seen:
        return (f"captured_wire_fixtures[{fixture.name}]: duplicate fixture name",)
    seen.add(fixture.name)
    try:
        first = adapter.replay_wire_fixture(fixture)
        second = adapter.replay_wire_fixture(fixture)
    except Exception as exc:
        return (f"captured_wire_fixtures[{fixture.name}]: replay raised {type(exc).__name__}: {exc}",)
    if not isinstance(first, WireReplayResult) or not isinstance(second, WireReplayResult):
        return (f"captured_wire_fixtures[{fixture.name}]: replay did not return WireReplayResult",)
    return _wire_replay_diagnostics(fixture, first, second)


def _wire_replay_diagnostics(
    fixture: WireFixture,
    first: WireReplayResult,
    second: WireReplayResult,
) -> tuple[str, ...]:
    diagnostics: list[str] = []
    expected_request = _canonical_json(fixture.request)
    expected_response = _canonical_json(fixture.response)
    first_request = _canonical_json(first.request)
    first_response = _canonical_json(first.response)
    second_request = _canonical_json(second.request)
    second_response = _canonical_json(second.response)
    if first_request != expected_request:
        diagnostics.append(f"captured_wire_fixtures[{fixture.name}]: request shape drifted from captured wire")
    if first_response != expected_response:
        diagnostics.append(f"captured_wire_fixtures[{fixture.name}]: response shape drifted from captured wire")
    if first_request != second_request or first_response != second_response:
        diagnostics.append(f"captured_wire_fixtures[{fixture.name}]: replay was not deterministic")
    return tuple(diagnostics)


def check_negative_controls(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Prove each kit component rejects a defect injected into a reference adapter."""
    base = contract_reference_adapter(adapter.manifest.port)
    controls = _negative_controls(base)
    diagnostics: list[str] = []
    for name, component, mutated in controls:
        try:
            _run_component(component, mutated)
        except ConformanceKitComponentError:
            continue
        diagnostics.append(f"negative_controls[{name}]: defect was not rejected by component {component.value!r}")
    return tuple(diagnostics)


def _negative_controls(base: AdapterUnderTest) -> tuple[tuple[str, KitComponent, AdapterUnderTest], ...]:
    events = list(base.governance_envelope.events)
    renamed_events = [replace(events[0], name=f"{events[0].name}.renamed"), *events[1:]]
    dropped_causal_events = [events[0], replace(events[1], causal_identifier=None), *events[2:]]
    derived_index = next(index for index, record in enumerate(base.provenance_table) if record.provenance_class is ProvenanceClass.DERIVED)
    collapsed_provenance = list(base.provenance_table)
    collapsed_provenance[derived_index] = replace(collapsed_provenance[derived_index], method=None)
    fixture = base.wire_fixtures[0]
    fault_outcomes = dict(base.fault_outcomes)
    fault_outcomes[FaultScenario.ADAPTER_EXCEPTION] = FaultOutcome(failed_closed=False, error_code="swallowed")
    edge_outcomes = dict(base.edge_outcomes)
    edge_outcomes[EdgeScenario.DUPLICATE_TRIGGER] = EdgeOutcome(idempotency_key="trigger-1", external_writes=2)
    wire_replays = dict(base.wire_replays)
    wire_replays[fixture.name] = WireReplayResult(request={"drifted": True}, response=fixture.response)
    return (
        (
            "capability-probe-overclaim",
            KitComponent.CAPABILITY_PROBE,
            replace(base, exercised_capabilities=base.exercised_capabilities[:-1]),
        ),
        (
            "governance-envelope-renamed-event",
            KitComponent.GOVERNANCE_ENVELOPE_DIFF,
            replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(renamed_events))),
        ),
        (
            "governance-envelope-dropped-causal-identifier",
            KitComponent.GOVERNANCE_ENVELOPE_DIFF,
            replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(dropped_causal_events))),
        ),
        (
            "provenance-collapse-derived",
            KitComponent.PROVENANCE_TABLE,
            replace(base, provenance_table=tuple(collapsed_provenance)),
        ),
        (
            "fault-swallow",
            KitComponent.FAULT_BATTERY,
            replace(base, fault_outcomes=fault_outcomes),
        ),
        (
            "edge-duplicate-external-write",
            KitComponent.EDGE_BATTERY,
            replace(base, edge_outcomes=edge_outcomes),
        ),
        (
            "wire-fixture-request-drift",
            KitComponent.CAPTURED_WIRE_FIXTURES,
            replace(base, wire_replays=wire_replays),
        ),
    )


COMPONENT_CHECKS: dict[KitComponent, Callable[[AdapterUnderTest], tuple[str, ...]]] = {
    KitComponent.CAPABILITY_PROBE: check_capability_probe,
    KitComponent.GOVERNANCE_ENVELOPE_DIFF: check_governance_envelope_diff,
    KitComponent.PROVENANCE_TABLE: check_provenance_table,
    KitComponent.FAULT_BATTERY: check_fault_battery,
    KitComponent.EDGE_BATTERY: check_edge_battery,
    KitComponent.CAPTURED_WIRE_FIXTURES: check_captured_wire_fixtures,
    KitComponent.NEGATIVE_CONTROLS: check_negative_controls,
}


def _run_component(component: KitComponent, adapter: AdapterUnderTest) -> None:
    diagnostics = COMPONENT_CHECKS[component](adapter)
    if diagnostics:
        raise ConformanceKitComponentError(component=component.value, diagnostics=diagnostics)


__all__ = [
    "COMPONENT_CHECKS",
    "canonical_diff",
    "check_capability_probe",
    "check_captured_wire_fixtures",
    "check_edge_battery",
    "check_fault_battery",
    "check_governance_envelope_diff",
    "check_negative_controls",
    "check_provenance_table",
    "validate_provenance_record",
]
