"""Composition-root binding resolution for runs created through the API surface.

The API layer is outside the core import closure, so it can resolve the concrete
tracker and source-host adapters from the composition root and hand the
resolver to ``create_run``. Core-originated runs use the same closed manifest
and structural probe facts through the adapter-free shared binding module.
"""

from __future__ import annotations

from typing import Any


def resolve_configured_tracker_source_host_adapters(
    conformance_connectors: tuple[dict[str, Any], ...],
) -> tuple[Any | None, Any | None]:
    """Resolve real tracker/source-host adapters for graph-bound configured connectors."""
    from farna.binding_snapshot.mint import resolve_configured_slot_binding
    from farna.composition_root.source_host import build_source_host_adapter_for_connector_type
    from farna.composition_root.tracker import build_tracker_adapter_for_connector_type
    from farna.reference_bindings import SOURCE_HOST_BINDING_IDENTIFIERS, TRACKER_BINDING_IDENTIFIERS

    tracker = resolve_configured_slot_binding(
        conformance_connectors,
        connector_type_ids=TRACKER_BINDING_IDENTIFIERS,
        build_adapter=build_tracker_adapter_for_connector_type,
    )
    source_host = resolve_configured_slot_binding(
        conformance_connectors,
        connector_type_ids=SOURCE_HOST_BINDING_IDENTIFIERS,
        build_adapter=build_source_host_adapter_for_connector_type,
    )
    return tracker, source_host


__all__ = ["resolve_configured_tracker_source_host_adapters"]
