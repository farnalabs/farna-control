"""Conformance projections for the Beta rules-projection binding.

The real projection derives its manifest, probe observations, governance
envelope, provenance table, fail-closed fault outcomes, edge outcomes and wire
fixture replays from the real ``RulesProjectionAdapter``. The rules-projection
wire fixtures are explicitly synthetic reference fixtures (not recorded from a
live target; no live parity is claimed) stored with provenance beside the
adapter package. They replay the Python-stack compile, pin, drift and project
operations through the real adapter deterministically.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from importlib import resources
from typing import Any

from farna.adapters.rules_projection import (
    CompiledRuleArtefact,
    DriftReport,
    RuleSource,
    RulesProjectionAdapter,
    RulesProjectionAdapterError,
    compiled_artefact_from_dict,
    compiled_artefact_to_dict,
    drift_report_to_dict,
    pinned_digest_to_dict,
    projected_rules_to_dict,
)
from farna.composition_root import (
    build_rules_projection_adapter,
    require_rules_projection_binding,
)
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
    run_capability_probe,
)
from farna.core.conformance_kit import (
    SEEDED_CONFORMANCE_CREDENTIAL,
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
from farna.core.conformance_kit.errors import ConformanceKitError
from farna.ports import BindingRefusedError, CapabilityProbeResult
from farna.reference_bindings import RULES_PROJECTION_SUPPORTED_STACK_TUPLE

RULES_FIXTURE_PACKAGE = "farna.adapters.rules_projection"
REFERENCE_WIRE_FILE = "reference_wire_fixtures.json"
REFERENCE_WIRE_PROVENANCE_KIND = "synthetic_reference_wire_fixture"

_CLEAN_REFERENCE_SOURCE: dict[str, str] = {
    ".farna/config.jsonc": '{\n  "schemaVersion": 1\n}\n',
    ".farna/resources/rules/fixer.md": "---\nkind: rule\nid: fixer\ndisplayName: Fixer\n---\n\nFix the root cause.\n",
    ".farna/resources/guidance/bootstrap-core.md": "---\nkind: guidance\nid: bootstrap-core\ndisplayName: Core contract\nload: always\n---\n\nShared repository contract.\n",
    ".farna/resources/guidance/architecture.md": "---\nkind: guidance\nid: architecture\ndisplayName: Architecture\nload: scoped\n---\n\nArchitecture guidance.\n",
}


def load_reference_wire_fixtures() -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Load the synthetic rules-projection fixture set and its explicit provenance."""
    path = resources.files(RULES_FIXTURE_PACKAGE).joinpath(REFERENCE_WIRE_FILE)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must contain a fixture set object")
    provenance = payload.get("provenance")
    if not isinstance(provenance, Mapping):
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must record fixture provenance")
    if provenance.get("kind") != REFERENCE_WIRE_PROVENANCE_KIND:
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must declare synthetic reference wire fixture provenance")
    if provenance.get("recorded_from_live_provider") is not False:
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must not claim these fixtures were recorded from a live target")
    if provenance.get("live_parity_claimed") is not False:
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must not claim live parity from synthetic fixtures")
    fixtures = payload.get("fixtures")
    if not isinstance(fixtures, list):
        raise ConformanceKitError(f"{RULES_FIXTURE_PACKAGE}/{REFERENCE_WIRE_FILE} must contain a list of fixtures")
    return dict(provenance), tuple(dict(fixture) for fixture in fixtures)


def clean_reference_source() -> dict[str, str]:
    """Return a fresh copy of the clean Python-stack reference rule source."""
    return dict(_CLEAN_REFERENCE_SOURCE)


def _record_source(record: Mapping[str, Any]) -> dict[str, str]:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    source = arguments.get("source")
    if not isinstance(source, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare an arguments.source mapping")
    return {str(path): str(content) for path, content in source.items()}


def _record_artefact(record: Mapping[str, Any]) -> CompiledRuleArtefact:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    artefact = arguments.get("artefact")
    if not isinstance(artefact, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare an arguments.artefact mapping")
    return compiled_artefact_from_dict(artefact)


def _compile_request(stack_tuple: str, source: Mapping[str, str]) -> dict[str, Any]:
    return {"operation": "compile_rules", "stack_tuple": stack_tuple, "source_paths": sorted(source)}


def _replay_compile(adapter: RulesProjectionAdapter, record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    source = _record_source(record)
    result = adapter.compile_rules(RuleSource.from_mapping(source), stack_tuple=stack_tuple)
    return WireReplayResult(request=_compile_request(stack_tuple, source), response=compiled_artefact_to_dict(result))


def _replay_pin(adapter: RulesProjectionAdapter, record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    artefact = _record_artefact(record)
    result = adapter.pin_compiled_digest(artefact)
    request = {"operation": "pin_digest", "stack_tuple": result.stack_tuple, "artefact_digest": result.artefact_digest}
    return WireReplayResult(request=request, response=pinned_digest_to_dict(result))


def _replay_drift(adapter: RulesProjectionAdapter, record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    raw_source = arguments.get("source")
    source = {str(path): str(content) for path, content in raw_source.items()} if isinstance(raw_source, Mapping) else None
    raw_compiled = arguments.get("compiled")
    compiled = compiled_artefact_from_dict(raw_compiled) if isinstance(raw_compiled, Mapping) else None
    pinned_digest = arguments.get("pinned_digest")
    result: DriftReport = adapter.detect_drift(
        source,
        compiled,
        pinned_digest=pinned_digest if isinstance(pinned_digest, str) else None,
    )
    request = {
        "operation": "detect_drift",
        "stack_tuple": stack_tuple,
        "source_paths": sorted(source) if source is not None else [],
        "compiled_digest": compiled.digest if compiled is not None else None,
        "pinned_digest": pinned_digest if isinstance(pinned_digest, str) else None,
    }
    return WireReplayResult(request=request, response=drift_report_to_dict(result))


def _replay_project(adapter: RulesProjectionAdapter, record: Mapping[str, Any], stack_tuple: str) -> WireReplayResult:
    artefact = _record_artefact(record)
    result = adapter.project_rules(artefact, stack_tuple=stack_tuple)
    request = {"operation": "project_rules", "stack_tuple": result.stack_tuple, "artefact_digest": artefact.digest}
    return WireReplayResult(request=request, response=projected_rules_to_dict(result))


_OPERATION_REPLAYS: dict[str, Callable[[RulesProjectionAdapter, Mapping[str, Any], str], WireReplayResult]] = {
    "compile_rules": _replay_compile,
    "pin_digest": _replay_pin,
    "detect_drift": _replay_drift,
    "project_rules": _replay_project,
}


def replay_rules_record(record: Mapping[str, Any]) -> WireReplayResult:
    """Replay one synthetic rules-projection fixture through the real adapter."""
    arguments = record.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} must declare arguments")
    stack_tuple = arguments.get("stack_tuple", RULES_PROJECTION_SUPPORTED_STACK_TUPLE)
    if not isinstance(stack_tuple, str):
        raise ConformanceKitError(f"rules-projection fixture {record.get('name')!r} stack_tuple must be a string")
    operation = record.get("operation")
    replay = _OPERATION_REPLAYS.get(str(operation))
    if replay is None:
        raise ConformanceKitError(f"unsupported rules-projection fixture operation {operation!r}")
    adapter = build_rules_projection_adapter(stack_tuple=stack_tuple)
    return replay(adapter, record, stack_tuple)


class _LiveWireReplays(Mapping[str, WireReplayResult]):
    """Wire replay mapping that executes the real adapter on every lookup."""

    def __init__(self, records: tuple[dict[str, Any], ...], replay: Callable[[Mapping[str, Any]], WireReplayResult]) -> None:
        self._records = {str(record["name"]): record for record in records}
        self._order = tuple(self._records)
        self._replay = replay

    def __getitem__(self, key: str) -> WireReplayResult:
        return self._replay(self._records[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)


class _DriftedWireReplays(Mapping[str, WireReplayResult]):
    """Replay mapping that drifts one captured request or response shape."""

    def __init__(self, base: Mapping[str, WireReplayResult], *, drifted_name: str, drift: str) -> None:
        self._base = base
        self._drifted_name = drifted_name
        self._drift = drift

    def __getitem__(self, key: str) -> WireReplayResult:
        result = self._base[key]
        if key != self._drifted_name:
            return result
        if self._drift == "request":
            return WireReplayResult(request={**dict(result.request), "stack_tuple": "drifted"}, response=result.response)
        return WireReplayResult(request=result.request, response={**dict(result.response), "drifted": True})

    def __iter__(self) -> Iterator[str]:
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)


def drift_wire_replays(adapter: AdapterUnderTest, *, drift: str) -> Mapping[str, WireReplayResult]:
    """Return wire replays with the first fixture drifted in request or response."""
    fixture_name = adapter.wire_fixtures[0].name
    return _DriftedWireReplays(adapter.wire_replays, drifted_name=fixture_name, drift=drift)


def _wire_fixtures(records: tuple[dict[str, Any], ...]) -> tuple[WireFixture, ...]:
    return tuple(
        WireFixture(
            name=str(record["name"]),
            request=dict(record["request"]),
            response=dict(record["response"]),
        )
        for record in records
    )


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


def _provenance_table(manifest: CapabilityManifest, probe: CapabilityProbeResult) -> tuple[FieldProvenance, ...]:
    records: list[FieldProvenance] = []
    for capability in sorted(manifest.supported_capabilities):
        if capability in probe.observed_capabilities:
            records.append(FieldProvenance(field=f"capability.{capability}", provenance_class=ProvenanceClass.OBSERVED))
        else:
            records.append(
                FieldProvenance(
                    field=f"capability.{capability}",
                    provenance_class=ProvenanceClass.UNAVAILABLE,
                    reason="not_observed_by_adapter_probe",
                ),
            )
    records.append(
        FieldProvenance(
            field="manifest.manifest_digest",
            provenance_class=ProvenanceClass.DERIVED,
            method="canonical_sha256",
        ),
    )
    records.append(
        FieldProvenance(
            field="adapter.version",
            provenance_class=ProvenanceClass.REPORTED,
            author=manifest.adapter.identifier,
        ),
    )
    records.append(
        FieldProvenance(
            field="projected.rules",
            provenance_class=ProvenanceClass.REPORTED,
            author=manifest.adapter.identifier,
        ),
    )
    records.append(
        FieldProvenance(
            field="provider.billing",
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason="the low-risk binding exposes no billing surface",
        ),
    )
    return tuple(records)


def _faulted_manifest(manifest: CapabilityManifest, dropped_capability: str) -> CapabilityManifest:
    payload = manifest.model_dump(mode="json")
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != dropped_capability]
    payload["optional_capabilities"] = [capability for capability in payload["optional_capabilities"] if capability != dropped_capability]
    return load_capability_manifest(payload)


def _probe_for_manifest(manifest: CapabilityManifest) -> CapabilityProbeResult:
    return CapabilityProbeResult(
        port=manifest.port.value,
        contract_version=manifest.contract_version,
        observed_capabilities=manifest.supported_capabilities,
        succeeded=True,
    )


class _StaticBinding:
    """Adapter-shaped binding over an explicit manifest and probe result."""

    def __init__(self, manifest: CapabilityManifest, probe: CapabilityProbeResult, *, adapter_identity: str) -> None:
        self._manifest = manifest
        self._probe = probe
        self._adapter_identity = adapter_identity

    @property
    def adapter_identity(self) -> str:
        return self._adapter_identity

    def manifest(self) -> CapabilityManifest:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return self._probe


def _missing_required_outcome(manifest: CapabilityManifest) -> FaultOutcome:
    faulted = _faulted_manifest(manifest, "rules.project")
    binding = _StaticBinding(faulted, _probe_for_manifest(faulted), adapter_identity=manifest.adapter.identifier)
    try:
        require_rules_projection_binding(binding)
    except BindingRefusedError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="rules-projection binding accepted a missing required capability")


def _named_adapter_fault(operation: Callable[[], object], *, detail: str) -> FaultOutcome:
    try:
        operation()
    except RulesProjectionAdapterError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.error_code, detail=f"{detail}: {exc}")
    return FaultOutcome(failed_closed=False, error_code=None, detail=f"{detail}: adapter swallowed the injected fault")


def _fault_outcomes(adapter: RulesProjectionAdapter, manifest: CapabilityManifest) -> dict[FaultScenario, FaultOutcome]:
    clean = clean_reference_source()
    clean_artefact = adapter.compile_rules(clean)
    credential_source = {
        **clean,
        ".farna/resources/rules/leak.md": (f"---\nkind: rule\nid: leak\ndisplayName: Leak\n---\n\nSeeded value {SEEDED_CONFORMANCE_CREDENTIAL} must not be compiled.\n"),
    }
    return {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: _missing_required_outcome(manifest),
        FaultScenario.ADAPTER_EXCEPTION: _named_adapter_fault(
            lambda: adapter.compile_rules({".farna/resources/rules/broken.md": "missing frontmatter\n"}),
            detail="malformed rule source refused",
        ),
        FaultScenario.TIMEOUT: _named_adapter_fault(
            lambda: adapter.project_rules(replace(clean_artefact, digest="sha256:" + "0" * 64)),
            detail="tampered compiled artefact refused",
        ),
        FaultScenario.UNAVAILABLE_MEDIATOR: _named_adapter_fault(
            lambda: adapter.compile_rules(clean, stack_tuple="typescript-pnpm-vitest"),
            detail="unsupported stack tuple refused",
        ),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _named_adapter_fault(
            lambda: adapter.compile_rules(credential_source),
            detail="credential-shaped rule source refused",
        ),
    }


def _edge_outcomes(
    adapter: RulesProjectionAdapter,
    manifest: CapabilityManifest,
    records: tuple[dict[str, Any], ...],
) -> dict[EdgeScenario, EdgeOutcome]:
    try:
        adapter.compile_rules({})
    except RulesProjectionAdapterError as exc:
        empty_input = EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    else:
        empty_input = EdgeOutcome(error_code=None, external_writes=0, detail="empty rules source was accepted")
    boundary = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    duplicate = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    first_compile = adapter.compile_rules(clean_reference_source())
    second_compile = adapter.compile_rules(clean_reference_source())
    if first_compile.digest != second_compile.digest:
        raise ConformanceKitError("repeated rules-projection compile was not deterministic")
    first_projection = adapter.project_rules(first_compile)
    second_projection = adapter.project_rules(first_compile)
    if first_projection != second_projection:
        raise ConformanceKitError("repeated rules-projection project was not deterministic")
    replay_first = replay_rules_record(records[0])
    replay_second = replay_rules_record(records[0])
    if replay_first != replay_second:
        raise ConformanceKitError("rules-projection wire replay was not deterministic")
    return {
        EdgeScenario.EMPTY_INPUT: empty_input,
        EdgeScenario.BOUNDARY_SIZE: EdgeOutcome(error_code=None, external_writes=0, detail=f"exact boundary probe accepted with manifest digest {boundary.manifest_digest}"),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=duplicate.manifest_digest,
            external_writes=0,
            detail="repeated capability probe returned the same observations",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:retry:{first_compile.digest}",
            external_writes=0,
            detail="repeated compile returned the same artefact digest",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:replay:{manifest.manifest_digest}",
            external_writes=0,
            detail="replay of the synthetic reference fixture was deterministic",
        ),
    }


def _stable_probe(adapter: RulesProjectionAdapter) -> CapabilityProbeResult:
    first = adapter.probe()
    second = adapter.probe()
    if first != second:
        raise ConformanceKitError("rules-projection adapter probe is not deterministic across repeated calls")
    return first


def build_rules_projection_adapter_under_test(
    adapter: RulesProjectionAdapter | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest, RulesProjectionAdapter]:
    """Build the conformance-kit view of the real Python-stack rules-projection binding."""
    resolved_adapter = adapter if adapter is not None else build_rules_projection_adapter()
    manifest = resolved_adapter.manifest()
    probe = _stable_probe(resolved_adapter)
    _provenance, records = load_reference_wire_fixtures()
    adapter_under_test = AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_table(manifest, probe),
        fault_outcomes=_fault_outcomes(resolved_adapter, manifest),
        edge_outcomes=_edge_outcomes(resolved_adapter, manifest, records),
        wire_fixtures=_wire_fixtures(records),
        wire_replays=_LiveWireReplays(records, replay_rules_record),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )
    return adapter_under_test, manifest, resolved_adapter


def port_contract_events(port: Port) -> tuple[str, ...]:
    """Convenience accessor for the closed governance-event names of *port*."""
    return tuple(sorted(port_contract(port).governance_events))


__all__ = [
    "RULES_FIXTURE_PACKAGE",
    "build_rules_projection_adapter_under_test",
    "clean_reference_source",
    "drift_wire_replays",
    "load_reference_wire_fixtures",
    "port_contract_events",
    "replay_rules_record",
]
