"""Shared real and fault-injecting adapter-under-test builders for conformance runs."""

from __future__ import annotations

from dataclasses import replace

from farna.composition_root import build_execution_environment_adapter, execution_environment_capability_manifest
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import (
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    AdapterUnderTest,
    EdgeOutcome,
    EdgeScenario,
    FaultOutcome,
    FaultScenario,
    FieldProvenance,
    GovernanceEnvelope,
    GovernanceEnvelopeEvent,
    ProvenanceClass,
    WireFixture,
    WireReplayResult,
    contract_reference_envelope,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider

REAL_ADAPTER_DIGEST = "sha256:" + "1" * 64
FAKE_ADAPTER_DIGEST = "sha256:" + "2" * 64


def _closed_manifest(
    port: Port,
    *,
    identifier: str,
    version: str,
    digest: str,
    required: tuple[str, ...],
    optional: tuple[str, ...],
) -> CapabilityManifest:
    payload = {
        "port": port.value,
        "contract_version": port_contract(port).contract_version,
        "adapter": {"identifier": identifier, "version": version, "digest": digest},
        "required_capabilities": list(required),
        "optional_capabilities": list(optional),
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": sorted(port_contract(port).governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
        "proof_references": [],
    }
    return load_capability_manifest(payload)


def _envelope_from_manifest(manifest: CapabilityManifest) -> GovernanceEnvelope:
    port = manifest.port
    names = tuple(sorted(manifest.observability_events))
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
    reference = contract_reference_envelope(port)
    return replace(reference, events=events, identifiers=identifiers, causal_order=identifiers)


def _provenance_from_probe(manifest: CapabilityManifest) -> tuple[FieldProvenance, ...]:
    return (
        FieldProvenance(field="manifest.port", provenance_class=ProvenanceClass.OBSERVED),
        FieldProvenance(
            field="manifest.manifest_digest",
            provenance_class=ProvenanceClass.DERIVED,
            method="canonical_sha256",
        ),
        FieldProvenance(
            field="adapter.version",
            provenance_class=ProvenanceClass.REPORTED,
            author=manifest.adapter.identifier,
        ),
        FieldProvenance(
            field="adapter.probe_capabilities",
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason="derived_from_in_memory_probe",
        ),
    )


def _fault_outcomes(prefix: str) -> dict[FaultScenario, FaultOutcome]:
    outcomes: dict[FaultScenario, FaultOutcome] = {}
    for scenario in FaultScenario:
        code = MISSING_REQUIRED_CAPABILITY_ERROR_CODE if scenario is FaultScenario.MISSING_REQUIRED_CAPABILITY else f"{prefix}.fault.{scenario.value}"
        outcomes[scenario] = FaultOutcome(
            failed_closed=True,
            error_code=code,
            detail=f"{prefix} failed closed on {scenario.value}",
        )
    return outcomes


def _edge_outcomes(prefix: str) -> dict[EdgeScenario, EdgeOutcome]:
    return {
        EdgeScenario.EMPTY_INPUT: EdgeOutcome(
            error_code=f"{prefix}.edge.empty_input",
            external_writes=0,
            detail=f"{prefix} refused empty input",
        ),
        EdgeScenario.BOUNDARY_SIZE: EdgeOutcome(
            idempotency_key=f"{prefix}-boundary",
            external_writes=1,
            detail=f"{prefix} accepted boundary size",
        ),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=f"{prefix}-trigger",
            external_writes=1,
            detail=f"{prefix} deduplicated duplicate trigger",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=f"{prefix}-retry",
            external_writes=1,
            detail=f"{prefix} preserved retry idempotency key",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=f"{prefix}-replay",
            external_writes=1,
            detail=f"{prefix} replayed deterministically",
        ),
    }


def _build_adapter_under_test(
    manifest: CapabilityManifest,
    exercised_capabilities: tuple[str, ...],
    *,
    prefix: str,
) -> AdapterUnderTest:
    fixture = WireFixture(
        name=f"{prefix}:{manifest.port.value}",
        request={"method": "GET", "path": f"/{manifest.port.value}/{prefix}/reference", "body": None},
        response={"status": 200, "body": {"ok": True}},
    )
    return AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=exercised_capabilities,
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_from_probe(manifest),
        fault_outcomes=_fault_outcomes(prefix),
        edge_outcomes=_edge_outcomes(prefix),
        wire_fixtures=(fixture,),
        wire_replays={
            fixture.name: WireReplayResult(request=fixture.request, response=fixture.response),
        },
    )


def build_real_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the real execution-environment adapter over LocalRuntimeProvider."""
    provider = LocalRuntimeProvider(max_concurrency=1)
    adapter = build_execution_environment_adapter(
        provider,
        adapter_version="1",
        adapter_digest=REAL_ADAPTER_DIGEST,
    )
    probe = adapter.probe()
    manifest = execution_environment_capability_manifest(
        provider,
        adapter_version="1",
        adapter_digest=REAL_ADAPTER_DIGEST,
    )
    return (
        _build_adapter_under_test(
            manifest,
            tuple(sorted(probe.observed_capabilities)),
            prefix="local",
        ),
        manifest,
    )


def build_fault_injecting_fake_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the fault-injecting fake on the same execution-environment port."""
    port = Port.EXECUTION_ENVIRONMENT
    capabilities = tuple(sorted(port_contract(port).capabilities))
    manifest = _closed_manifest(
        port,
        identifier="fault-injecting-fake",
        version="1",
        digest=FAKE_ADAPTER_DIGEST,
        required=capabilities,
        optional=(),
    )
    return (
        _build_adapter_under_test(manifest, capabilities, prefix="fault-injecting-fake"),
        manifest,
    )
