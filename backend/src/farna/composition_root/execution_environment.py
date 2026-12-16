"""Composition-root assembly for the execution-environment port."""

from __future__ import annotations

from collections.abc import Iterable

from farna.adapters.execution_environment import (
    EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    RuntimeProviderAdapter,
)
from farna.composition_root.binding_validation import SANDBOX_TEST_REQUIRED_CAPABILITIES
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.core.controller import decide_binding
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.execution_environment_capabilities import execution_environment_provider_identity
from farna.ports import BindingDecision, BindingRefusedError, binding_refusal_message

__all__ = [
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "build_execution_environment_adapter",
    "execution_environment_capability_manifest",
    "execution_environment_refusal_message",
    "register_execution_environment_adapter",
    "require_execution_environment_binding",
]


def build_execution_environment_adapter(
    provider: RuntimeProvider,
    *,
    adapter_version: str = "1",
    adapter_digest: str = "",
) -> RuntimeProviderAdapter:
    """Assemble the execution-environment adapter for a bound runtime provider."""
    return RuntimeProviderAdapter(
        provider,
        adapter_identity=execution_environment_provider_identity(provider),
        contract_version=EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )


def execution_environment_capability_manifest(
    provider: RuntimeProvider,
    *,
    adapter_version: str = "1",
    adapter_digest: str,
) -> CapabilityManifest:
    """Build the closed capability manifest for the bound execution-environment adapter."""
    adapter = build_execution_environment_adapter(
        provider,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )
    legacy = adapter.manifest()
    port = Port(legacy.port)
    contract = port_contract(port)
    return load_capability_manifest(
        {
            "port": port.value,
            "contract_version": legacy.contract_version,
            "adapter": {
                "identifier": legacy.adapter_identity,
                "version": legacy.adapter_version,
                "digest": legacy.adapter_digest,
            },
            "required_capabilities": list(legacy.required_capabilities),
            "optional_capabilities": list(legacy.optional_capabilities),
            "degraded_modes": [],
            "configuration_schema": {"type": "object", "properties": {}},
            "credential_requirements": [],
            "observability_events": sorted(contract.governance_events),
            "adapter_private_events": [],
            "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
            "proof_references": [],
        },
    )


def register_execution_environment_adapter(
    provider: RuntimeProvider,
    registry: ConformanceKitRegistry,
    *,
    adapter_version: str = "1",
    adapter_digest: str,
) -> AdapterRegistration:
    """Register the execution-environment adapter through the conformance kit gate."""
    return register_adapter(
        registry,
        execution_environment_capability_manifest(
            provider,
            adapter_version=adapter_version,
            adapter_digest=adapter_digest,
        ),
    )


def require_execution_environment_binding(
    provider: RuntimeProvider,
    *,
    adapter: RuntimeProviderAdapter | None = None,
    required_capabilities: Iterable[str] = SANDBOX_TEST_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible decision or raise a named refusal error."""
    resolved_adapter = adapter if adapter is not None else build_execution_environment_adapter(provider)
    decision = decide_binding(
        resolved_adapter.manifest(),
        resolved_adapter.probe(),
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=resolved_adapter.adapter_identity)
    return decision


def execution_environment_refusal_message(decision: BindingDecision) -> str:
    """Build the operator-facing refusal sentence for an ineligible binding."""
    return binding_refusal_message(decision)
