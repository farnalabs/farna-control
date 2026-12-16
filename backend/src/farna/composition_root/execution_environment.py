"""Composition-root assembly for the execution-environment port."""

from __future__ import annotations

from collections.abc import Iterable

from farna.adapters.execution_environment import (
    EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    RuntimeProviderAdapter,
)
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.core.controller import decide_binding
from farna.core.runtime_provider import RuntimeProvider
from farna.ports import (
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingDecision,
    BindingRefusedError,
)
from farna.ports.execution_environment import (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_TEARDOWN,
)

SANDBOX_TEST_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_TEARDOWN,
    },
)


def build_execution_environment_adapter(
    provider: RuntimeProvider,
    *,
    adapter_version: str = "1",
    adapter_digest: str = "",
) -> RuntimeProviderAdapter:
    """Assemble the execution-environment adapter for a bound runtime provider."""
    return RuntimeProviderAdapter(
        provider,
        adapter_identity=_provider_identity(provider),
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
    required_capabilities: Iterable[str] = SANDBOX_TEST_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible decision or raise a named refusal error."""
    adapter = build_execution_environment_adapter(provider)
    decision = decide_binding(
        adapter.manifest(),
        adapter.probe(),
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=adapter.adapter_identity)
    return decision


def execution_environment_refusal_message(decision: BindingDecision) -> str:
    """Build the operator-facing refusal sentence for an ineligible binding."""
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY:
        missing = ", ".join(decision.missing_required)
        return f"This execution environment does not provide required capabilities: {missing}."
    if decision.refusal_code == REFUSAL_PORT_MISMATCH:
        return "This execution environment binding did not match the execution-environment port."
    if decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH:
        return "This execution environment binding uses an incompatible contract version."
    if decision.refusal_code == REFUSAL_PROBE_FAILED:
        return "The execution environment capability probe failed."
    if decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY:
        return "The execution environment capability probe reported undeclared capabilities."
    return "This execution environment binding cannot satisfy the required capabilities."


def _provider_identity(provider: RuntimeProvider) -> str:
    raw_identity = getattr(provider, "provider_id", None)
    if isinstance(raw_identity, str) and raw_identity.strip():
        return raw_identity.strip()
    return type(provider).__name__
