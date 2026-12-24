"""Single-seam swap proofs for the tracker and source-host ports (TRK-01).

The base binding is assembled by the production composition root from the
configured connector type. The alternate binding is an explicitly
reference-derived test adapter (not a second shipped named binding, and not a
live provider binding). Both run through the production run-binding snapshot
builder on the same binding-agnostic pipeline graph definition and through the
core controller's single capability decision.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from farna.api.services.run_binding_resolution import resolve_configured_tracker_source_host_adapters
from farna.binding_snapshot import build_slot_snapshots
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.controller import decide_binding
from farna.port_contracts import port_contract
from farna.ports import CapabilityProbeResult
from farna.reference_bindings import (
    GITLAB_SOURCE_HOST_BINDING,
    JIRA_TRACKER_BINDING,
    binding_adapter_digest,
    reference_binding_payload,
    reference_capability_declarations,
)

PIPELINE_GRAPH_DEFINITION: dict[str, Any] = {
    "id": "beta-governed-ticket-to-pr-tracker-source-host",
    "description": "Binding-agnostic governed ticket-to-PR steps naming port capabilities only.",
    "nodes": [
        {"id": "intake-ticket", "node_type": "agent", "port": "tracker", "capability": "ticket.read"},
        {"id": "fetch-repository", "node_type": "agent", "port": "source_host", "capability": "repo.read"},
        {"id": "open-pull-request", "node_type": "agent", "port": "source_host", "capability": "pull_request.create"},
        {"id": "link-ticket", "node_type": "agent", "port": "tracker", "capability": "ticket.link"},
    ],
    "edges": [
        {"from": "intake-ticket", "to": "fetch-repository"},
        {"from": "fetch-repository", "to": "open-pull-request"},
        {"from": "open-pull-request", "to": "link-ticket"},
    ],
}


@dataclass(frozen=True)
class _ReferenceDerivedAdapter:
    """Test-only adapter derived from the reference contract, with an alternate identity."""

    _manifest: CapabilityManifest

    def manifest(self) -> CapabilityManifest:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return CapabilityProbeResult(
            port=self._manifest.port.value,
            contract_version=self._manifest.contract_version,
            observed_capabilities=self._manifest.supported_capabilities,
            succeeded=True,
        )


def _graph_digest(definition: dict[str, Any]) -> str:
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _slot(snapshots: tuple[Any, ...], slot: str) -> Any:
    return next(snapshot for snapshot in snapshots if snapshot.slot == slot)


def _reference_derived_alternate(port: Port) -> _ReferenceDerivedAdapter:
    payload = reference_binding_payload(port)
    required, optional = reference_capability_declarations(port)
    identifier = f"alternate-{port.value}-reference-derived"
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
    return _ReferenceDerivedAdapter(load_capability_manifest(payload))


def _configured_tracker_adapter(connector_type_id: str) -> Any:
    tracker, _source_host = resolve_configured_tracker_source_host_adapters(
        ({"present": True, "status": "active", "connector_type_id": connector_type_id},),
    )
    assert tracker is not None
    return tracker


def _configured_source_host_adapter(connector_type_id: str) -> Any:
    _tracker, source_host = resolve_configured_tracker_source_host_adapters(
        ({"present": True, "status": "active", "connector_type_id": connector_type_id},),
    )
    assert source_host is not None
    return source_host


def _base_tracker_adapter() -> Any:
    return _configured_tracker_adapter("linear")


def _base_source_host_adapter() -> Any:
    return _configured_source_host_adapter("github")


def _required_optional(port: Port) -> tuple[frozenset[str], frozenset[str]]:
    required, optional = reference_capability_declarations(port)
    return frozenset(required), frozenset(optional)


def _assert_governance_fields_equal(port: Port, base_adapter: Any, alternate_adapter: Any) -> None:
    canonical_events = tuple(sorted(port_contract(port).governance_events))
    assert tuple(base_adapter.manifest().observability_events) == canonical_events
    assert tuple(alternate_adapter.manifest().observability_events) == canonical_events
    required, optional = _required_optional(port)
    base_decision = decide_binding(base_adapter.manifest(), base_adapter.probe(), required_capabilities=required, optional_capabilities=optional)
    alternate_decision = decide_binding(alternate_adapter.manifest(), alternate_adapter.probe(), required_capabilities=required, optional_capabilities=optional)
    assert alternate_decision == base_decision
    assert base_decision.eligible is True


def _swap_one_slot(
    *,
    port: Port,
    base_adapter: Any,
    alternate_adapter: Any,
) -> Any:
    base_bindings = {
        "tracker_binding": base_adapter if port is Port.TRACKER else _base_tracker_adapter(),
        "source_host_binding": base_adapter if port is Port.SOURCE_HOST else _base_source_host_adapter(),
    }
    swapped_key = "tracker_binding" if port is Port.TRACKER else "source_host_binding"
    swapped_bindings = {**base_bindings, swapped_key: alternate_adapter}
    before = json.loads(json.dumps(PIPELINE_GRAPH_DEFINITION))
    digest_before = _graph_digest(PIPELINE_GRAPH_DEFINITION)
    base_snapshots = build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, **base_bindings)
    swapped_snapshots = build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, **swapped_bindings)
    assert _graph_digest(PIPELINE_GRAPH_DEFINITION) == digest_before
    assert before == PIPELINE_GRAPH_DEFINITION
    for slot in ("agent_runtime", "model_endpoint", "execution_environment", "rules_projection", "policy_decision", "policy_enforcement"):
        assert _slot(swapped_snapshots, slot) == _slot(base_snapshots, slot)
    unchanged_key = "source_host_binding" if port is Port.TRACKER else "tracker_binding"
    assert swapped_bindings[unchanged_key] is base_bindings[unchanged_key]
    base_slot = _slot(base_snapshots, port.value)
    swapped_slot = _slot(swapped_snapshots, port.value)
    assert base_slot.adapter_identifier == base_bindings[swapped_key].manifest().adapter.identifier
    assert swapped_slot.adapter_identifier == alternate_adapter.manifest().adapter.identifier
    assert swapped_slot.adapter_identifier != base_slot.adapter_identifier
    assert swapped_slot.adapter_digest != base_slot.adapter_digest
    assert swapped_slot.manifest_digest != base_slot.manifest_digest
    assert swapped_slot.contract_version == base_slot.contract_version
    assert swapped_slot.resolved_capabilities == base_slot.resolved_capabilities
    assert [(delta.capability, delta.required, delta.reason, delta.effect) for delta in swapped_slot.capability_deltas] == [(delta.capability, delta.required, delta.reason, delta.effect) for delta in base_slot.capability_deltas]
    assert swapped_slot.binding_config["binding"] == alternate_adapter.manifest().adapter.identifier
    _assert_governance_fields_equal(port, base_adapter, alternate_adapter)
    serialized = json.dumps(PIPELINE_GRAPH_DEFINITION, sort_keys=True)
    assert "linear" not in serialized
    assert "github" not in serialized
    assert alternate_adapter.manifest().adapter.identifier not in serialized
    return swapped_slot


def test_tracker_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change() -> None:
    swapped_slot = _swap_one_slot(
        port=Port.TRACKER,
        base_adapter=_base_tracker_adapter(),
        alternate_adapter=_reference_derived_alternate(Port.TRACKER),
    )
    assert swapped_slot.adapter_identifier == "alternate-tracker-reference-derived"


def test_source_host_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change() -> None:
    swapped_slot = _swap_one_slot(
        port=Port.SOURCE_HOST,
        base_adapter=_base_source_host_adapter(),
        alternate_adapter=_reference_derived_alternate(Port.SOURCE_HOST),
    )
    assert swapped_slot.adapter_identifier == "alternate-source_host-reference-derived"


def test_alternate_reference_derived_binding_decision_matches_the_base_binding_decision() -> None:
    for port, base_adapter in ((Port.TRACKER, _base_tracker_adapter()), (Port.SOURCE_HOST, _base_source_host_adapter())):
        alternate = _reference_derived_alternate(port)
        assert "reference-derived" in alternate.manifest().adapter.identifier
        _assert_governance_fields_equal(port, base_adapter, alternate)
        required, optional = _required_optional(port)
        base_decision = decide_binding(base_adapter.manifest(), base_adapter.probe(), required_capabilities=required, optional_capabilities=optional)
        alternate_decision = decide_binding(alternate.manifest(), alternate.probe(), required_capabilities=required, optional_capabilities=optional)
        assert alternate_decision.capability_deltas == base_decision.capability_deltas
        assert alternate.manifest().port is port


def test_added_jira_tracker_binding_swap_cell_requires_no_pipeline_change() -> None:
    jira = _configured_tracker_adapter(JIRA_TRACKER_BINDING)
    assert jira.adapter_identity == JIRA_TRACKER_BINDING
    swapped_slot = _swap_one_slot(
        port=Port.TRACKER,
        base_adapter=_base_tracker_adapter(),
        alternate_adapter=jira,
    )
    assert swapped_slot.adapter_identifier == JIRA_TRACKER_BINDING
    assert swapped_slot.binding_config["binding"] == JIRA_TRACKER_BINDING


def test_added_gitlab_source_host_binding_swap_cell_requires_no_pipeline_change() -> None:
    gitlab = _configured_source_host_adapter(GITLAB_SOURCE_HOST_BINDING)
    assert gitlab.adapter_identity == GITLAB_SOURCE_HOST_BINDING
    swapped_slot = _swap_one_slot(
        port=Port.SOURCE_HOST,
        base_adapter=_base_source_host_adapter(),
        alternate_adapter=gitlab,
    )
    assert swapped_slot.adapter_identifier == GITLAB_SOURCE_HOST_BINDING
    assert swapped_slot.binding_config["binding"] == GITLAB_SOURCE_HOST_BINDING


def test_added_named_bindings_resolve_from_configured_connectors_without_pipeline_change() -> None:
    tracker, source_host = resolve_configured_tracker_source_host_adapters(
        (
            {"present": True, "status": "active", "connector_type_id": "jira"},
            {"present": True, "status": "active", "connector_type_id": "gitlab"},
        ),
    )
    assert tracker is not None
    assert source_host is not None
    assert tracker.adapter_identity == JIRA_TRACKER_BINDING
    assert source_host.adapter_identity == GITLAB_SOURCE_HOST_BINDING
    digest_before = _graph_digest(PIPELINE_GRAPH_DEFINITION)
    before = json.loads(json.dumps(PIPELINE_GRAPH_DEFINITION))
    snapshots = build_slot_snapshots(
        graph_json=PIPELINE_GRAPH_DEFINITION,
        tracker_binding=tracker,
        source_host_binding=source_host,
    )
    assert _graph_digest(PIPELINE_GRAPH_DEFINITION) == digest_before
    assert before == PIPELINE_GRAPH_DEFINITION
    assert _slot(snapshots, "tracker").adapter_identifier == JIRA_TRACKER_BINDING
    assert _slot(snapshots, "source_host").adapter_identifier == GITLAB_SOURCE_HOST_BINDING
    serialized = json.dumps(PIPELINE_GRAPH_DEFINITION, sort_keys=True)
    assert JIRA_TRACKER_BINDING not in serialized
    assert GITLAB_SOURCE_HOST_BINDING not in serialized
