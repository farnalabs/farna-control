"""Composition-root assembly for the model-endpoint port."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from farna.adapters.model_endpoint import MAX_PROMPT_CHARS, HttpModelEndpointAdapter, ModelEndpointError
from farna.core.capability_manifest import CapabilityManifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.core.controller import decide_binding
from farna.ports import BindingDecision, BindingRefusedError, PortManifestView
from farna.reference_bindings import LOOPBACK_GATEWAY_BINDING

MODEL_ENDPOINT_BINDING_NAME = LOOPBACK_GATEWAY_BINDING
MODEL_ENDPOINT_MAX_PROMPT_CHARS = MAX_PROMPT_CHARS


def build_model_endpoint_adapter(
    base_url: str,
    *,
    timeout_seconds: float | None = None,
    headers: Mapping[str, str] | None = None,
) -> HttpModelEndpointAdapter:
    """Assemble the HTTP model-endpoint adapter for a gateway base URL."""
    if timeout_seconds is None:
        return HttpModelEndpointAdapter(base_url, headers=headers)
    return HttpModelEndpointAdapter(base_url, timeout_seconds=timeout_seconds, headers=headers)


def model_endpoint_capability_manifest(adapter: HttpModelEndpointAdapter) -> CapabilityManifest:
    """Build the closed capability manifest for the model-endpoint adapter."""
    return adapter.manifest()


def register_model_endpoint_adapter(
    adapter: HttpModelEndpointAdapter,
    registry: ConformanceKitRegistry,
) -> AdapterRegistration:
    """Register the model-endpoint adapter through the conformance kit gate."""
    return register_adapter(registry, model_endpoint_capability_manifest(adapter))


def require_model_endpoint_binding(
    adapter: HttpModelEndpointAdapter,
    *,
    required_capabilities: Iterable[str] | None = None,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible model-endpoint decision or raise a named refusal."""
    manifest = adapter.manifest()
    required = tuple(sorted(manifest.supported_capabilities)) if required_capabilities is None else required_capabilities
    decision = decide_binding(
        PortManifestView(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            supported_capabilities=manifest.supported_capabilities,
        ),
        adapter.probe(),
        required_capabilities=required,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=adapter.adapter_identity)
    return decision


__all__ = [
    "MODEL_ENDPOINT_BINDING_NAME",
    "MODEL_ENDPOINT_MAX_PROMPT_CHARS",
    "ModelEndpointError",
    "build_model_endpoint_adapter",
    "model_endpoint_capability_manifest",
    "register_model_endpoint_adapter",
    "require_model_endpoint_binding",
]
