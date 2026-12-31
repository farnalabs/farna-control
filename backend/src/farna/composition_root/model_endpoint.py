"""Composition-root assembly for the loopback HTTP model-endpoint binding."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from farna.adapters.model_endpoint import (
    MAX_PROMPT_CHARS,
    DirectProviderEndpointAdapter,
    GatewayEndpointAdapter,
    HttpModelEndpointAdapter,
    ModelEndpointError,
)
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_PROFILE,
    ERROR_UNKNOWN_PROFILE,
    GATEWAY_PROFILE,
    EndpointProfileConfigurationError,
    binding_for_profile,
    profile_for_binding,
)
from farna.reference_bindings import DIRECT_PROVIDER_ENDPOINT_BINDING, GATEWAY_ENDPOINT_BINDING, LOOPBACK_GATEWAY_BINDING

MODEL_ENDPOINT_BINDING_NAME = LOOPBACK_GATEWAY_BINDING
MODEL_ENDPOINT_MAX_PROMPT_CHARS = MAX_PROMPT_CHARS


_ENDPOINT_PROFILE_ADAPTERS: dict[str, Callable[[Mapping[str, Any]], HttpModelEndpointAdapter]] = {
    DIRECT_PROVIDER_PROFILE: DirectProviderEndpointAdapter,
    GATEWAY_PROFILE: GatewayEndpointAdapter,
}
_ENDPOINT_PROFILE_BINDINGS: dict[str, str] = {
    DIRECT_PROVIDER_PROFILE: DIRECT_PROVIDER_ENDPOINT_BINDING,
    GATEWAY_PROFILE: GATEWAY_ENDPOINT_BINDING,
}


def build_model_endpoint_adapter(
    base_url: str,
    *,
    timeout_seconds: float | None = None,
    headers: Mapping[str, str] | None = None,
) -> HttpModelEndpointAdapter:
    """Assemble the named loopback HTTP model-endpoint adapter."""
    if timeout_seconds is None:
        return HttpModelEndpointAdapter(base_url, headers=headers)
    return HttpModelEndpointAdapter(base_url, timeout_seconds=timeout_seconds, headers=headers)


def build_endpoint_profile_adapter(profile: str, config: Mapping[str, Any]) -> HttpModelEndpointAdapter:
    """Assemble a real endpoint-profile adapter after validating its closed configuration schema (bind time)."""
    adapter_class = _ENDPOINT_PROFILE_ADAPTERS.get(profile)
    if adapter_class is None:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, f"unknown endpoint profile {profile!r}")
    return adapter_class(config)


def build_endpoint_profile_adapter_for_binding(binding_identifier: str, config: Mapping[str, Any]) -> HttpModelEndpointAdapter:
    """Assemble the endpoint-profile adapter named by a model-endpoint binding identifier."""
    return build_endpoint_profile_adapter(profile_for_binding(binding_identifier), config)


def endpoint_profile_adapter_identity(profile: str) -> str:
    """Return the named model-endpoint binding identifier for an endpoint profile."""
    return binding_for_profile(profile)


__all__ = [
    "DIRECT_PROVIDER_ENDPOINT_BINDING",
    "GATEWAY_ENDPOINT_BINDING",
    "MODEL_ENDPOINT_BINDING_NAME",
    "MODEL_ENDPOINT_MAX_PROMPT_CHARS",
    "ModelEndpointError",
    "build_endpoint_profile_adapter",
    "build_endpoint_profile_adapter_for_binding",
    "build_model_endpoint_adapter",
    "endpoint_profile_adapter_identity",
]
