"""Unit tests for the versioned conformance kit runner and component checks."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any, cast

import pytest

from farna.core.capability_manifest import Port, port_contract, registered_ports
from farna.core.conformance_kit import (
    GOVERNANCE_AUDIT_EVENTS,
    GOVERNANCE_ENVELOPE_SCHEMA,
    GOVERNANCE_POLICY_DECISIONS,
    GOVERNANCE_PROVENANCE_LABELS,
    GOVERNANCE_REDACTION_MARKERS,
    KIT_COMPONENTS,
    KIT_CONTRACT_VERSION,
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    SEEDED_CONFORMANCE_CREDENTIAL,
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
    build_governance_envelope,
    canonical_diff,
    check_capability_probe,
    check_captured_wire_fixtures,
    check_edge_battery,
    check_fault_battery,
    check_governance_envelope_diff,
    check_negative_controls,
    check_provenance_table,
    check_redaction_and_credentials,
    contract_reference_adapter,
    contract_reference_envelope,
    evaluate_component,
    governance_envelope_diff,
    run_conformance_kit,
    validate_provenance_record,
)
from farna.core.conformance_kit.checks import (
    _NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC,
    COMPONENT_CHECKS,
    _negative_controls,
    _run_component,
)
from farna.core.conformance_kit.errors import ConformanceKitComponentError
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK


def _base_adapter() -> AdapterUnderTest:
    return contract_reference_adapter(Port.TRACKER)


def test_runner_executes_full_component_list() -> None:
    adapter = _base_adapter()
    result = run_conformance_kit(adapter)
    assert result.passed is True
    assert tuple(component.component for component in result.components) == KIT_COMPONENTS
    assert not result.failed_components
    assert result.kit_contract_version == KIT_CONTRACT_VERSION
    assert result.port == Port.TRACKER
    assert result.contract_version == adapter.manifest.contract_version
    assert result.adapter_identifier == adapter.manifest.adapter.identifier
    assert result.adapter_version == adapter.manifest.adapter.version
    assert result.adapter_digest == adapter.manifest.adapter.digest
    assert result.manifest_digest == adapter.manifest.manifest_digest
    assert result.kit_result_digest.startswith("sha256:")


def test_runner_result_digest_changes_with_recorded_result() -> None:
    result = run_conformance_kit(_base_adapter())
    altered = replace(result, adapter_digest="sha256:" + "e" * 64)
    assert altered.kit_result_digest != result.kit_result_digest


def test_runner_records_failing_components_and_diagnostics() -> None:
    base = _base_adapter()
    broken = replace(
        base,
        exercised_capabilities=base.exercised_capabilities[:-1],
        fault_outcomes={
            **base.fault_outcomes,
            FaultScenario.TIMEOUT: FaultOutcome(failed_closed=False, error_code="swallowed"),
        },
    )
    result = run_conformance_kit(broken)
    assert result.passed is False
    assert result.failed_components == (KitComponent.CAPABILITY_PROBE, KitComponent.FAULT_BATTERY)
    failing = [component for component in result.components if not component.passed]
    assert all(component.diagnostics for component in failing)


def test_evaluate_component_converts_unexpected_adapter_errors() -> None:
    base = _base_adapter()
    fixture = WireFixture(name="unserialisable", request={"value": object()}, response={"status": 200})
    replay = WireReplayResult(request=fixture.request, response=fixture.response)
    broken = replace(base, wire_fixtures=(fixture,), wire_replays={fixture.name: replay})
    diagnostics = evaluate_component(KitComponent.CAPTURED_WIRE_FIXTURES, broken)
    assert diagnostics
    assert "TypeError" in diagnostics[0]


def test_run_component_raises_named_error_when_diagnostics_present() -> None:
    base = _base_adapter()
    broken = replace(base, exercised_capabilities=base.exercised_capabilities[:-1])
    with pytest.raises(ConformanceKitComponentError) as exc_info:
        _run_component(KitComponent.CAPABILITY_PROBE, broken)
    assert exc_info.value.error_code == "conformance_kit.component_failed"
    assert exc_info.value.component == KitComponent.CAPABILITY_PROBE.value
    assert exc_info.value.diagnostics
    _run_component(KitComponent.CAPABILITY_PROBE, base)


def test_every_registered_port_reference_adapter_passes_kit() -> None:
    for port in registered_ports():
        result = run_conformance_kit(contract_reference_adapter(port))
        assert result.passed is True
        assert result.port == port
        component = next(item for item in result.components if item.component is KitComponent.GOVERNANCE_ENVELOPE_DIFF)
        assert component.passed is True
        assert not component.diagnostics


def test_build_governance_envelope_normalizes_only_event_declaration_order() -> None:
    events = tuple(port_contract(Port.TRACKER).governance_events)
    forward = build_governance_envelope(Port.TRACKER, events)
    reversed_order = build_governance_envelope(Port.TRACKER, tuple(reversed(events)))

    assert reversed_order == forward
    assert forward == contract_reference_envelope(Port.TRACKER)
    assert {event.event_type for event in forward.events} == {"governance"}
    assert forward.events[0].identifier == "tracker:event:00"
    assert forward.causal_order == forward.identifiers

    duplicated = build_governance_envelope(Port.TRACKER, (*events, events[0]))
    duplicated_diff = governance_envelope_diff(forward, duplicated)
    assert duplicated_diff
    assert any("events" in diagnostic for diagnostic in duplicated_diff)


def test_canonical_governance_envelope_diff_compares_every_field_without_normalizing() -> None:
    base = contract_reference_envelope(Port.TRACKER)
    assert not governance_envelope_diff(base, base)
    events = base.events
    renamed = (replace(events[0], name="renamed.event"), *events[1:])
    dropped = (events[0], replace(events[1], causal_identifier=None), *events[2:])
    reordered = (events[1], events[0], *events[2:])
    mutations = (
        (replace(base, schema="farna.governance-envelope/9.9"), "schema: expected"),
        (replace(base, events=renamed), "events[0].name"),
        (replace(base, events=(replace(events[0], event_type="adapter.private"), *events[1:])), "events[0].event_type"),
        (replace(base, events=dropped), "events[1].causal_identifier"),
        (replace(base, events=reordered), "events[0].identifier"),
        (replace(base, policy_decisions=("allow",)), "policy_decisions"),
        (replace(base, audit_events=("audit.event.recorded",)), "audit_events"),
        (replace(base, provenance_labels=base.provenance_labels[:-1]), "provenance_labels"),
        (replace(base, identifiers=base.identifiers[:-1]), "identifiers"),
        (replace(base, causal_order=(*base.causal_order[1:], base.causal_order[0])), "causal_order"),
        (replace(base, redaction_markers=("redacted",)), "redaction_markers"),
    )
    for mutated, expected_fragment in mutations:
        diagnostics = governance_envelope_diff(base, mutated)
        assert diagnostics
        assert any(expected_fragment in diagnostic for diagnostic in diagnostics)


def test_contract_reference_envelope_matches_port_contract() -> None:
    for port in registered_ports():
        envelope = contract_reference_envelope(port)
        expected_names = sorted(port_contract(port).governance_events)
        assert envelope.schema == GOVERNANCE_ENVELOPE_SCHEMA
        assert tuple(event.name for event in envelope.events) == tuple(expected_names)
        assert envelope.events[0].causal_identifier is None
        assert all(envelope.events[index].causal_identifier == envelope.events[index - 1].identifier for index in range(1, len(envelope.events)))
        assert envelope.identifiers == envelope.causal_order
        assert envelope.policy_decisions == GOVERNANCE_POLICY_DECISIONS
        assert envelope.audit_events == GOVERNANCE_AUDIT_EVENTS
        assert envelope.provenance_labels == GOVERNANCE_PROVENANCE_LABELS
        assert envelope.redaction_markers == GOVERNANCE_REDACTION_MARKERS


def test_canonical_diff_covers_dict_list_and_scalar_differences() -> None:
    assert not canonical_diff({"a": 1}, {"a": 1})
    missing = canonical_diff({"a": 1, "b": 2}, {"a": 1})
    assert missing == ("b: missing value (expected 2)",)
    unexpected = canonical_diff({"a": 1}, {"a": 1, "b": 2})
    assert unexpected == ("b: unexpected value 2",)
    nested = canonical_diff({"a": {"b": 1}}, {"a": {"b": 2}})
    assert nested == ("a.b: expected 1, got 2",)
    list_length = canonical_diff([1, 2], [1])
    assert list_length[0] == "expected 2 items, got 1"
    list_item = canonical_diff([1, 2], [1, 3], "items")
    assert list_item == ("items[1]: expected 2, got 3",)
    scalar = canonical_diff("left", "right")
    assert scalar == ("expected 'left', got 'right'",)


@pytest.mark.parametrize(
    ("record", "expected_fragment"),
    [
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.OBSERVED), None),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.DERIVED, method="m"), None),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.REPORTED, author="a"), None),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.UNAVAILABLE, reason="r"), None),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.OBSERVED, method="m"), "observed provenance must not carry"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.DERIVED), "derived provenance requires method"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.DERIVED, method=" "), "derived provenance requires method"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.DERIVED, method="m", author="a"), "derived provenance must not carry"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.REPORTED), "reported provenance requires author"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.REPORTED, author="a", reason="r"), "reported provenance must not carry"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.UNAVAILABLE), "unavailable provenance requires reason"),
        (FieldProvenance(field="x", provenance_class=ProvenanceClass.UNAVAILABLE, reason="r", method="m"), "unavailable provenance must not carry"),
    ],
    ids=[
        "observed",
        "derived",
        "reported",
        "unavailable",
        "observed-with-method",
        "derived-missing-method",
        "derived-blank-method",
        "derived-with-author",
        "reported-missing-author",
        "reported-with-reason",
        "unavailable-missing-reason",
        "unavailable-with-method",
    ],
)
def test_validate_provenance_record_enforces_class_evidence(
    record: FieldProvenance,
    expected_fragment: str | None,
) -> None:
    diagnostics = validate_provenance_record(record)
    if expected_fragment is None:
        assert not diagnostics
    else:
        assert len(diagnostics) == 1
        assert expected_fragment in diagnostics[0]


def test_validate_provenance_record_rejects_unknown_class() -> None:
    record = FieldProvenance(field="x", provenance_class=cast("Any", "invented"))
    diagnostics = validate_provenance_record(record)
    assert diagnostics == ("provenance_table[x]: unknown provenance class 'invented'",)


def test_provenance_table_check_rejects_zero_filled_missing_fact() -> None:
    base = _base_adapter()
    unavailable_index = next(index for index, record in enumerate(base.provenance_table) if record.provenance_class is ProvenanceClass.UNAVAILABLE)
    records = list(base.provenance_table)
    zero_filled_field = records[unavailable_index].field
    records[unavailable_index] = replace(
        records[unavailable_index],
        provenance_class=ProvenanceClass.OBSERVED,
        reason=None,
    )
    diagnostics = check_provenance_table(replace(base, provenance_table=tuple(records)))
    assert diagnostics == (f"provenance_table[{zero_filled_field}]: observed provenance must not zero-fill a missing fact",)
    unbacked_without_observation_context = replace(base, provenance_table=tuple(records), observed_fields=None)
    unbacked_diagnostics = check_provenance_table(unbacked_without_observation_context)
    assert f"provenance_table[{zero_filled_field}]: observed provenance requires observed_fields backing" in unbacked_diagnostics
    assert "provenance_table[event.name]: observed provenance requires observed_fields backing" in unbacked_diagnostics
    assert len(unbacked_diagnostics) == 2
    backed = replace(
        base,
        provenance_table=tuple(records),
        observed_fields=(*(base.observed_fields or ()), zero_filled_field),
    )
    assert not check_provenance_table(backed)


def test_provenance_table_check_rejects_empty_malformed_and_duplicate_records() -> None:
    base = _base_adapter()
    assert not check_provenance_table(base)
    assert check_provenance_table(replace(base, provenance_table=())) == ("provenance_table: no provenance records supplied",)
    malformed = replace(base, provenance_table=(cast("Any", "not-a-record"),))
    assert "not a FieldProvenance" in check_provenance_table(malformed)[0]
    blank = replace(base, provenance_table=(FieldProvenance(field=" ", provenance_class=ProvenanceClass.OBSERVED),))
    assert check_provenance_table(blank) == ("provenance_table: field name must not be blank",)
    duplicate = FieldProvenance(field="event.name", provenance_class=ProvenanceClass.OBSERVED)
    duplicated = replace(base, provenance_table=(duplicate, duplicate))
    assert check_provenance_table(duplicated) == ("provenance_table[event.name]: duplicate field",)


def test_governance_envelope_check_rejects_non_envelope_and_drift() -> None:
    base = _base_adapter()
    assert not check_governance_envelope_diff(base)
    bad_type = replace(base, governance_envelope=cast("Any", object()))
    assert "expected GovernanceEnvelope" in check_governance_envelope_diff(bad_type)[0]
    envelope = base.governance_envelope
    events = list(envelope.events)
    renamed = list(events)
    renamed[0] = replace(renamed[0], name="wrong.event")
    diagnostics = check_governance_envelope_diff(replace(base, governance_envelope=replace(envelope, events=tuple(renamed))))
    assert "events[0].name: expected" in diagnostics[0]
    dropped = list(events)
    dropped[1] = replace(dropped[1], causal_identifier=None)
    diagnostics = check_governance_envelope_diff(
        replace(base, governance_envelope=replace(envelope, events=tuple(dropped))),
    )
    assert any("causal_identifier" in diagnostic for diagnostic in diagnostics)


@pytest.mark.parametrize(
    ("mutated_outcomes", "expected_fragment"),
    [
        ({}, "adapter raised KeyError"),
        ({FaultScenario.TIMEOUT: cast("Any", "bad")}, "not a FaultOutcome"),
        ({FaultScenario.TIMEOUT: FaultOutcome(failed_closed=False, error_code="swallowed")}, "did not fail closed"),
        ({FaultScenario.TIMEOUT: FaultOutcome(failed_closed=True, error_code=None)}, "lacked a named error code"),
        ({FaultScenario.TIMEOUT: FaultOutcome(failed_closed=True, error_code=" ")}, "lacked a named error code"),
        (
            {
                FaultScenario.MISSING_REQUIRED_CAPABILITY: FaultOutcome(
                    failed_closed=True,
                    error_code="wrong.code",
                ),
            },
            f"expected error code {MISSING_REQUIRED_CAPABILITY_ERROR_CODE!r}",
        ),
    ],
)
def test_fault_battery_rejects_faults_that_do_not_fail_closed(
    mutated_outcomes: dict[FaultScenario, Any],
    expected_fragment: str,
) -> None:
    base = _base_adapter()
    fault_outcomes: dict[FaultScenario, Any] = dict(base.fault_outcomes)
    if mutated_outcomes:
        fault_outcomes.update(mutated_outcomes)
    else:
        fault_outcomes.pop(FaultScenario.TIMEOUT)
    broken = replace(base, fault_outcomes=fault_outcomes)
    diagnostics = check_fault_battery(broken)
    assert any(expected_fragment in diagnostic for diagnostic in diagnostics)


@pytest.mark.parametrize(
    ("scenario", "outcome", "expected_fragment"),
    [
        (EdgeScenario.EMPTY_INPUT, EdgeOutcome(error_code=None, external_writes=0), "must fail closed"),
        (EdgeScenario.EMPTY_INPUT, EdgeOutcome(error_code="empty", external_writes=1), "must not perform external writes"),
        (EdgeScenario.BOUNDARY_SIZE, EdgeOutcome(error_code="refused"), "boundary size rejected"),
        (EdgeScenario.BOUNDARY_SIZE, EdgeOutcome(external_writes=2), "boundary size duplicated"),
        (EdgeScenario.DUPLICATE_TRIGGER, EdgeOutcome(idempotency_key=None, external_writes=1), "requires an idempotency key"),
        (EdgeScenario.DUPLICATE_TRIGGER, EdgeOutcome(idempotency_key="idem", external_writes=2), "duplicated an external write"),
        (EdgeScenario.RETRY, EdgeOutcome(idempotency_key=" ", external_writes=1), "requires an idempotency key"),
        (EdgeScenario.REPLAY, cast("Any", "bad"), "not an EdgeOutcome"),
    ],
    ids=[
        "empty-without-error",
        "empty-with-write",
        "boundary-refused",
        "boundary-duplicated",
        "duplicate-missing-key",
        "duplicate-external-write",
        "retry-blank-key",
        "replay-malformed",
    ],
)
def test_edge_battery_rejects_unsafe_outcomes(
    scenario: EdgeScenario,
    outcome: Any,
    expected_fragment: str,
) -> None:
    base = _base_adapter()
    edge_outcomes: dict[EdgeScenario, Any] = dict(base.edge_outcomes)
    edge_outcomes[scenario] = outcome
    broken = replace(base, edge_outcomes=edge_outcomes)
    diagnostics = check_edge_battery(broken)
    assert any(expected_fragment in diagnostic for diagnostic in diagnostics)


def test_edge_battery_reports_missing_scenario() -> None:
    base = _base_adapter()
    edge_outcomes = dict(base.edge_outcomes)
    edge_outcomes.pop(EdgeScenario.RETRY)
    diagnostics = check_edge_battery(replace(base, edge_outcomes=edge_outcomes))
    assert any("adapter raised KeyError" in diagnostic for diagnostic in diagnostics)


class _AlternatingReplays(Mapping[str, WireReplayResult]):
    def __init__(self, results: tuple[WireReplayResult, ...]) -> None:
        self._results = results
        self._index = 0

    def __getitem__(self, key: str) -> WireReplayResult:
        result = self._results[self._index]
        self._index = min(self._index + 1, len(self._results) - 1)
        return result

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def _wire_fixture() -> WireFixture:
    return WireFixture(name="fixture-1", request={"path": "/a"}, response={"status": 200})


def test_captured_wire_fixtures_check_rejects_missing_and_malformed_entries() -> None:
    base = _base_adapter()
    assert not check_captured_wire_fixtures(base)
    assert check_captured_wire_fixtures(replace(base, wire_fixtures=())) == ("captured_wire_fixtures: no fixtures supplied",)
    malformed = replace(base, wire_fixtures=(cast("Any", "not-a-fixture"),))
    assert "not a WireFixture" in check_captured_wire_fixtures(malformed)[0]
    blank = WireFixture(name=" ", request={}, response={})
    assert check_captured_wire_fixtures(replace(base, wire_fixtures=(blank,))) == ("captured_wire_fixtures: fixture name must not be blank",)
    fixture = _wire_fixture()
    replay = WireReplayResult(request=fixture.request, response=fixture.response)
    duplicated = replace(
        base,
        wire_fixtures=(fixture, fixture),
        wire_replays={fixture.name: replay},
    )
    assert check_captured_wire_fixtures(duplicated) == ("captured_wire_fixtures[fixture-1]: duplicate fixture name",)


def test_captured_wire_fixtures_check_rejects_replay_errors_and_drift() -> None:
    base = _base_adapter()
    fixture = _wire_fixture()
    missing = replace(base, wire_fixtures=(fixture,), wire_replays={})
    diagnostics = check_captured_wire_fixtures(missing)
    assert any("replay raised KeyError" in diagnostic for diagnostic in diagnostics)
    bad_result = replace(base, wire_fixtures=(fixture,), wire_replays={fixture.name: cast("Any", "bad")})
    diagnostics = check_captured_wire_fixtures(bad_result)
    assert any("did not return WireReplayResult" in diagnostic for diagnostic in diagnostics)
    drifted_request = WireReplayResult(request={"path": "/other"}, response=fixture.response)
    diagnostics = check_captured_wire_fixtures(
        replace(base, wire_fixtures=(fixture,), wire_replays={fixture.name: drifted_request}),
    )
    assert diagnostics == ("captured_wire_fixtures[fixture-1]: request shape drifted from captured wire",)
    drifted_response = WireReplayResult(request=fixture.request, response={"status": 500})
    diagnostics = check_captured_wire_fixtures(
        replace(base, wire_fixtures=(fixture,), wire_replays={fixture.name: drifted_response}),
    )
    assert diagnostics == ("captured_wire_fixtures[fixture-1]: response shape drifted from captured wire",)
    first = WireReplayResult(request=fixture.request, response=fixture.response)
    second = WireReplayResult(request=fixture.request, response={"status": 500})
    nondeterministic = replace(
        base,
        wire_fixtures=(fixture,),
        wire_replays=_AlternatingReplays((first, second)),
    )
    diagnostics = check_captured_wire_fixtures(nondeterministic)
    assert diagnostics == ("captured_wire_fixtures[fixture-1]: replay was not deterministic",)


def test_negative_controls_component_passes_for_reference_adapter() -> None:
    assert not check_negative_controls(_base_adapter())


def test_negative_controls_component_detects_a_control_that_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_adapter()
    monkeypatch.setattr(
        "farna.core.conformance_kit.checks._negative_controls",
        lambda reference: (("noop-control", KitComponent.CAPABILITY_PROBE, reference),),
    )
    diagnostics = check_negative_controls(base)
    assert diagnostics == ("negative_controls[noop-control]: defect was not rejected by component 'capability_probe'",)


def test_capability_probe_check_reports_named_failure() -> None:
    base = _base_adapter()
    assert not check_capability_probe(base)
    broken = replace(base, exercised_capabilities=base.exercised_capabilities[:-1])
    diagnostics = check_capability_probe(broken)
    assert len(diagnostics) == 1
    assert "capability_probe: capability_manifest.capability_probe_mismatch" in diagnostics[0]


def test_governance_envelope_canonical_shape_is_json_serialisable() -> None:
    canonical = GovernanceEnvelope(
        schema=GOVERNANCE_ENVELOPE_SCHEMA,
        events=(),
        policy_decisions=(),
        audit_events=(),
        provenance_labels=(),
        identifiers=(),
        causal_order=(),
        redaction_markers=(),
    ).to_canonical()
    assert not canonical["events"]
    assert canonical["schema"] == GOVERNANCE_ENVELOPE_SCHEMA


def test_negative_control_expected_diagnostic_map_covers_every_control() -> None:
    control_names = {name for name, _component, _mutated in _negative_controls(_base_adapter())}
    assert set(_NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC) == control_names
    for name, expected in _NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC.items():
        assert expected.strip(), f"empty expected diagnostic for {name}"


def test_negative_controls_cover_every_conf_02_violation_with_named_diagnostics() -> None:
    base = _base_adapter()
    controls = _negative_controls(base)
    assert {name for name, _component, _mutated in controls} == set(_NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC)
    for name, component, mutated in controls:
        result = run_conformance_kit(mutated)
        assert result.passed is False
        component_result = next(result_component for result_component in result.components if result_component.component is component)
        assert component_result.passed is False
        assert component_result.diagnostics
        expected = _NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC[name]
        assert any(expected in diagnostic for diagnostic in component_result.diagnostics)


def test_each_negative_control_detects_a_kit_component_that_cannot_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_adapter()
    controls = _negative_controls(base)
    for name, component, _mutated in controls:
        blind_checks = dict(COMPONENT_CHECKS)
        blind_checks[component] = lambda _adapter: ()
        with monkeypatch.context() as context:
            context.setattr("farna.core.conformance_kit.checks.COMPONENT_CHECKS", blind_checks)
            diagnostics = check_negative_controls(base)
        assert any(f"negative_controls[{name}]" in diagnostic and "defect was not rejected" in diagnostic for diagnostic in diagnostics)


def test_negative_controls_detect_a_component_rejecting_for_the_wrong_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_adapter()
    monkeypatch.setattr(
        "farna.core.conformance_kit.checks._negative_controls",
        lambda reference: (("capability-probe-overclaim", KitComponent.CAPABILITY_PROBE, reference),),
    )
    blind_checks = dict(COMPONENT_CHECKS)
    blind_checks[KitComponent.CAPABILITY_PROBE] = lambda _adapter: ("some unrelated diagnostic",)
    monkeypatch.setattr("farna.core.conformance_kit.checks.COMPONENT_CHECKS", blind_checks)
    diagnostics = check_negative_controls(base)
    assert diagnostics == ("negative_controls[capability-probe-overclaim]: rejected by component 'capability_probe' without expected diagnostic 'capability_manifest.capability_probe_mismatch'",)


def test_negative_controls_report_a_component_check_that_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_adapter()
    monkeypatch.setattr(
        "farna.core.conformance_kit.checks._negative_controls",
        lambda reference: (("unmapped-control", KitComponent.CAPABILITY_PROBE, reference),),
    )

    def crash(_adapter: AdapterUnderTest) -> tuple[str, ...]:
        raise RuntimeError("control crash")

    blind_checks = dict(COMPONENT_CHECKS)
    blind_checks[KitComponent.CAPABILITY_PROBE] = crash
    monkeypatch.setattr("farna.core.conformance_kit.checks.COMPONENT_CHECKS", blind_checks)
    diagnostics = check_negative_controls(base)
    assert diagnostics == ("negative_controls[unmapped-control]: component 'capability_probe' raised RuntimeError: control crash",)


def test_negative_controls_reject_a_rejection_without_a_mapped_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_adapter()
    monkeypatch.setattr(
        "farna.core.conformance_kit.checks._negative_controls",
        lambda reference: (("unmapped-control", KitComponent.CAPABILITY_PROBE, reference),),
    )
    blind_checks = dict(COMPONENT_CHECKS)
    blind_checks[KitComponent.CAPABILITY_PROBE] = lambda _adapter: ("component rejected the claim",)
    monkeypatch.setattr("farna.core.conformance_kit.checks.COMPONENT_CHECKS", blind_checks)
    diagnostics = check_negative_controls(base)
    assert diagnostics == ("negative_controls[unmapped-control]: rejected by component 'capability_probe' but the control has no mapped expected diagnostic",)


def test_redaction_and_credential_check_passes_for_reference_adapter() -> None:
    assert not check_redaction_and_credentials(_base_adapter())


def test_redaction_check_accepts_non_secret_bearer_prose_and_redaction_markers() -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(
        events[0],
        event_type=(f"Bearer Authentication required; Bearer Token missing; Bearer redacted; Bearer tombstone; Bearer [redacted]; Bearer (tombstone); Bearer {SENSITIVE_VALUE_MASK}."),
    )
    outcomes = dict(base.fault_outcomes)
    outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail="Auth failed: Bearer token missing; connect to https://user:redacted@example.invalid",
    )
    benign = replace(
        base,
        governance_envelope=replace(base.governance_envelope, events=tuple(events)),
        fault_outcomes=outcomes,
    )
    assert not check_redaction_and_credentials(benign)


def test_redaction_check_rejects_opaque_bearer_token_shape() -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], event_type="Bearer abcdef1234567890")
    broken = replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(events)))
    diagnostics = check_redaction_and_credentials(broken)
    assert any("governance_envelope.events[0].event_type" in diagnostic for diagnostic in diagnostics)


@pytest.mark.parametrize(
    "token",
    ["abcdefghijklmnopqrstuvwxyzabcdef", "ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEF"],
    ids=["lowercase-letters", "uppercase-letters"],
)
def test_redaction_check_rejects_long_all_letter_bearer_token(token: str) -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], event_type=f"Bearer {token}")
    broken = replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(events)))
    diagnostics = check_redaction_and_credentials(broken)
    assert diagnostics == ("redaction_and_credential[governance_envelope.events[0].event_type]: credential material was not redacted",)


def test_redaction_check_rejects_bearer_token_matching_credential_format() -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], event_type="Bearer sk-" + "a" * 24)
    broken = replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(events)))
    diagnostics = check_redaction_and_credentials(broken)
    assert any("governance_envelope.events[0].event_type" in diagnostic for diagnostic in diagnostics)


@pytest.mark.parametrize(
    "credential",
    [
        "ghp_" + "a" * 20 + "redacted" + "a" * 12,
        "ghp_" + "a" * 18 + "tombstone" + "a" * 10,
        "sk-" + "a" * 10 + "redacted" + "a" * 2,
        "ghp_" + "a" * 20 + "REDACTED" + "a" * 12,
        "ghp_" + "Tombstone" + "a" * 28,
        "sk-ant-" + "a" * 6 + "-redacted-" + "a" * 6,
        "sk-" + "a" * 10 + "tombstone" + "a" * 2,
    ],
    ids=[
        "ghp-redacted-middle",
        "ghp-tombstone-middle",
        "sk-redacted-middle",
        "ghp-uppercase-redacted",
        "ghp-tombstone-after-prefix",
        "anthropic-hyphen-delimited-redacted",
        "sk-tombstone-middle",
    ],
)
def test_redaction_check_rejects_credential_with_redaction_marker_substring(credential: str) -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], event_type=f"leaked {credential} in event")
    broken = replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(events)))
    diagnostics = check_redaction_and_credentials(broken)
    assert diagnostics == ("redaction_and_credential[governance_envelope.events[0].event_type]: credential material was not redacted",)


def test_redaction_check_rejects_unredacted_connection_string_password() -> None:
    base = _base_adapter()
    outcomes = dict(base.fault_outcomes)
    outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail="connect to https://user:supersecret@example.invalid",
    )
    broken = replace(base, fault_outcomes=outcomes)
    diagnostics = check_redaction_and_credentials(broken)
    assert any("fault_outcomes.adapter_exception.detail" in diagnostic for diagnostic in diagnostics)


def test_redaction_check_rejects_credential_in_event_field() -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], event_type=f"Bearer {SEEDED_CONFORMANCE_CREDENTIAL}")
    broken = replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(events)))
    diagnostics = check_redaction_and_credentials(broken)
    assert diagnostics == ("redaction_and_credential[governance_envelope.events[0].event_type]: credential material was not redacted",)


def test_redaction_check_rejects_credential_in_error_message() -> None:
    base = _base_adapter()
    outcomes = dict(base.fault_outcomes)
    outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail=f"adapter failed presenting {SEEDED_CONFORMANCE_CREDENTIAL}",
    )
    broken = replace(base, fault_outcomes=outcomes)
    diagnostics = check_redaction_and_credentials(broken)
    assert diagnostics == ("redaction_and_credential[fault_outcomes.adapter_exception.detail]: credential material was not redacted",)


def test_redaction_check_detects_credential_pattern_without_a_seeded_secret() -> None:
    base = _base_adapter()
    events = list(base.governance_envelope.events)
    events[0] = replace(events[0], identifier="sk-" + "a" * 24)
    broken = replace(
        base,
        governance_envelope=replace(base.governance_envelope, events=tuple(events)),
        seeded_credentials=(),
    )
    diagnostics = check_redaction_and_credentials(broken)
    assert any("governance_envelope.events[0].identifier" in diagnostic for diagnostic in diagnostics)


def test_redaction_check_skips_malformed_payload_entries() -> None:
    base = _base_adapter()
    broken = replace(
        base,
        governance_envelope=cast("Any", object()),
        fault_outcomes={FaultScenario.TIMEOUT: cast("Any", "bad")},
        edge_outcomes={EdgeScenario.RETRY: cast("Any", "bad")},
        provenance_table=(cast("Any", "bad"),),
        wire_fixtures=(cast("Any", "bad"),),
        wire_replays={"bad": cast("Any", "bad")},
    )
    assert not check_redaction_and_credentials(broken)
