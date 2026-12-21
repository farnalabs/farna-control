"""Fault-injected binding proofs for the tracker and source-host ports (TRK-04)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.binding_snapshot import build_slot_snapshots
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
    validate_binding_manifest_payload,
)


def _payload_with_required_removed(port: Port, capability: str) -> dict[str, Any]:
    payload = reference_binding_payload(port)
    payload["required_capabilities"] = [value for value in payload["required_capabilities"] if value != capability]
    return payload


def _payload_with_optional_removed(port: Port, capability: str) -> dict[str, Any]:
    payload = reference_binding_payload(port)
    payload["optional_capabilities"] = [value for value in payload["optional_capabilities"] if value != capability]
    return payload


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
    payload = _payload_with_optional_removed(Port.SOURCE_HOST, CAPABILITY_REPO_WRITE)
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
    payload = _payload_with_required_removed(Port.TRACKER, CAPABILITY_TICKET_READ)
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
    payload = _payload_with_required_removed(Port.SOURCE_HOST, CAPABILITY_PULL_REQUEST_CREATE)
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


def _valid_payload() -> dict[str, Any]:
    return reference_binding_payload(Port.TRACKER)


@pytest.mark.parametrize(
    ("mutate", "message"),
    ids=[
        "not-mapping",
        "wrong-port",
        "unknown-contract-version",
        "incompatible-contract-version",
        "adapter-not-mapping",
        "adapter-identifier-blank",
        "adapter-version-blank",
        "adapter-digest-invalid",
        "required-not-list",
        "unknown-capability",
        "duplicate-capability",
        "required-optional-overlap",
        "degraded-modes-not-list",
        "degraded-mode-not-mapping",
        "degraded-mode-name-blank",
        "degraded-mode-capability-blank",
        "duplicate-degraded-mode",
        "unknown-degraded-capability",
        "degraded-capability-supported",
        "degraded-reason-blank",
        "degraded-effect-blank",
        "observability-not-list",
        "observability-empty-event",
        "duplicate-observability-event",
        "unknown-observability-event",
        "private-events-not-list",
        "private-event-collision",
        "configuration-schema-not-mapping",
        "configuration-schema-not-object",
    ],
    argvalues=[
        (lambda payload: "not-a-mapping", "must be a mapping"),
        (lambda payload: {**payload, "port": "source_host"}, "does not match expected port"),
        (lambda payload: {**payload, "contract_version": "v1"}, "unknown contract version"),
        (lambda payload: {**payload, "contract_version": "2.0"}, "incompatible contract version"),
        (lambda payload: {**payload, "adapter": "linear"}, "adapter identity mapping"),
        (lambda payload: {**payload, "adapter": {**payload["adapter"], "identifier": " "}}, "adapter identifier"),
        (lambda payload: {**payload, "adapter": {**payload["adapter"], "version": ""}}, "adapter version"),
        (lambda payload: {**payload, "adapter": {**payload["adapter"], "digest": "sha256:bad"}}, "sha256 digest"),
        (lambda payload: {**payload, "required_capabilities": "ticket.read"}, "must be a list of capability names"),
        (lambda payload: {**payload, "required_capabilities": ["ticket.read", "made.up"]}, "Unknown capability"),
        (lambda payload: {**payload, "required_capabilities": ["ticket.read", "ticket.read"]}, "Duplicate capability"),
        (lambda payload: {**payload, "optional_capabilities": ["ticket.read"]}, "both required and optional"),
        (lambda payload: {**payload, "degraded_modes": "none"}, "degraded_modes"),
        (lambda payload: {**payload, "degraded_modes": ["bad"]}, "degraded mode"),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "name": " "}]}, "record a name"),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "capability": " "}]}, "record a capability"),
        (
            lambda payload: {**payload, "degraded_modes": [payload["degraded_modes"][0], payload["degraded_modes"][0]]},
            "Duplicate degraded mode",
        ),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "capability": "made.up"}]}, "Unknown degraded-mode capability"),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "capability": "ticket.read"}]}, "declared as supported"),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "reason": " "}]}, "must record a reason"),
        (lambda payload: {**payload, "degraded_modes": [{**payload["degraded_modes"][0], "effect": " "}]}, "must record an effect"),
        (lambda payload: {**payload, "observability_events": "tracker.read"}, "observability_events"),
        (lambda payload: {**payload, "observability_events": [" "]}, "non-empty strings"),
        (lambda payload: {**payload, "observability_events": ["tracker.read", "tracker.read"]}, "Duplicate event"),
        (lambda payload: {**payload, "observability_events": ["invented.event"]}, "Unknown governance event"),
        (lambda payload: {**payload, "adapter_private_events": "private.event"}, "adapter_private_events"),
        (lambda payload: {**payload, "adapter_private_events": ["tracker.read"]}, "collides with the governance envelope"),
        (lambda payload: {**payload, "configuration_schema": []}, "object configuration schema"),
        (lambda payload: {**payload, "configuration_schema": {"type": "array"}}, "object configuration schema"),
    ],
)
def test_closed_binding_payload_validation_rejects_corrupt_manifests(mutate: Any, message: str) -> None:
    payload = mutate(_valid_payload())
    with pytest.raises(ReferenceBindingError, match=message):
        validate_binding_manifest_payload(Port.TRACKER, payload)


def test_closed_binding_payload_validation_accepts_the_reference_bindings() -> None:
    tracker = reference_binding_payload(Port.TRACKER)
    source_host = reference_binding_payload(Port.SOURCE_HOST)
    assert validate_binding_manifest_payload(Port.TRACKER, tracker) == tracker
    assert validate_binding_manifest_payload(Port.SOURCE_HOST, source_host) == source_host


def test_mint_refuses_unknown_capability_and_incompatible_contract_version_payloads() -> None:
    unknown = _valid_payload()
    unknown["required_capabilities"] = [*unknown["required_capabilities"], "made.up.capability"]
    with pytest.raises(ReferenceBindingError, match="Unknown capability"):
        build_slot_snapshots(tracker_binding=unknown)
    incompatible = _valid_payload()
    incompatible["contract_version"] = "9.9"
    with pytest.raises(ReferenceBindingError, match="incompatible contract version"):
        build_slot_snapshots(tracker_binding=incompatible)
