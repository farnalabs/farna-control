"""Closed contracts for the versioned adapter conformance kit."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from farna.core.capability_manifest import (
    CURRENT_KIT_CONTRACT_VERSION,
    CapabilityManifest,
    Port,
    contract_reference_manifest,
    port_contract,
)
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY
from farna.provenance_classes import PROVENANCE_CLASS_LABELS, ProvenanceClass

KIT_CONTRACT_VERSION = CURRENT_KIT_CONTRACT_VERSION
GOVERNANCE_ENVELOPE_SCHEMA = "farna.governance-envelope/1.0"
GOVERNANCE_POLICY_DECISIONS = ("allow", "deny")
GOVERNANCE_AUDIT_EVENTS = ("audit.event.recorded", "audit.policy_decision.recorded")
GOVERNANCE_PROVENANCE_LABELS = PROVENANCE_CLASS_LABELS
GOVERNANCE_REDACTION_MARKERS = ("redacted", "tombstone")
MISSING_REQUIRED_CAPABILITY_ERROR_CODE = REFUSAL_MISSING_REQUIRED_CAPABILITY
# Seeded credential value carried by the contract reference adapter so negative
# controls and registration proofs can assert it never persists in adapter output.
# Built at runtime so the compiled module never embeds a contiguous token
# literal that secret scanners flag in __pycache__ bytecode.
_SEEDED_CREDENTIAL_PREFIX = "ghp_"
_SEEDED_CREDENTIAL_LENGTH = 36
SEEDED_CONFORMANCE_CREDENTIAL = _SEEDED_CREDENTIAL_PREFIX + "s" * _SEEDED_CREDENTIAL_LENGTH


class KitComponent(StrEnum):
    """The closed component list every conformance kit run executes."""

    CAPABILITY_PROBE = "capability_probe"
    GOVERNANCE_ENVELOPE_DIFF = "governance_envelope_diff"
    PROVENANCE_TABLE = "provenance_table"
    FAULT_BATTERY = "fault_battery"
    EDGE_BATTERY = "edge_battery"
    CAPTURED_WIRE_FIXTURES = "captured_wire_fixtures"
    REDACTION_AND_CREDENTIAL = "redaction_and_credential"
    NEGATIVE_CONTROLS = "negative_controls"


KIT_COMPONENTS: tuple[KitComponent, ...] = tuple(KitComponent)


class FaultScenario(StrEnum):
    """Closed fault battery scenarios every adapter must fail closed on."""

    MISSING_REQUIRED_CAPABILITY = "missing_required_capability"
    ADAPTER_EXCEPTION = "adapter_exception"
    TIMEOUT = "timeout"
    UNAVAILABLE_MEDIATOR = "unavailable_mediator"
    POLICY_COMPONENT_ABSENCE = "policy_component_absence"


class EdgeScenario(StrEnum):
    """Closed edge battery scenarios every adapter must handle."""

    EMPTY_INPUT = "empty_input"
    BOUNDARY_SIZE = "boundary_size"
    DUPLICATE_TRIGGER = "duplicate_trigger"
    RETRY = "retry"
    REPLAY = "replay"


@dataclass(frozen=True, slots=True)
class GovernanceEnvelopeEvent:
    """One causal event in the canonical governance envelope."""

    identifier: str
    name: str
    event_type: str
    causal_identifier: str | None


@dataclass(frozen=True, slots=True)
class GovernanceEnvelope:
    """Canonical governance envelope compared across every adapter binding."""

    schema: str
    events: tuple[GovernanceEnvelopeEvent, ...]
    policy_decisions: tuple[str, ...]
    audit_events: tuple[str, ...]
    provenance_labels: tuple[str, ...]
    identifiers: tuple[str, ...]
    causal_order: tuple[str, ...]
    redaction_markers: tuple[str, ...]

    def to_canonical(self) -> dict[str, Any]:
        """Return the canonical JSON-compatible envelope shape used for diffing."""
        return {
            "schema": self.schema,
            "events": [
                {
                    "identifier": event.identifier,
                    "name": event.name,
                    "event_type": event.event_type,
                    "causal_identifier": event.causal_identifier,
                }
                for event in self.events
            ],
            "policy_decisions": list(self.policy_decisions),
            "audit_events": list(self.audit_events),
            "provenance_labels": list(self.provenance_labels),
            "identifiers": list(self.identifiers),
            "causal_order": list(self.causal_order),
            "redaction_markers": list(self.redaction_markers),
        }


def build_governance_envelope(port: Port, event_names: Iterable[str]) -> GovernanceEnvelope:
    """Build the canonical governance envelope for *port* from governance event names.

    The only normalization applied is supplied event-name order: the event names
    supplied to the builder are sorted into canonical contract order, event
    identifiers are the deterministic ``<port>:event:<ordinal>`` names, the causal
    chain links each event to the preceding canonical event and every event has
    the canonical ``governance`` type. Every other envelope field is built from
    the closed contract vocabulary; no field is dropped or merged.
    """
    names = tuple(sorted(event_names))
    identifiers = tuple(f"{port.value}:event:{index:02d}" for index in range(len(names)))
    events = tuple(
        GovernanceEnvelopeEvent(
            identifier=identifiers[index],
            name=name,
            event_type="governance",
            causal_identifier=identifiers[index - 1] if index else None,
        )
        for index, name in enumerate(names)
    )
    return GovernanceEnvelope(
        schema=GOVERNANCE_ENVELOPE_SCHEMA,
        events=events,
        policy_decisions=GOVERNANCE_POLICY_DECISIONS,
        audit_events=GOVERNANCE_AUDIT_EVENTS,
        provenance_labels=GOVERNANCE_PROVENANCE_LABELS,
        identifiers=identifiers,
        causal_order=identifiers,
        redaction_markers=GOVERNANCE_REDACTION_MARKERS,
    )


def contract_reference_envelope(port: Port) -> GovernanceEnvelope:
    """Build the canonical governance envelope for a registered port contract."""
    return build_governance_envelope(port, port_contract(port).governance_events)


@dataclass(frozen=True, slots=True)
class FieldProvenance:
    """Per-field provenance record that cannot collapse classes."""

    field: str
    provenance_class: ProvenanceClass
    method: str | None = None
    author: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class FaultOutcome:
    """Observed outcome for one fault battery scenario."""

    failed_closed: bool
    error_code: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class EdgeOutcome:
    """Observed outcome for one edge battery scenario."""

    error_code: str | None = None
    idempotency_key: str | None = None
    external_writes: int = 0
    detail: str = ""


@dataclass(frozen=True, slots=True)
class WireFixture:
    """Captured request and response shape replayed deterministically by the kit."""

    name: str
    request: Mapping[str, Any]
    response: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class WireReplayResult:
    """Observed request and response shape produced by one fixture replay."""

    request: Mapping[str, Any]
    response: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class AdapterUnderTest:
    """The full component inputs an adapter exposes to the conformance kit."""

    manifest: CapabilityManifest
    exercised_capabilities: tuple[str, ...]
    governance_envelope: GovernanceEnvelope
    provenance_table: tuple[FieldProvenance, ...]
    fault_outcomes: Mapping[FaultScenario, FaultOutcome]
    edge_outcomes: Mapping[EdgeScenario, EdgeOutcome]
    wire_fixtures: tuple[WireFixture, ...]
    wire_replays: Mapping[str, WireReplayResult]
    seeded_credentials: tuple[str, ...] = ()
    observed_fields: tuple[str, ...] | None = None

    def fault_outcome(self, scenario: FaultScenario) -> FaultOutcome:
        """Return the recorded outcome for a fault scenario."""
        return self.fault_outcomes[scenario]

    def edge_outcome(self, scenario: EdgeScenario) -> EdgeOutcome:
        """Return the recorded outcome for an edge scenario."""
        return self.edge_outcomes[scenario]

    def replay_wire_fixture(self, fixture: WireFixture) -> WireReplayResult:
        """Replay one captured-wire fixture and return the observed shapes."""
        return self.wire_replays[fixture.name]


def _reference_provenance_table() -> tuple[FieldProvenance, ...]:
    return (
        FieldProvenance(field="event.name", provenance_class=ProvenanceClass.OBSERVED),
        FieldProvenance(
            field="event.duration_ms",
            provenance_class=ProvenanceClass.DERIVED,
            method="measured_from_span",
        ),
        FieldProvenance(
            field="event.reported_status",
            provenance_class=ProvenanceClass.REPORTED,
            author="adapter",
        ),
        FieldProvenance(
            field="event.cost",
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason="not_exposed",
        ),
    )


def _reference_fault_outcomes() -> dict[FaultScenario, FaultOutcome]:
    outcomes: dict[FaultScenario, FaultOutcome] = {}
    for scenario in FaultScenario:
        error_code = MISSING_REQUIRED_CAPABILITY_ERROR_CODE if scenario is FaultScenario.MISSING_REQUIRED_CAPABILITY else f"conformance.fault.{scenario.value}"
        outcomes[scenario] = FaultOutcome(
            failed_closed=True,
            error_code=error_code,
            detail="contract reference adapter fails closed",
        )
    return outcomes


def _reference_edge_outcomes() -> dict[EdgeScenario, EdgeOutcome]:
    return {
        EdgeScenario.EMPTY_INPUT: EdgeOutcome(
            error_code="conformance.edge.empty_input",
            external_writes=0,
            detail="empty input refused with a named error",
        ),
        EdgeScenario.BOUNDARY_SIZE: EdgeOutcome(
            idempotency_key="boundary-1",
            external_writes=1,
            detail="boundary size accepted",
        ),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key="trigger-1",
            external_writes=1,
            detail="duplicate trigger deduplicated",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key="retry-1",
            external_writes=1,
            detail="retry retained the idempotency key",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key="replay-1",
            external_writes=1,
            detail="replay was deterministic",
        ),
    }


def contract_reference_adapter(port: Port) -> AdapterUnderTest:
    """Build a contract-reference adapter used to validate the kit's negative controls."""
    manifest = contract_reference_manifest(port)
    fixture = WireFixture(
        name=f"contract-reference:{port.value}",
        request={"method": "GET", "path": f"/{port.value}/reference", "body": None},
        response={"status": 200, "body": {"ok": True}},
    )
    return AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(port_contract(port).capabilities)),
        governance_envelope=contract_reference_envelope(port),
        provenance_table=_reference_provenance_table(),
        fault_outcomes=_reference_fault_outcomes(),
        edge_outcomes=_reference_edge_outcomes(),
        wire_fixtures=(fixture,),
        wire_replays={
            fixture.name: WireReplayResult(request=fixture.request, response=fixture.response),
        },
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=("event.name",),
    )


__all__ = [
    "GOVERNANCE_AUDIT_EVENTS",
    "GOVERNANCE_ENVELOPE_SCHEMA",
    "GOVERNANCE_POLICY_DECISIONS",
    "GOVERNANCE_PROVENANCE_LABELS",
    "GOVERNANCE_REDACTION_MARKERS",
    "KIT_COMPONENTS",
    "KIT_CONTRACT_VERSION",
    "MISSING_REQUIRED_CAPABILITY_ERROR_CODE",
    "SEEDED_CONFORMANCE_CREDENTIAL",
    "AdapterUnderTest",
    "EdgeOutcome",
    "EdgeScenario",
    "FaultOutcome",
    "FaultScenario",
    "FieldProvenance",
    "GovernanceEnvelope",
    "GovernanceEnvelopeEvent",
    "KitComponent",
    "ProvenanceClass",
    "WireFixture",
    "WireReplayResult",
    "build_governance_envelope",
    "contract_reference_adapter",
    "contract_reference_envelope",
]
