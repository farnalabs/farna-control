"""Single-seam swap proofs for the tracker and source-host ports (TRK-01)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any

from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import (
    AdapterUnderTest,
    GovernanceEnvelope,
    WireReplayResult,
    contract_reference_adapter,
    run_conformance_kit,
)
from farna.core.controller import decide_binding
from farna.ports import CapabilityProbeResult
from farna.reference_bindings import binding_adapter_digest, reference_binding_payload
from tests.unit.core.conformance_kit._tracker_source_host_conformance import (
    build_source_host_adapter_under_test,
    build_tracker_adapter_under_test,
)

PIPELINE_DEFINITION: dict[str, Any] = {
    "id": "beta-governed-ticket-to-pr-tracker-source-host",
    "description": "Binding-agnostic governed ticket-to-PR steps naming port capabilities only.",
    "nodes": [
        {"id": "intake-ticket", "port": "tracker", "capability": "ticket.read"},
        {"id": "fetch-repository", "port": "source_host", "capability": "repo.read"},
        {"id": "open-pull-request", "port": "source_host", "capability": "pull_request.create"},
        {"id": "link-ticket", "port": "tracker", "capability": "ticket.link"},
    ],
    "edges": [
        {"from": "intake-ticket", "to": "fetch-repository"},
        {"from": "fetch-repository", "to": "open-pull-request"},
        {"from": "open-pull-request", "to": "link-ticket"},
    ],
}


@dataclass(frozen=True)
class _Binding:
    manifest: CapabilityManifest
    observed_capabilities: tuple[str, ...]

    def probe(self) -> CapabilityProbeResult:
        return CapabilityProbeResult(
            port=self.manifest.port.value,
            contract_version=self.manifest.contract_version,
            observed_capabilities=frozenset(self.observed_capabilities),
            succeeded=True,
        )


def _binding_from_adapter(adapter: AdapterUnderTest) -> _Binding:
    return _Binding(
        manifest=adapter.manifest,
        observed_capabilities=adapter.exercised_capabilities,
    )


def _pipeline_digest(definition: dict[str, Any]) -> str:
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _governance_envelope(manifest: CapabilityManifest) -> GovernanceEnvelope:
    reference = contract_reference_adapter(manifest.port).governance_envelope
    names = tuple(sorted(manifest.observability_events))
    if names != tuple(event.name for event in reference.events):
        raise AssertionError("manifest observability events differ from the canonical port envelope")
    return reference


def _alternate_binding(port: Port) -> _Binding:
    payload = reference_binding_payload(port)
    required = list(payload["required_capabilities"])
    optional = list(payload["optional_capabilities"])
    identifier = f"alternate-{port.value}-reference"
    payload["adapter"] = {
        "identifier": identifier,
        "version": "1",
        "digest": binding_adapter_digest(
            port=port,
            adapter_identifier=identifier,
            adapter_version="1",
            contract_version=payload["contract_version"],
            required_capabilities=required,
            optional_capabilities=optional,
        ),
    }
    manifest = load_capability_manifest(payload)
    reference_adapter = contract_reference_adapter(port)
    alternate_adapter = replace(
        reference_adapter,
        manifest=manifest,
        exercised_capabilities=tuple(sorted(manifest.supported_capabilities)),
        wire_fixtures=(
            replace(
                reference_adapter.wire_fixtures[0],
                name=f"alternate:{port.value}",
            ),
        ),
        wire_replays={
            f"alternate:{port.value}": WireReplayResult(
                request=reference_adapter.wire_fixtures[0].request,
                response=reference_adapter.wire_fixtures[0].response,
            ),
        },
    )
    result = run_conformance_kit(alternate_adapter)
    assert result.passed is True
    return _binding_from_adapter(alternate_adapter)


def _execute_pipeline(definition: dict[str, Any], bindings: dict[str, _Binding]) -> tuple[tuple[str, str, str, str], ...]:
    outcomes: list[tuple[str, str, str, str]] = []
    for node in definition["nodes"]:
        port = str(node["port"])
        binding = bindings[port]
        decision = decide_binding(
            binding.manifest,
            binding.probe(),
            required_capabilities=(node["capability"],),
        )
        assert decision.eligible is True
        outcomes.append((str(node["id"]), port, str(node["capability"]), binding.manifest.adapter.identifier))
    return tuple(outcomes)


def _base_bindings() -> dict[str, _Binding]:
    tracker_adapter, _tracker_manifest, _tracker, _tracker_connector = build_tracker_adapter_under_test()
    source_host_adapter, _source_host_manifest, _source_host, _source_host_connector = build_source_host_adapter_under_test()
    return {
        "tracker": _binding_from_adapter(tracker_adapter),
        "source_host": _binding_from_adapter(source_host_adapter),
    }


def _replay_safety(definition: dict[str, Any], base_bindings: dict[str, _Binding], swapped_port: str, swapped_binding: _Binding) -> None:
    before = json.loads(json.dumps(definition))
    digest_before = _pipeline_digest(definition)
    base_outcomes = _execute_pipeline(definition, base_bindings)
    swapped_bindings = {**base_bindings, swapped_port: swapped_binding}
    swapped_outcomes = _execute_pipeline(definition, swapped_bindings)
    assert _pipeline_digest(definition) == digest_before
    assert definition == before
    assert len(swapped_outcomes) == len(base_outcomes)
    for base_outcome, swapped_outcome in zip(base_outcomes, swapped_outcomes, strict=True):
        node_id, port, capability, base_adapter = base_outcome
        swapped_node_id, swapped_port_name, swapped_capability, swapped_adapter = swapped_outcome
        assert (swapped_node_id, swapped_port_name, swapped_capability) == (node_id, port, capability)
        if port == swapped_port:
            assert swapped_adapter == swapped_binding.manifest.adapter.identifier
            assert swapped_adapter != base_adapter
        else:
            assert swapped_adapter == base_adapter
    base_envelope = _governance_envelope(base_bindings[swapped_port].manifest)
    swapped_envelope = _governance_envelope(swapped_binding.manifest)
    assert swapped_envelope.to_canonical() == base_envelope.to_canonical()


def test_tracker_binding_swap_requires_no_pipeline_change() -> None:
    base_bindings = _base_bindings()
    alternate = _alternate_binding(Port.TRACKER)
    _replay_safety(PIPELINE_DEFINITION, base_bindings, "tracker", alternate)
    serialized = json.dumps(PIPELINE_DEFINITION, sort_keys=True)
    assert "linear" not in serialized
    assert "github" not in serialized
    assert alternate.manifest.adapter.identifier not in serialized


def test_source_host_binding_swap_requires_no_pipeline_change() -> None:
    base_bindings = _base_bindings()
    alternate = _alternate_binding(Port.SOURCE_HOST)
    _replay_safety(PIPELINE_DEFINITION, base_bindings, "source_host", alternate)
    serialized = json.dumps(PIPELINE_DEFINITION, sort_keys=True)
    assert "linear" not in serialized
    assert "github" not in serialized
    assert alternate.manifest.adapter.identifier not in serialized


def test_base_and_swapped_bindings_share_the_canonical_governance_envelope() -> None:
    base_bindings = _base_bindings()
    alternate_tracker = _alternate_binding(Port.TRACKER)
    alternate_source_host = _alternate_binding(Port.SOURCE_HOST)
    assert (
        _governance_envelope(alternate_tracker.manifest).to_canonical()
        == _governance_envelope(
            base_bindings["tracker"].manifest,
        ).to_canonical()
    )
    assert (
        _governance_envelope(alternate_source_host.manifest).to_canonical()
        == _governance_envelope(
            base_bindings["source_host"].manifest,
        ).to_canonical()
    )
    assert alternate_tracker.manifest.port is Port.TRACKER
    assert alternate_source_host.manifest.port is Port.SOURCE_HOST
