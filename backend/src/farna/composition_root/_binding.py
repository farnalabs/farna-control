"""Shared adapter assembly and binding-decision helpers for the composition root."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from farna.core.controller import decide_binding
from farna.ports import BindingDecision, BindingRefusedError
from farna.reference_bindings import STRUCTURAL_PROBE_CREDENTIAL
from farna.tracker_source_host_bindings import probe_satisfies_required_capabilities


def build_adapter_for_connector_type(
    connector_type_id: str,
    connector_surface: Mapping[str, Any] | None,
    *,
    binding_identity: str,
    connector_class: Callable[..., Any],
    build_adapter: Callable[..., Any],
    required_capabilities: Iterable[str],
) -> Any | None:
    if not isinstance(connector_type_id, str) or connector_type_id.strip().lower() != binding_identity:
        return None
    surface = connector_surface or {}
    visibility = str(surface.get("visibility", "org") or "org").strip().lower()
    if visibility not in {"org", "team"}:
        visibility = "team"
    adapter = build_adapter(
        connector_class(token=STRUCTURAL_PROBE_CREDENTIAL),
        allowed_operations=surface.get("allowed_operations"),
        visibility=visibility,
        connector_type_id=binding_identity,
    )
    if not probe_satisfies_required_capabilities(adapter.probe(), required_capabilities):
        return None
    return adapter


def require_port_binding(
    source: Any | None,
    *,
    build_adapter: Callable[..., Any],
    required_capabilities: Iterable[str],
    optional_capabilities: Iterable[str],
) -> BindingDecision:
    adapter = source if source is not None and callable(getattr(source, "manifest", None)) and callable(getattr(source, "probe", None)) else build_adapter(source)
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


__all__ = ["build_adapter_for_connector_type", "require_port_binding"]
