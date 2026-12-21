"""Composition-root assembly for the source-host port.

This is the only production module that imports and assembles the concrete
source-host adapter. It exposes the named Beta source-host binding, its closed
capability manifest, the conformance-kit registration gate and the binding
decision used at mint.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from farna.adapters.source_host import SourceHostAdapter
from farna.composition_root._binding import build_adapter_for_connector_type, require_port_binding
from farna.connectors.github import GitHubConnector
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.ports import BindingDecision
from farna.ports.source_host import SOURCE_HOST_OPTIONAL_CAPABILITIES, SOURCE_HOST_REQUIRED_CAPABILITIES
from farna.reference_bindings import BETA_SOURCE_HOST_BINDING, REFERENCE_ADAPTER_VERSION, reference_binding_payload

BETA_SOURCE_HOST_BINDING_NAME = BETA_SOURCE_HOST_BINDING


def build_source_host_adapter(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
    allowed_operations: object = None,
    visibility: str = "org",
    connector_type_id: str | None = None,
) -> SourceHostAdapter:
    """Assemble the named Beta source-host adapter for a bound connector."""
    return SourceHostAdapter(
        connector,
        adapter_identity=BETA_SOURCE_HOST_BINDING,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
        allowed_operations=allowed_operations,
        visibility=visibility,
        connector_type_id=connector_type_id,
    )


def build_source_host_adapter_for_connector_type(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None = None,
) -> SourceHostAdapter | None:
    """Assemble the Beta source-host adapter for a configured source-host connector type.

    Returns ``None`` for a connector type that is not the named Beta source-host
    binding. The adapter already carries the concrete GitHub connector
    implementation configured for that instance type; the capability probe is
    structural and makes no network request, so no live credential is resolved
    at mint (credentials are resolved by the connector hub at execution time).
    The configured connector surface's ACL limits the capabilities the probe
    observes and the adapter gates its operations with the same ACL.
    """
    return build_adapter_for_connector_type(
        connector_type_id,
        connector_surface,
        binding_identity=BETA_SOURCE_HOST_BINDING,
        connector_class=GitHubConnector,
        build_adapter=build_source_host_adapter,
        required_capabilities=SOURCE_HOST_REQUIRED_CAPABILITIES,
    )


def source_host_capability_manifest(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> CapabilityManifest:
    """Build the closed capability manifest for the bound source-host adapter."""
    return build_source_host_adapter(
        connector,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    ).manifest()


def source_host_binding_manifest_payload() -> dict[str, Any]:
    """Return the closed manifest payload recorded for the Beta source-host binding."""
    return load_capability_manifest(reference_binding_payload(Port.SOURCE_HOST)).model_dump(mode="json")


def register_source_host_adapter(
    connector: Any | None,
    registry: ConformanceKitRegistry,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> AdapterRegistration:
    """Register the source-host adapter through the conformance kit gate."""
    return register_adapter(
        registry,
        source_host_capability_manifest(
            connector,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
        ),
    )


def require_source_host_binding(
    source: Any | None = None,
    *,
    required_capabilities: Iterable[str] = SOURCE_HOST_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = SOURCE_HOST_OPTIONAL_CAPABILITIES,
) -> BindingDecision:
    """Return the eligible source-host binding decision or raise a named refusal."""
    return require_port_binding(
        source,
        build_adapter=build_source_host_adapter,
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )


__all__ = [
    "BETA_SOURCE_HOST_BINDING_NAME",
    "build_source_host_adapter",
    "build_source_host_adapter_for_connector_type",
    "register_source_host_adapter",
    "require_source_host_binding",
    "source_host_binding_manifest_payload",
    "source_host_capability_manifest",
]
