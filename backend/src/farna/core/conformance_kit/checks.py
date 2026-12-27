"""Component checks executed by the versioned adapter conformance kit."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from farna.core.capability_manifest import CapabilityManifestError
from farna.core.capability_manifest.conformance import run_capability_probe
from farna.core.conformance_kit.contracts import (
    GOVERNANCE_REDACTION_MARKERS,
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
    contract_reference_adapter,
    contract_reference_envelope,
)
from farna.core.conformance_kit.errors import ConformanceKitComponentError
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK, mask_secret_values_in_text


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


def governance_envelope_diff(expected: GovernanceEnvelope, actual: GovernanceEnvelope) -> tuple[str, ...]:
    """Return the path-qualified canonical diff between two governance envelopes.

    Every canonical envelope field is compared exactly and in order: schema, event
    identifiers, names, types and causal identifiers, policy decisions, audit
    events, provenance labels, identifiers, causal order and redaction markers.
    Nothing is sorted, deduplicated or omitted at diff time. The only normalization
    happens when an envelope is built from supplied event names (see
    ``build_governance_envelope``), so a real difference between two bindings is
    always recorded.
    """
    return canonical_diff(expected.to_canonical(), actual.to_canonical())


def check_governance_envelope_diff(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Diff the adapter governance envelope against the canonical port envelope."""
    actual = adapter.governance_envelope
    if not isinstance(actual, GovernanceEnvelope):
        return (f"governance_envelope_diff: expected GovernanceEnvelope, got {type(actual).__name__}",)
    expected = contract_reference_envelope(adapter.manifest.port)
    return governance_envelope_diff(expected, actual)


def check_provenance_table(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Validate the per-field provenance table supplied by the adapter."""
    records = adapter.provenance_table
    if not records:
        return ("provenance_table: no provenance records supplied",)
    diagnostics: list[str] = []
    seen: set[str] = set()
    observed_fields = adapter.observed_fields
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
        diagnostics.extend(_observed_backing_diagnostics(record, observed_fields))
        diagnostics.extend(validate_provenance_record(record))
    return tuple(diagnostics)


def _observed_backing_diagnostics(
    record: FieldProvenance,
    observed_fields: tuple[str, ...] | None,
) -> tuple[str, ...]:
    if record.provenance_class is not ProvenanceClass.OBSERVED:
        return ()
    if observed_fields is None:
        return _provenance_error(record.field, "observed provenance requires observed_fields backing")
    if record.field in observed_fields:
        return ()
    return _provenance_error(record.field, "observed provenance must not zero-fill a missing fact")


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


def _iter_string_fields(value: Any, path: str) -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key in sorted(value, key=lambda item: str(item)):
            child = f"{path}.{key}" if path else str(key)
            yield from _iter_string_fields(value[key], child)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            child = f"{path}[{index}]" if path else f"[{index}]"
            yield from _iter_string_fields(item, child)


_BEARER_MENTION_PATTERN = re.compile(r"(?i)Bearer\s+([^\s\"'}]+)")
# Characters that can be part of a credential-bearing token. A redaction marker
# is only blanked when it stands as a WHOLE token bounded by non-token
# characters, never when it is a substring of a credential-shaped value (e.g.
# ``ghp_<20>redacted<12>``), so the canonical secret-value patterns still see
# the full credential and mask it. Keep this a superset of the body character
# classes in ``farna.credential_redaction.SECRET_VALUE_PATTERNS`` so a future
# pattern cannot silently embed a marker substring.
_REDACTION_MARKER_TOKEN_CHARS = r"A-Za-z0-9_.\-/\+="
_REDACTION_PLACEHOLDER_PATTERN = re.compile(
    rf"(?<![{_REDACTION_MARKER_TOKEN_CHARS}])(?:" + "|".join(re.escape(marker) for marker in GOVERNANCE_REDACTION_MARKERS) + rf")(?![{_REDACTION_MARKER_TOKEN_CHARS}])",
    re.IGNORECASE,
)
_BEARER_LIKE_TOKEN_MIN_LENGTH = 16


_REDACTION_PLACEHOLDER_WRAPPERS = ".,;:()[]{}\"'`"


def _is_redaction_placeholder(value: str) -> bool:
    cleaned = value.strip(_REDACTION_PLACEHOLDER_WRAPPERS)
    return cleaned.lower() in {marker.lower() for marker in GOVERNANCE_REDACTION_MARKERS} or cleaned == SENSITIVE_VALUE_MASK


def _is_benign_bearer_token(token: str) -> bool:
    if _is_redaction_placeholder(token):
        return True
    cleaned = token.strip(_REDACTION_PLACEHOLDER_WRAPPERS)
    if mask_secret_values_in_text(cleaned) != cleaned:
        return False
    return len(cleaned) < _BEARER_LIKE_TOKEN_MIN_LENGTH


def _strip_benign_redaction_placeholders(text: str) -> str:
    """Blank already-redacted placeholders and short ordinary Bearer prose words.

    Only a known redaction marker standing as a whole token (optionally wrapped
    in punctuation) or a short word below the opaque-token threshold is treated
    as benign. A marker embedded inside a credential-shaped token is left
    intact for the canonical secret-value patterns, and any longer Bearer token
    is left for those patterns too, so an opaque credential cannot hide behind
    prose-like spelling.
    """

    def _bearer(match: re.Match[str]) -> str:
        return "BearerX" if _is_benign_bearer_token(match.group(1)) else match.group(0)

    scrubbed = _BEARER_MENTION_PATTERN.sub(_bearer, text)
    scrubbed = _REDACTION_PLACEHOLDER_PATTERN.sub("", scrubbed)
    return scrubbed.replace(SENSITIVE_VALUE_MASK, "")


def _redaction_payload(adapter: AdapterUnderTest) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    envelope = adapter.governance_envelope
    if isinstance(envelope, GovernanceEnvelope):
        payload["governance_envelope"] = envelope.to_canonical()
    payload["fault_outcomes"] = {scenario.value: {"error_code": outcome.error_code, "detail": outcome.detail} for scenario, outcome in adapter.fault_outcomes.items() if isinstance(outcome, FaultOutcome)}
    payload["edge_outcomes"] = {
        scenario.value: {
            "error_code": outcome.error_code,
            "idempotency_key": outcome.idempotency_key,
            "detail": outcome.detail,
        }
        for scenario, outcome in adapter.edge_outcomes.items()
        if isinstance(outcome, EdgeOutcome)
    }
    payload["provenance_table"] = [
        {
            "field": record.field,
            "method": record.method,
            "author": record.author,
            "reason": record.reason,
        }
        for record in adapter.provenance_table
        if isinstance(record, FieldProvenance)
    ]
    payload["wire_fixtures"] = [{"name": fixture.name, "request": fixture.request, "response": fixture.response} for fixture in adapter.wire_fixtures if isinstance(fixture, WireFixture)]
    payload["wire_replays"] = {name: {"request": replay.request, "response": replay.response} for name, replay in adapter.wire_replays.items() if isinstance(replay, WireReplayResult)}
    return payload


def _has_credential_material(text: str, seeded_credentials: tuple[str, ...]) -> bool:
    if any(secret and secret in text for secret in seeded_credentials):
        return True
    scrubbed = _strip_benign_redaction_placeholders(text)
    return mask_secret_values_in_text(scrubbed) != scrubbed


def check_redaction_and_credentials(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Reject an adapter that leaks credential material into any output field."""
    diagnostics: list[str] = []
    for path, text in _iter_string_fields(_redaction_payload(adapter), ""):
        if _has_credential_material(text, adapter.seeded_credentials):
            diagnostics.append(f"redaction_and_credential[{path}]: credential material was not redacted")
    return tuple(diagnostics)


def check_negative_controls(adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Prove each kit component rejects a defect injected into a reference adapter."""
    base = contract_reference_adapter(adapter.manifest.port)
    controls = _negative_controls(base)
    diagnostics: list[str] = []
    for name, component, mutated in controls:
        try:
            _run_component(component, mutated)
        except ConformanceKitComponentError as exc:
            expected = _NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC.get(name)
            if expected is None:
                diagnostics.append(
                    f"negative_controls[{name}]: rejected by component {component.value!r} but the control has no mapped expected diagnostic",
                )
            elif not any(expected in diagnostic for diagnostic in exc.diagnostics):
                diagnostics.append(
                    f"negative_controls[{name}]: rejected by component {component.value!r} without expected diagnostic {expected!r}",
                )
            continue
        except Exception as exc:
            diagnostics.append(f"negative_controls[{name}]: component {component.value!r} raised {type(exc).__name__}: {exc}")
            continue
        diagnostics.append(f"negative_controls[{name}]: defect was not rejected by component {component.value!r}")
    return tuple(diagnostics)


_NEGATIVE_CONTROL_EXPECTED_DIAGNOSTIC: dict[str, str] = {
    "capability-probe-overclaim": "capability_manifest.capability_probe_mismatch",
    "governance-envelope-renamed-event": "events[0].name",
    "governance-envelope-dropped-causal-identifier": "events[1].causal_identifier",
    "governance-envelope-reordered-causal-records": "events[0].identifier",
    "provenance-zero-filled-missing-fact": "must not zero-fill",
    "provenance-collapse-derived": "derived provenance requires method",
    "redaction-credential-leak-event-field": "events[0].event_type",
    "redaction-credential-leak-error-message": "fault_outcomes.adapter_exception.detail",
    "fault-swallow": "did not fail closed",
    "edge-duplicate-external-write": "duplicated an external write",
    "wire-fixture-request-drift": "request shape drifted from captured wire",
}


def _negative_controls(base: AdapterUnderTest) -> tuple[tuple[str, KitComponent, AdapterUnderTest], ...]:
    events = list(base.governance_envelope.events)
    renamed_events = [replace(events[0], name=f"{events[0].name}.renamed"), *events[1:]]
    dropped_causal_events = [events[0], replace(events[1], causal_identifier=None), *events[2:]]
    reordered_envelope = replace(
        base.governance_envelope,
        events=(events[1], events[0], *events[2:]),
        causal_order=(
            base.governance_envelope.causal_order[1],
            base.governance_envelope.causal_order[0],
            *base.governance_envelope.causal_order[2:],
        ),
    )
    unavailable_index = next(index for index, record in enumerate(base.provenance_table) if record.provenance_class is ProvenanceClass.UNAVAILABLE)
    zero_filled_provenance = list(base.provenance_table)
    zero_filled_provenance[unavailable_index] = replace(
        zero_filled_provenance[unavailable_index],
        provenance_class=ProvenanceClass.OBSERVED,
        reason=None,
    )
    derived_index = next(index for index, record in enumerate(base.provenance_table) if record.provenance_class is ProvenanceClass.DERIVED)
    collapsed_provenance = list(base.provenance_table)
    collapsed_provenance[derived_index] = replace(collapsed_provenance[derived_index], method=None)
    seeded_credential = base.seeded_credentials[0] if base.seeded_credentials else SEEDED_CONFORMANCE_CREDENTIAL
    leaked_event_fields = list(events)
    leaked_event_fields[0] = replace(leaked_event_fields[0], event_type=f"Bearer {seeded_credential}")
    leaking_error_outcomes = dict(base.fault_outcomes)
    leaking_error_outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        base.fault_outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail=f"adapter failed while presenting token {seeded_credential}",
    )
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
            "governance-envelope-reordered-causal-records",
            KitComponent.GOVERNANCE_ENVELOPE_DIFF,
            replace(base, governance_envelope=reordered_envelope),
        ),
        (
            "provenance-zero-filled-missing-fact",
            KitComponent.PROVENANCE_TABLE,
            replace(base, provenance_table=tuple(zero_filled_provenance)),
        ),
        (
            "provenance-collapse-derived",
            KitComponent.PROVENANCE_TABLE,
            replace(base, provenance_table=tuple(collapsed_provenance)),
        ),
        (
            "redaction-credential-leak-event-field",
            KitComponent.REDACTION_AND_CREDENTIAL,
            replace(base, governance_envelope=replace(base.governance_envelope, events=tuple(leaked_event_fields))),
        ),
        (
            "redaction-credential-leak-error-message",
            KitComponent.REDACTION_AND_CREDENTIAL,
            replace(base, fault_outcomes=leaking_error_outcomes),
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
    KitComponent.REDACTION_AND_CREDENTIAL: check_redaction_and_credentials,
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
    "check_redaction_and_credentials",
    "governance_envelope_diff",
    "validate_provenance_record",
]
