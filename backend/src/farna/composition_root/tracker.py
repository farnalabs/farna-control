"""Composition-root assembly for the tracker port.

This is the only production module that imports and assembles the concrete
tracker adapter. It exposes the named Beta tracker binding, its closed
capability manifest, the conformance-kit registration gate and the binding
decision used at mint.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from farna.adapters.tracker import TrackerAdapter
from farna.connectors.linear import LinearConnector
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.core.controller import decide_binding
from farna.ports import BindingDecision, BindingRefusedError
from farna.ports.tracker import TRACKER_OPTIONAL_CAPABILITIES, TRACKER_REQUIRED_CAPABILITIES
from farna.reference_bindings import BETA_TRACKER_BINDING, REFERENCE_ADAPTER_VERSION, reference_binding_payload
from farna.tracker_source_host_bindings import probe_satisfies_required_capabilities

BETA_TRACKER_BINDING_NAME = BETA_TRACKER_BINDING
_STRUCTURAL_PROBE_CREDENTIAL = "structural-probe-no-credentials"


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


def build_tracker_adapter_for_connector_type(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None = None,
) -> TrackerAdapter | None:
    """Assemble the Beta tracker adapter for a configured tracker connector type.

    Returns ``None`` for a connector type that is not the named Beta tracker
    binding. The adapter already carries the concrete Linear connector
    implementation configured for that instance type; the capability probe is
    structural and makes no network request, so no live credential is resolved
    at mint (credentials are resolved by the connector hub at execution time).
    The configured connector surface's ACL limits the capabilities the probe
    observes and the adapter gates its operations with the same ACL.
    """
    if not isinstance(connector_type_id, str) or connector_type_id.strip().lower() != BETA_TRACKER_BINDING:
        return None
    surface = connector_surface or {}
    adapter = build_tracker_adapter(
        LinearConnector(token=_STRUCTURAL_PROBE_CREDENTIAL),
        allowed_operations=surface.get("allowed_operations"),
        visibility=str(surface.get("visibility", "org") or "org"),
        connector_type_id=BETA_TRACKER_BINDING,
    )
    if not probe_satisfies_required_capabilities(adapter.probe(), TRACKER_REQUIRED_CAPABILITIES):
        return None
    return adapter


def tracker_capability_manifest(
    connector: Any | None = None,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> CapabilityManifest:
    """Build the closed capability manifest for the bound tracker adapter."""
    return build_tracker_adapter(
        connector,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    ).manifest()


def tracker_binding_manifest_payload() -> dict[str, Any]:
    """Return the closed manifest payload recorded for the Beta tracker binding."""
    return load_capability_manifest(reference_binding_payload(Port.TRACKER)).model_dump(mode="json")


def register_tracker_adapter(
    connector: Any | None,
    registry: ConformanceKitRegistry,
    *,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> AdapterRegistration:
    """Register the tracker adapter through the conformance kit gate."""
    return register_adapter(
        registry,
        tracker_capability_manifest(
            connector,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
        ),
    )


def require_tracker_binding(
    source: Any | None = None,
    *,
    required_capabilities: Iterable[str] = TRACKER_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = TRACKER_OPTIONAL_CAPABILITIES,
) -> BindingDecision:
    """Return the eligible tracker binding decision or raise a named refusal."""
    adapter = _resolve_tracker_adapter(source)
    manifest = adapter.manifest()
    decision = decide_binding(
        manifest,
        adapter.probe(),
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=str(manifest.adapter.identifier))
    return decision


def _resolve_tracker_adapter(source: Any | None) -> Any:
    if source is None:
        return build_tracker_adapter(None)
    if callable(getattr(source, "manifest", None)) and callable(getattr(source, "probe", None)):
        return source
    return build_tracker_adapter(source)


__all__ = [
    "BETA_TRACKER_BINDING_NAME",
    "build_tracker_adapter",
    "build_tracker_adapter_for_connector_type",
    "register_tracker_adapter",
    "require_tracker_binding",
    "tracker_binding_manifest_payload",
    "tracker_capability_manifest",
]
