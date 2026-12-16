"""Composition-root assembly for the execution-environment port."""

from __future__ import annotations

from collections.abc import Iterable

from farna.adapters.execution_environment import (
    EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    RuntimeProviderAdapter,
)
from farna.composition_root.binding_validation import SANDBOX_TEST_REQUIRED_CAPABILITIES
from farna.core.controller import decide_binding
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.execution_environment_capabilities import execution_environment_provider_identity
from farna.ports import BindingDecision, BindingRefusedError, binding_refusal_message


def build_execution_environment_adapter(provider: RuntimeProvider) -> RuntimeProviderAdapter:
    """Assemble the execution-environment adapter for a bound runtime provider."""
    return RuntimeProviderAdapter(
        provider,
        adapter_identity=execution_environment_provider_identity(provider),
        contract_version=EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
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
