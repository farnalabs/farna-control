"""Composition-root assembly for the agent-runtime port."""

from __future__ import annotations

from collections.abc import Iterable

from farna.adapters.agent_runtime import ARTIFACT_PATH, MAX_TASK_CHARS, AgentRuntimeError, LocalProcessAgentRuntimeAdapter
from farna.core.capability_manifest import CapabilityManifest
from farna.core.conformance_kit import AdapterRegistration, ConformanceKitRegistry, register_adapter
from farna.core.controller import decide_binding
from farna.ports import BindingDecision, BindingRefusedError, PortManifestView
from farna.reference_bindings import LOCAL_AGENT_RUNTIME_BINDING

AGENT_RUNTIME_BINDING_NAME = LOCAL_AGENT_RUNTIME_BINDING
AGENT_RUNTIME_ARTIFACT_PATH = ARTIFACT_PATH
AGENT_RUNTIME_MAX_TASK_CHARS = MAX_TASK_CHARS


def build_agent_runtime_adapter() -> LocalProcessAgentRuntimeAdapter:
    """Assemble the local-process agent-runtime adapter."""
    return LocalProcessAgentRuntimeAdapter()


def agent_runtime_capability_manifest(adapter: LocalProcessAgentRuntimeAdapter | None = None) -> CapabilityManifest:
    """Build the closed capability manifest for the agent-runtime adapter."""
    resolved = adapter if adapter is not None else build_agent_runtime_adapter()
    return resolved.manifest()


def register_agent_runtime_adapter(
    registry: ConformanceKitRegistry,
    *,
    adapter: LocalProcessAgentRuntimeAdapter | None = None,
) -> AdapterRegistration:
    """Register the agent-runtime adapter through the conformance kit gate."""
    return register_adapter(registry, agent_runtime_capability_manifest(adapter))


def require_agent_runtime_binding(
    adapter: LocalProcessAgentRuntimeAdapter | None = None,
    *,
    required_capabilities: Iterable[str] | None = None,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible agent-runtime decision or raise a named refusal."""
    resolved = adapter if adapter is not None else build_agent_runtime_adapter()
    manifest = resolved.manifest()
    required = tuple(sorted(manifest.supported_capabilities)) if required_capabilities is None else required_capabilities
    decision = decide_binding(
        PortManifestView(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            supported_capabilities=manifest.supported_capabilities,
        ),
        resolved.probe(),
        required_capabilities=required,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=resolved.adapter_identity)
    return decision


__all__ = [
    "AGENT_RUNTIME_ARTIFACT_PATH",
    "AGENT_RUNTIME_BINDING_NAME",
    "AGENT_RUNTIME_MAX_TASK_CHARS",
    "AgentRuntimeError",
    "agent_runtime_capability_manifest",
    "build_agent_runtime_adapter",
    "register_agent_runtime_adapter",
    "require_agent_runtime_binding",
]
