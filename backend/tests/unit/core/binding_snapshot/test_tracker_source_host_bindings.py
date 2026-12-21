"""Fault-injected binding proofs for the tracker and source-host ports (TRK-04)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.binding_snapshot import build_slot_snapshots
from farna.core.capability_manifest import (
    IncompatibleContractVersionError,
    UnknownCapabilityError,
    load_capability_manifest,
)
from farna.port_contracts import Port
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, BindingRefusedError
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
)


def _manifest_with_required_removed(port: Port, capability: str) -> Any:
    payload = reference_binding_payload(port)
    payload["required_capabilities"] = [value for value in payload["required_capabilities"] if value != capability]
    return load_capability_manifest(payload)


def _manifest_with_optional_removed(port: Port, capability: str) -> Any:
    payload = reference_binding_payload(port)
    payload["optional_capabilities"] = [value for value in payload["optional_capabilities"] if value != capability]
    return load_capability_manifest(payload)


def _slot(snapshots: tuple[Any, ...], slot: str) -> Any:
    return next(snapshot for snapshot in snapshots if snapshot.slot == slot)


def test_default_snapshot_binds_named_beta_tracker_and_source_host_bindings() -> None:
    snapshots = build_slot_snapshots()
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
    snapshots = build_slot_snapshots()
    tracker = _slot(snapshots, Port.TRACKER.value)
    delta = next(entry for entry in tracker.capability_deltas if entry.capability == CAPABILITY_WORK_ITEM_LIST)
    row = delta.display_row()
    assert row["port"] == Port.TRACKER.value
    assert row["adapter_identifier"] == BETA_TRACKER_BINDING
    assert row["adapter_version"] == "1"
    assert row["capability"] == CAPABILITY_WORK_ITEM_LIST
    assert row["requirement"] == "optional"
    assert row["reason"] == "not_declared"
    assert row["effect"]
    assert row["reference"] == f"binding_snapshot.tracker:{BETA_TRACKER_BINDING}"
    record = tracker.to_record()
    recorded = next(entry for entry in record["capability_deltas"] if entry["capability"] == CAPABILITY_WORK_ITEM_LIST)
    assert recorded["adapter_identifier"] == BETA_TRACKER_BINDING
    assert recorded["adapter_version"] == "1"
    assert recorded["required"] is False
    assert recorded["reason"]
    assert recorded["effect"]
    assert recorded["reference"]


def test_fault_injected_absent_optional_source_host_capability_records_and_displays_delta() -> None:
    payload = _manifest_with_optional_removed(Port.SOURCE_HOST, CAPABILITY_REPO_WRITE)
    snapshots = build_slot_snapshots(source_host_binding=payload)
    source_host = _slot(snapshots, Port.SOURCE_HOST.value)
    delta = next(entry for entry in source_host.capability_deltas if entry.capability == CAPABILITY_REPO_WRITE)
    assert delta.port is Port.SOURCE_HOST
    assert delta.adapter_identifier == BETA_SOURCE_HOST_BINDING
    assert delta.adapter_version == "1"
    assert delta.required is False
    assert delta.reason == "not_declared"
    assert "Optional capability" in delta.effect
    assert delta.reference == f"binding_snapshot.source_host:{BETA_SOURCE_HOST_BINDING}"
    row = delta.display_row()
    assert row["requirement"] == "optional"
    assert row["adapter_identifier"] == BETA_SOURCE_HOST_BINDING
    assert row["capability"] == CAPABILITY_REPO_WRITE
    assert row["effect"] == delta.effect
    assert row["reference"] == delta.reference


def test_missing_required_tracker_capability_fails_closed_at_mint_with_named_error() -> None:
    payload = _manifest_with_required_removed(Port.TRACKER, CAPABILITY_TICKET_READ)
    with pytest.raises(BindingRefusedError) as exc_info:
        build_slot_snapshots(tracker_binding=payload)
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
        build_slot_snapshots(source_host_binding=payload)
    error = exc_info.value
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert error.adapter_identity == BETA_SOURCE_HOST_BINDING
    assert error.decision.port == Port.SOURCE_HOST.value
    assert error.decision.missing_required == (CAPABILITY_PULL_REQUEST_CREATE,)
    assert CAPABILITY_PULL_REQUEST_CREATE in str(error)
    assert Port.SOURCE_HOST.value in str(error)
    assert BETA_SOURCE_HOST_BINDING in str(error)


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


def test_snapshot_binding_requires_a_validated_closed_manifest_object() -> None:
    with pytest.raises(ReferenceBindingError, match="validated closed capability manifest"):
        build_slot_snapshots(tracker_binding=reference_binding_payload(Port.TRACKER))

    source_host_manifest = load_capability_manifest(reference_binding_payload(Port.SOURCE_HOST))
    with pytest.raises(ReferenceBindingError, match="does not match the closed port contract"):
        build_slot_snapshots(tracker_binding=source_host_manifest)
