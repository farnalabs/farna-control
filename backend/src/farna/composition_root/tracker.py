"""Composition-root assembly for the tracker port.

This is the only production module that imports and assembles the concrete
tracker adapter. It exposes the named Beta tracker binding, its closed
capability manifest, the conformance-kit registration gate and the binding
decision used at mint.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from farna.adapters.tracker import JiraTrackerAdapter, TrackerAdapter
from farna.composition_root._binding import build_adapter_for_connector_type, require_port_binding
from farna.connectors.jira import JiraConnector
from farna.connectors.linear import LinearConnector
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.ports import BindingDecision
from farna.ports.tracker import TRACKER_OPTIONAL_CAPABILITIES, TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import (
    BETA_TRACKER_BINDING,
    JIRA_TRACKER_BINDING,
    REFERENCE_ADAPTER_VERSION,
    STRUCTURAL_PROBE_CREDENTIAL,
    named_binding_identity_error,
    named_binding_payload,
    reference_binding_payload,
)

BETA_TRACKER_BINDING_NAME = BETA_TRACKER_BINDING


def build_tracker_adapter(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
    allowed_operations: object = None,
    visibility: str = "org",
    connector_type_id: str | None = None,
) -> TrackerAdapter:
    """Assemble the named Beta tracker adapter for a bound tracker connector."""
    return TrackerAdapter(
        connector,
        adapter_identity=BETA_TRACKER_BINDING,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
        allowed_operations=allowed_operations,
        visibility=visibility,
        connector_type_id=connector_type_id,
    )


def build_jira_tracker_adapter(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
    allowed_operations: object = None,
    visibility: str = "org",
    connector_type_id: str | None = None,
) -> JiraTrackerAdapter:
    """Assemble the named Jira tracker adapter for a bound Jira connector."""
    return JiraTrackerAdapter(
        connector,
        adapter_identity=JIRA_TRACKER_BINDING,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
        allowed_operations=allowed_operations,
        visibility=visibility,
        connector_type_id=connector_type_id,
    )


def build_tracker_adapter_for_connector_type(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None = None,
) -> TrackerAdapter | None:
    """Assemble a named tracker adapter for a configured tracker connector type.

    Returns ``None`` for a connector type that has no named tracker binding.
    Each named binding carries its concrete connector implementation; the
    capability probe is structural and makes no network request, so no live
    credential is resolved at mint (credentials are resolved by the connector
    hub at execution time). The configured connector surface's ACL limits the
    capabilities the probe observes and the adapter gates its operations with
    the same ACL.
    """
    normalized = connector_type_id.strip().lower() if isinstance(connector_type_id, str) else ""
    if normalized == BETA_TRACKER_BINDING:
        return build_adapter_for_connector_type(
            connector_type_id,
            connector_surface,
            binding_identity=BETA_TRACKER_BINDING,
            connector_factory=lambda: LinearConnector(token=STRUCTURAL_PROBE_CREDENTIAL),
            build_adapter=build_tracker_adapter,
            required_capabilities=TRACKER_REQUIRED_CAPABILITIES,
        )
    if normalized == JIRA_TRACKER_BINDING:
        return build_adapter_for_connector_type(
            connector_type_id,
            connector_surface,
            binding_identity=JIRA_TRACKER_BINDING,
            connector_factory=_structural_jira_connector,
            build_adapter=build_jira_tracker_adapter,
            required_capabilities=TRACKER_REQUIRED_CAPABILITIES,
        )
    return None


def _structural_jira_connector() -> JiraConnector:
    return JiraConnector(
        instance="structural-probe.invalid",
        creds={"token": STRUCTURAL_PROBE_CREDENTIAL},
    )


def tracker_capability_manifest(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
    adapter_identifier: str = BETA_TRACKER_BINDING,
) -> CapabilityManifest:
    """Build the closed capability manifest for a named bound tracker adapter."""
    if adapter_identifier == JIRA_TRACKER_BINDING:
        return build_jira_tracker_adapter(
            connector,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
        ).manifest()
    if adapter_identifier != BETA_TRACKER_BINDING:
        raise named_binding_identity_error(Port.TRACKER, adapter_identifier)
    return build_tracker_adapter(
        connector,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    ).manifest()


def tracker_binding_manifest_payload(adapter_identifier: str = BETA_TRACKER_BINDING) -> dict[str, Any]:
    """Return the closed manifest payload recorded for a named tracker binding."""
    payload = reference_binding_payload(Port.TRACKER) if adapter_identifier == BETA_TRACKER_BINDING else named_binding_payload(Port.TRACKER, adapter_identifier)
    return load_capability_manifest(payload).model_dump(mode="json")


def register_tracker_adapter(
    connector: Any | None,
    registry: ConformanceKitRegistry,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
    adapter_identifier: str = BETA_TRACKER_BINDING,
) -> AdapterRegistration:
    """Register a named tracker adapter through the conformance kit gate."""
    return register_adapter(
        registry,
        tracker_capability_manifest(
            connector,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
            adapter_identifier=adapter_identifier,
        ),
    )


def require_tracker_binding(
    source: Any | None = None,
    *,
    required_capabilities: Iterable[str] = TRACKER_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = TRACKER_OPTIONAL_CAPABILITIES,
) -> BindingDecision:
    """Return the eligible tracker binding decision or raise a named refusal."""
    return require_port_binding(
        source,
        build_adapter=build_tracker_adapter,
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )


__all__ = [
    "BETA_TRACKER_BINDING_NAME",
    "build_jira_tracker_adapter",
    "build_tracker_adapter",
    "build_tracker_adapter_for_connector_type",
    "register_tracker_adapter",
    "require_tracker_binding",
    "tracker_binding_manifest_payload",
    "tracker_capability_manifest",
]
