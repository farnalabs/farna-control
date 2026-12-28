"""Model-endpoint capability facts derived from concrete provider adapters.

Neutral leaf shared by the model backend hub and the run binding snapshot
builder. It owns the provider-to-adapter topology so hub dispatch and run-mint
capability derivation read one source. ``ModelBackendBase`` guarantees
invoke/stream/health_check on every concrete adapter; native structured output
is read from the concrete adapter class (with the hub's documented local-server
override), never from a hand-maintained capability list.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Iterable
from typing import Any

from farna.port_contracts import Port, port_contract
from farna.provider_class import resolve_provider_class

logger = logging.getLogger(__name__)

MODEL_ENDPOINT_REQUIRED_CAPABILITIES: frozenset[str] = frozenset({"completion.invoke"})

#: ModelBackendBase guarantees these on every concrete model-endpoint adapter.
MODEL_ENDPOINT_BASE_CAPABILITIES: frozenset[str] = frozenset(
    {
        "completion.invoke",
        "completion.stream",
        "health.probe",
    }
)

#: Providers routed through OpenAICompatibleBackend whose
#: ``supports_native_structured_output`` flag is overridden to False at build
#: time (they reject or strip OpenAI-style ``response_format`` json_schema).
NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS: frozenset[str] = frozenset(
    {
        "ollama",
        "llamacpp",
        "localai",
        "tgi",
        "vllm",
    }
)

#: Providers built as OpenAI-compatible adapters. Shared with the model backend
#: hub's dispatch so capability derivation cannot drift.
OPENAI_COMPATIBLE_PROVIDERS: frozenset[str] = frozenset(
    {
        "ai21",
        "deepseek",
        "fireworks",
        "grok",
        "groq",
        "jan",
        "llamacpp",
        "lm_studio",
        "localai",
        "ollama",
        "openai",
        "opencode",
        "openrouter",
        "perplexity",
        "qwen",
        "tgi",
        "togetherai",
        "vllm",
    }
)

#: Non-OpenAI adapters built from the generic keyed-credential dispatch path.
GENERIC_NON_OPENAI_ADAPTER_CLASSES: dict[str, str] = {
    "anthropic": "AnthropicBackend",
    "cohere": "CohereBackend",
    "gemini": "GeminiBackend",
    "mistral": "MistralBackend",
}

#: Non-OpenAI adapters with dedicated hub builders (provider-specific creds).
DEDICATED_NON_OPENAI_ADAPTER_CLASSES: dict[str, str] = {
    "azure_openai": "AzureOpenAIBackend",
    "bedrock": "BedrockBackend",
    "vertexai": "VertexAIBackend",
    "watsonx": "WatsonXBackend",
}

NON_OPENAI_ADAPTER_CLASSES: dict[str, str] = {
    **GENERIC_NON_OPENAI_ADAPTER_CLASSES,
    **DEDICATED_NON_OPENAI_ADAPTER_CLASSES,
}

_PROVIDER_CLASS_SOURCES: dict[str, tuple[str, str]] = {
    **{provider: (f"farna.model_backends.{provider}", class_name) for provider, class_name in NON_OPENAI_ADAPTER_CLASSES.items()},
    **{provider: (("farna.model_backends.opencode", "OpenCodeBackend") if provider == "opencode" else ("farna.model_backends.module", "OpenAICompatibleBackend")) for provider in OPENAI_COMPATIBLE_PROVIDERS},
}


def model_backend_class_for_provider(provider: str | None) -> type[Any] | None:
    """Return the concrete model-backend adapter class for a provider name."""
    return resolve_provider_class(_PROVIDER_CLASS_SOURCES, provider, importlib.import_module)


def supports_native_structured_output(provider: str | None) -> bool:
    """Return whether the concrete adapter for *provider* declares structured output."""
    normalized = (provider or "").strip().lower()
    if not normalized or normalized == "custom":
        return False
    provider_cls = model_backend_class_for_provider(normalized)
    if provider_cls is not None:
        if normalized in NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS:
            return False
        return bool(getattr(provider_cls, "supports_native_structured_output", False))
    return _plugin_adapter_declares_native_structured_output(normalized)


def _plugin_adapter_declares_native_structured_output(provider: str) -> bool:
    """Read the declared structured-output flag from a plugin-built adapter."""
    try:
        plugin_registry = importlib.import_module("farna.core.plugin_registry")
        registry = plugin_registry.get_plugin_registry()
        if not registry.has_model_backend(provider):
            return False
        probe = registry.build_model_backend(
            provider,
            "__binding_snapshot_capability_probe__",
            "__binding_snapshot_capability_probe__",
        )
    except Exception:
        logger.warning(
            "model_endpoint_capability_probe_failed",
            extra={"provider_name": provider},
            exc_info=True,
        )
        return False
    return bool(getattr(probe, "supports_native_structured_output", False))


def model_endpoint_capabilities_for_provider(provider: str | None) -> tuple[str, ...]:
    """Return the contract capabilities declared by one concrete model adapter."""
    vocabulary = port_contract(Port.MODEL_ENDPOINT).capabilities
    capabilities = set(MODEL_ENDPOINT_BASE_CAPABILITIES & vocabulary)
    if supports_native_structured_output(provider):
        capabilities.add("completion.structured")
    return tuple(sorted(capabilities))


def model_endpoint_capabilities_for_providers(providers: Iterable[str | None]) -> tuple[str, ...]:
    """Return capabilities declared by every bound provider adapter.

    A slot can carry a primary and fallback backends from different providers;
    a capability is resolved only when every bound adapter declares it so the
    slot snapshot never overstates a fallback's surface.
    """
    normalized = [str(provider).strip().lower() for provider in providers if isinstance(provider, str) and provider.strip()]
    if not normalized:
        return ()
    vocabulary = port_contract(Port.MODEL_ENDPOINT).capabilities
    per_provider = [set(model_endpoint_capabilities_for_provider(provider)) for provider in normalized]
    common = set.intersection(*per_provider)
    return tuple(sorted(common & vocabulary))


__all__ = [
    "DEDICATED_NON_OPENAI_ADAPTER_CLASSES",
    "GENERIC_NON_OPENAI_ADAPTER_CLASSES",
    "MODEL_ENDPOINT_BASE_CAPABILITIES",
    "MODEL_ENDPOINT_REQUIRED_CAPABILITIES",
    "NON_OPENAI_ADAPTER_CLASSES",
    "NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS",
    "OPENAI_COMPATIBLE_PROVIDERS",
    "model_backend_class_for_provider",
    "model_endpoint_capabilities_for_provider",
    "model_endpoint_capabilities_for_providers",
    "supports_native_structured_output",
]
