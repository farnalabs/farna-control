"""Fault-injected binding proofs for the tracker and source-host ports (TRK-04)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

import farna.ports as ports_module
from farna.binding_snapshot import build_slot_snapshots
from farna.composition_root import build_source_host_adapter, build_tracker_adapter
from farna.core.capability_manifest import (
    CapabilityManifest,
    IncompatibleContractVersionError,
    UnknownCapabilityError,
    load_capability_manifest,
)
from farna.port_contracts import Port
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    DELTA_REASON_NOT_OBSERVED,
    DELTA_REASON_PROBE_FAILED,
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingRefusedError,
    CapabilityProbeResult,
)
from farna.ports.source_host import (
    CAPABILITY_PULL_REQUEST_CREATE,
    CAPABILITY_REPO_WRITE,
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
    BETA_SOURCE_HOST_BINDING,
    BETA_TRACKER_BINDING,
    ReferenceBindingError,
    reference_adapter_digest,
    reference_binding_payload,
    reference_degraded_modes,
)


@dataclass(frozen=True)
class _StaticSlotBinding:
    """Adapter-shaped binding with explicit manifest and probe facts."""

    _manifest: CapabilityManifest
    _probe: CapabilityProbeResult

    def manifest(self) -> CapabilityManifest:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return self._probe


class _FakeTrackerConnector:
    async def resolve(self, issue_ref: str) -> dict[str, Any]:
        return {"id": issue_ref, "identifier": issue_ref, "title": "Test", "status": "open", "assignee": "Dana"}

    async def update_status(self, issue_ref: str, status: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "status": status}

    async def comment(self, issue_ref: str, body: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "comment_id": "cm-1", "body": body}

    async def get_comments(self, issue_ref: str) -> list[dict[str, Any]]:
        del issue_ref
        return []


class _NoListTrackerConnector(_FakeTrackerConnector):
    pass


class _FakeSourceHostConnector:
    async def query(self, query: Any) -> Any:
        del query
        return {"records": []}

    async def write(self, payload: Any) -> dict[str, Any]:
        del payload
        return {"ok": True}

    async def create_branch(self, repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        del repo, branch, from_ref
        return {"ref": "refs/heads/feature/test"}

    async def get_branch(self, repo: str, branch: str) -> dict[str, Any]:
        del repo
        return {"ref": f"refs/heads/{branch}"}

    async def get_repository(self, repo: str) -> dict[str, Any]:
        return {"full_name": repo}


def _binding_from_payload(
    port: Port,
    payload: dict[str, Any],
    *,
    observed: frozenset[str] | None = None,
    succeeded: bool = True,
    probe_port: str | None = None,
    probe_contract_version: str | None = None,
) -> _StaticSlotBinding:
    manifest = load_capability_manifest(payload)
    resolved_observed = manifest.supported_capabilities if observed is None else observed
    probe = CapabilityProbeResult(
        port=probe_port if probe_port is not None else manifest.port.value,
        contract_version=probe_contract_version if probe_contract_version is not None else manifest.contract_version,
        observed_capabilities=resolved_observed,
        succeeded=succeeded,
    )
    return _StaticSlotBinding(manifest, probe)


def _manifest_with_required_removed(port: Port, capability: str) -> dict[str, Any]:
    payload = reference_binding_payload(port)
    payload["required_capabilities"] = [value for value in payload["required_capabilities"] if value != capability]
    return payload


def _manifest_with_optional_removed(port: Port, capability: str) -> dict[str, Any]:
    payload = reference_binding_payload(port)
    payload["optional_capabilities"] = [value for value in payload["optional_capabilities"] if value != capability]
    return payload


def _slot(snapshots: tuple[Any, ...], slot: str) -> Any:
    return next(snapshot for snapshot in snapshots if snapshot.slot == slot)


def _bound_tracker_adapter(connector: Any | None = None) -> Any:
    return build_tracker_adapter(connector if connector is not None else _FakeTrackerConnector())


def _bound_source_host_adapter(connector: Any | None = None) -> Any:
    return build_source_host_adapter(connector if connector is not None else _FakeSourceHostConnector())


def test_default_snapshot_records_honest_unbound_tracker_and_source_host_slots() -> None:
    snapshots = build_slot_snapshots()
    for slot in (Port.TRACKER.value, Port.SOURCE_HOST.value):
        snapshot = _slot(snapshots, slot)
        assert snapshot.adapter_identifier == f"unbound:{slot}"
        assert not snapshot.resolved_capabilities
        assert {delta.capability for delta in snapshot.capability_deltas} == set(_contract_capabilities(slot))
        assert all(delta.reason == "unbound" for delta in snapshot.capability_deltas)


def _contract_capabilities(slot: str) -> frozenset[str]:
    from farna.port_contracts import port_contract

    return port_contract(Port(slot)).capabilities


def test_bound_snapshot_records_named_beta_tracker_and_source_host_adapters() -> None:
    snapshots = build_slot_snapshots(
        tracker_binding=_bound_tracker_adapter(),
        source_host_binding=_bound_source_host_adapter(),
    )
    tracker = _slot(snapshots, Port.TRACKER.value)
    source_host = _slot(snapshots, Port.SOURCE_HOST.value)
    assert tracker.adapter_identifier == BETA_TRACKER_BINDING
    assert tracker.adapter_version == "1"
    assert tracker.adapter_digest == reference_adapter_digest(Port.TRACKER)
    assert tracker.manifest_digest.startswith("sha256:")
    assert tracker.resolved_capabilities == (CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE)
    assert tracker.binding_config["binding"] == BETA_TRACKER_BINDING
    assert source_host.adapter_identifier == BETA_SOURCE_HOST_BINDING
    assert source_host.adapter_digest == reference_adapter_digest(Port.SOURCE_HOST)
    assert set(source_host.resolved_capabilities) == {*SOURCE_HOST_REQUIRED_CAPABILITIES, CAPABILITY_REPO_WRITE}
    assert not source_host.capability_deltas
    tracker_deltas = {delta.capability: delta for delta in tracker.capability_deltas}
    assert set(tracker_deltas) == {CAPABILITY_WORK_ITEM_LIST}
    assert tracker_deltas[CAPABILITY_WORK_ITEM_LIST].required is False


def test_absent_optional_tracker_capability_records_named_displayed_delta() -> None:
    snapshots = build_slot_snapshots(tracker_binding=_bound_tracker_adapter())
    tracker = _slot(snapshots, Port.TRACKER.value)
    delta = next(entry for entry in tracker.capability_deltas if entry.capability == CAPABILITY_WORK_ITEM_LIST)
    declared_mode = reference_degraded_modes(Port.TRACKER)[0]
    row = delta.display_row()
    assert row["port"] == Port.TRACKER.value
    assert row["adapter_identifier"] == BETA_TRACKER_BINDING
    assert row["adapter_version"] == "1"
    assert row["capability"] == CAPABILITY_WORK_ITEM_LIST
    assert row["requirement"] == "optional"
    assert row["reason"] == declared_mode["reason"]
    assert row["effect"] == declared_mode["effect"]
    assert row["reference"] == f"binding_snapshot.tracker:{BETA_TRACKER_BINDING}"
    record = tracker.to_record()
    recorded = next(entry for entry in record["capability_deltas"] if entry["capability"] == CAPABILITY_WORK_ITEM_LIST)
    assert recorded["adapter_identifier"] == BETA_TRACKER_BINDING
    assert recorded["adapter_version"] == "1"
    assert recorded["required"] is False
    assert recorded["reason"] == declared_mode["reason"]
    assert recorded["effect"] == declared_mode["effect"]
    assert recorded["reference"] == f"binding_snapshot.tracker:{BETA_TRACKER_BINDING}"


def test_declared_optional_capability_not_observed_by_probe_records_not_observed_delta() -> None:
    from farna.adapters.tracker import TrackerAdapter

    adapter = TrackerAdapter(
        _NoListTrackerConnector(),
        optional_capabilities=(CAPABILITY_WORK_ITEM_LIST,),
    )
    assert adapter.manifest().supported_capabilities == frozenset(
        {CAPABILITY_TICKET_LINK, CAPABILITY_TICKET_READ, CAPABILITY_TICKET_WRITE, CAPABILITY_WORK_ITEM_LIST},
    )
    assert CAPABILITY_WORK_ITEM_LIST not in adapter.probe().observed_capabilities
    snapshots = build_slot_snapshots(tracker_binding=adapter)
    tracker = _slot(snapshots, Port.TRACKER.value)
    delta = next(entry for entry in tracker.capability_deltas if entry.capability == CAPABILITY_WORK_ITEM_LIST)
    assert delta.reason == DELTA_REASON_NOT_OBSERVED
    assert "Optional capability" in delta.effect
    assert CAPABILITY_WORK_ITEM_LIST not in tracker.resolved_capabilities


def test_fault_injected_absent_optional_source_host_capability_records_and_displays_delta() -> None:
    payload = _manifest_with_optional_removed(Port.SOURCE_HOST, CAPABILITY_REPO_WRITE)
    snapshots = build_slot_snapshots(source_host_binding=_binding_from_payload(Port.SOURCE_HOST, payload))
    source_host = _slot(snapshots, Port.SOURCE_HOST.value)
    delta = next(entry for entry in source_host.capability_deltas if entry.capability == CAPABILITY_REPO_WRITE)
    assert delta.port is Port.SOURCE_HOST
    assert delta.adapter_identifier == BETA_SOURCE_HOST_BINDING
    assert delta.adapter_version == "1"
    assert delta.required is False
    assert delta.reason == DELTA_REASON_NOT_DECLARED
    assert "Optional capability" in delta.effect
    assert delta.reference == f"binding_snapshot.source_host:{BETA_SOURCE_HOST_BINDING}"
    row = delta.display_row()
    assert row["requirement"] == "optional"
    assert row["adapter_identifier"] == BETA_SOURCE_HOST_BINDING
    assert row["capability"] == CAPABILITY_REPO_WRITE
    assert row["effect"] == delta.effect
    assert row["reference"] == delta.reference


def test_prov_05_fault_injected_adapter_missing_required_capability_refuses_at_mint_naming_port_capability_adapter() -> None:
    payload = _manifest_with_required_removed(Port.TRACKER, CAPABILITY_TICKET_READ)
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(tracker_binding=_binding_from_payload(Port.TRACKER, payload))
    error = exc_info.value
    message = str(error)
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert f"port '{Port.TRACKER.value}'" in message
    assert f"missing required capabilities: {CAPABILITY_TICKET_READ}" in message
    assert f"adapter '{BETA_TRACKER_BINDING}'" in message


def test_prov_05_fault_injected_adapter_missing_optional_capability_records_named_delta_attached_to_snapshot() -> None:
    payload = _manifest_with_optional_removed(Port.SOURCE_HOST, CAPABILITY_REPO_WRITE)
    snapshots = build_slot_snapshots(source_host_binding=_binding_from_payload(Port.SOURCE_HOST, payload))
    source_host = _slot(snapshots, Port.SOURCE_HOST.value)
    delta = next(entry for entry in source_host.capability_deltas if entry.capability == CAPABILITY_REPO_WRITE)
    assert delta.port is Port.SOURCE_HOST
    assert delta.contract_version == "1.0"
    assert delta.adapter_identifier == BETA_SOURCE_HOST_BINDING
    assert delta.adapter_version == "1"
    assert delta.capability == CAPABILITY_REPO_WRITE
    assert delta.required is False
    assert delta.reason == DELTA_REASON_NOT_DECLARED
    assert delta.effect.strip()
    assert delta.reference == f"binding_snapshot.source_host:{BETA_SOURCE_HOST_BINDING}"
    assert all(value.strip() for value in delta.display_row().values())
    assert source_host.to_record()["capability_deltas"] == [delta.model_dump(mode="json")]


def test_missing_required_tracker_capability_fails_closed_at_mint_with_named_error() -> None:
    payload = _manifest_with_required_removed(Port.TRACKER, CAPABILITY_TICKET_READ)
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(tracker_binding=_binding_from_payload(Port.TRACKER, payload))
    error = exc_info.value
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert error.adapter_identity == BETA_TRACKER_BINDING
    assert error.decision.port == Port.TRACKER.value
    assert error.decision.missing_required == (CAPABILITY_TICKET_READ,)
    assert CAPABILITY_TICKET_READ in str(error)
    assert Port.TRACKER.value in str(error)
    assert BETA_TRACKER_BINDING in str(error)


def test_missing_required_source_host_capability_fails_closed_at_mint_with_named_error() -> None:
    payload = _manifest_with_required_removed(Port.SOURCE_HOST, CAPABILITY_PULL_REQUEST_CREATE)
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(source_host_binding=_binding_from_payload(Port.SOURCE_HOST, payload))
    error = exc_info.value
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert error.adapter_identity == BETA_SOURCE_HOST_BINDING
    assert error.decision.port == Port.SOURCE_HOST.value
    assert error.decision.missing_required == (CAPABILITY_PULL_REQUEST_CREATE,)
    assert CAPABILITY_PULL_REQUEST_CREATE in str(error)
    assert Port.SOURCE_HOST.value in str(error)
    assert BETA_SOURCE_HOST_BINDING in str(error)


def test_mint_uses_the_single_core_decision_for_port_mismatch_contract_mismatch_undeclared_and_probe_failure() -> None:
    base_payload = reference_binding_payload(Port.TRACKER)
    cases = (
        ("probe-port-mismatch", {"probe_port": "source_host"}, REFUSAL_PORT_MISMATCH),
        ("probe-contract-mismatch", {"probe_contract_version": "2.0"}, REFUSAL_CONTRACT_VERSION_MISMATCH),
        ("probe-undeclared-capability", {"observed": frozenset({*TRACKER_REQUIRED_CAPABILITIES, CAPABILITY_WORK_ITEM_LIST})}, REFUSAL_UNDECLARED_CAPABILITY),
        ("probe-failed", {"succeeded": False}, REFUSAL_PROBE_FAILED),
    )
    for label, overrides, expected_code in cases:
        binding = _binding_from_payload(Port.TRACKER, dict(base_payload), **overrides)
        with pytest.raises(BindingRefusedError) as exc_info:
            build_slot_snapshots(tracker_binding=binding)
        assert exc_info.value.code == expected_code, label
        assert exc_info.value.adapter_identity == BETA_TRACKER_BINDING
        assert exc_info.value.decision.port == Port.TRACKER.value


def test_probe_failure_records_probe_failed_delta_reason_through_the_core_decision() -> None:
    payload = reference_binding_payload(Port.TRACKER)
    binding = _binding_from_payload(Port.TRACKER, payload, succeeded=False)
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(tracker_binding=binding)
    deltas = {delta.capability: delta for delta in exc_info.value.decision.capability_deltas}
    assert deltas[CAPABILITY_WORK_ITEM_LIST].reason == DELTA_REASON_PROBE_FAILED


def test_duplicate_missing_required_capability_helper_is_removed_from_ports() -> None:
    assert not hasattr(ports_module, "missing_required_capability_error")


def test_required_capability_sets_match_the_declared_reference_bindings() -> None:
    tracker_payload = reference_binding_payload(Port.TRACKER)
    source_host_payload = reference_binding_payload(Port.SOURCE_HOST)
    assert tuple(tracker_payload["required_capabilities"]) == tuple(sorted(TRACKER_REQUIRED_CAPABILITIES))
    assert tuple(source_host_payload["required_capabilities"]) == tuple(sorted(SOURCE_HOST_REQUIRED_CAPABILITIES))


def test_reference_binding_payloads_validate_against_the_closed_manifest_schema() -> None:
    for port in (Port.TRACKER, Port.SOURCE_HOST):
        manifest = load_capability_manifest(reference_binding_payload(port))
        assert manifest.port is port
        assert manifest.claimable_as_supported() is False


def test_closed_manifest_schema_rejects_unknown_capability_and_major_contract_version() -> None:
    unknown = reference_binding_payload(Port.TRACKER)
    unknown["required_capabilities"] = [*unknown["required_capabilities"], "made.up.capability"]
    with pytest.raises(UnknownCapabilityError):
        load_capability_manifest(unknown)
    incompatible = reference_binding_payload(Port.TRACKER)
    incompatible["contract_version"] = "9.9"
    with pytest.raises(IncompatibleContractVersionError):
        load_capability_manifest(incompatible)


def test_snapshot_binding_requires_a_validated_closed_manifest_adapter_with_probe() -> None:
    with pytest.raises(ReferenceBindingError, match="validated closed capability manifest"):
        build_slot_snapshots(tracker_binding=reference_binding_payload(Port.TRACKER))

    source_host_manifest = load_capability_manifest(reference_binding_payload(Port.SOURCE_HOST))
    with pytest.raises(ReferenceBindingError, match="does not match the closed port contract"):
        build_slot_snapshots(tracker_binding=source_host_manifest)

    tracker_manifest = load_capability_manifest(reference_binding_payload(Port.TRACKER))
    with pytest.raises(ReferenceBindingError, match="capability probe result"):
        build_slot_snapshots(tracker_binding=tracker_manifest)


def test_bound_binding_rejects_a_manifest_method_returning_a_non_manifest_value() -> None:
    class _NonManifestBinding:
        def manifest(self) -> dict[str, str]:
            return {"port": "tracker"}

        def probe(self) -> CapabilityProbeResult:
            return CapabilityProbeResult(
                port="tracker",
                contract_version="1.0",
                observed_capabilities=frozenset(TRACKER_REQUIRED_CAPABILITIES),
                succeeded=True,
            )

    with pytest.raises(ReferenceBindingError, match="validated closed capability manifest"):
        build_slot_snapshots(tracker_binding=_NonManifestBinding())


def test_resolve_configured_slot_binding_covers_non_matching_and_invalid_surfaces() -> None:
    from farna.binding_snapshot.mint import resolve_configured_slot_binding

    sentinel = object()
    surfaces: Any = (
        "not-a-mapping",
        {"present": False, "status": "active", "connector_type_id": "linear"},
        {"present": True, "status": "disabled", "connector_type_id": "linear"},
        {"present": True, "status": "active", "connector_type_id": "github"},
        {"present": True, "status": "active", "connector_type_id": "linear"},
    )
    assert resolve_configured_slot_binding(surfaces, connector_type_id="linear", build_adapter=lambda _type, _surface: None) is None
    assert resolve_configured_slot_binding(surfaces, connector_type_id="linear", build_adapter=lambda _type, _surface: sentinel) is sentinel
