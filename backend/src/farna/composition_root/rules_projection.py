"""Composition-root assembly for the rules-projection port.

This is the only production module that imports and assembles the concrete
rules-projection adapter. It exposes the named Beta binding for the Python
stack, its closed capability manifest, the conformance-kit registration gate
and the binding decision used at mint.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from farna.adapters.rules_projection import (
    RULES_PROJECTION_CONTRACT_VERSION,
    RulesProjectionAdapter,
    RulesProjectionUnsupportedStackError,
)
from farna.composition_root._binding import require_port_binding
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.ports import BindingDecision
from farna.ports.rules_projection import (
    RULES_PROJECTION_OPTIONAL_CAPABILITIES,
    RULES_PROJECTION_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_RULES_PROJECTION_BINDING,
    REFERENCE_ADAPTER_VERSION,
    RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    reference_binding_payload,
)

BETA_RULES_PROJECTION_BINDING_NAME = BETA_RULES_PROJECTION_BINDING


def _require_supported_stack_tuple(stack_tuple: str) -> None:
    probe = build_rules_projection_adapter(stack_tuple=stack_tuple).probe()
    if not probe.succeeded:
        raise RulesProjectionUnsupportedStackError(probe.detail or f"rules projection does not support stack tuple {stack_tuple!r}")


def build_rules_projection_adapter(
    *,
    stack_tuple: str = RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> RulesProjectionAdapter:
    """Assemble the named Beta rules-projection adapter for the Python stack."""
    return RulesProjectionAdapter(
        stack_tuple=stack_tuple,
        adapter_identity=BETA_RULES_PROJECTION_BINDING,
        contract_version=RULES_PROJECTION_CONTRACT_VERSION,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )


def rules_projection_capability_manifest(
    *,
    stack_tuple: str = RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> CapabilityManifest:
    """Build the closed capability manifest for the rules-projection adapter."""
    _require_supported_stack_tuple(stack_tuple)
    return build_rules_projection_adapter(
        stack_tuple=stack_tuple,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    ).manifest()


def rules_projection_binding_manifest_payload() -> dict[str, Any]:
    """Return the closed manifest payload recorded for the Beta rules-projection binding."""
    return load_capability_manifest(reference_binding_payload(Port.RULES_PROJECTION)).model_dump(mode="json")


def register_rules_projection_adapter(
    registry: ConformanceKitRegistry,
    *,
    stack_tuple: str = RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    adapter_version: str = REFERENCE_ADAPTER_VERSION,
    adapter_digest: str | None = None,
) -> AdapterRegistration:
    """Register the rules-projection adapter through the conformance kit gate."""
    _require_supported_stack_tuple(stack_tuple)
    return register_adapter(
        registry,
        rules_projection_capability_manifest(
            stack_tuple=stack_tuple,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
        ),
    )


def require_rules_projection_binding(
    source: Any | None = None,
    *,
    required_capabilities: Iterable[str] = RULES_PROJECTION_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = RULES_PROJECTION_OPTIONAL_CAPABILITIES,
) -> BindingDecision:
    """Return the eligible rules-projection binding decision or raise a named refusal."""
    adapter_source = source if source is not None and callable(getattr(source, "manifest", None)) and callable(getattr(source, "probe", None)) else None
    return require_port_binding(
        adapter_source,
        build_adapter=lambda _source: build_rules_projection_adapter(),
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )


__all__ = [
    "BETA_RULES_PROJECTION_BINDING_NAME",
    "build_rules_projection_adapter",
    "register_rules_projection_adapter",
    "require_rules_projection_binding",
    "rules_projection_binding_manifest_payload",
    "rules_projection_capability_manifest",
]
