"""Unit tests for concrete model-endpoint capability derivation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from farna.model_endpoint_capabilities import (
    NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS,
    OPENAI_COMPATIBLE_PROVIDERS,
    model_backend_class_for_provider,
    model_endpoint_capabilities_for_provider,
    model_endpoint_capabilities_for_providers,
    supports_native_structured_output,
)


def test_provider_sets_match_the_hub_maps() -> None:
    from farna.core.model_backend_hub import _NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS, _OPENAI_COMPATIBLE_BACKENDS

    assert set(_OPENAI_COMPATIBLE_BACKENDS) == OPENAI_COMPATIBLE_PROVIDERS
    assert _NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS == NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("anthropic", True),
        ("openai", True),
        ("opencode", True),
        ("ollama", False),
        ("cohere", False),
        ("bedrock", False),
        ("custom", False),
        (None, False),
    ],
    ids=["anthropic", "openai", "opencode", "ollama", "cohere", "bedrock", "custom", "none"],
)
def test_supports_native_structured_output_reads_concrete_adapter(provider: str | None, expected: bool) -> None:
    assert supports_native_structured_output(provider) is expected


def test_builtin_capabilities_match_each_adapter_class_flag() -> None:
    providers = ["anthropic", *sorted(OPENAI_COMPATIBLE_PROVIDERS), "cohere", "gemini", "mistral", "azure_openai", "bedrock", "vertexai", "watsonx"]
    for provider in providers:
        provider_cls = model_backend_class_for_provider(provider)
        assert provider_cls is not None
        expected = bool(getattr(provider_cls, "supports_native_structured_output", False))
        if provider in NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS:
            expected = False
        capabilities = model_endpoint_capabilities_for_provider(provider)
        assert ("completion.structured" in capabilities) is expected


def test_plugin_adapter_declared_structured_output_is_read() -> None:
    registry = MagicMock()
    registry.has_model_backend.return_value = True
    registry.build_model_backend.return_value = SimpleNamespace(supports_native_structured_output=True)
    fake_module = SimpleNamespace(get_plugin_registry=lambda: registry)
    with patch("farna.model_endpoint_capabilities.importlib.import_module", return_value=fake_module):
        assert supports_native_structured_output("acme-plugin") is True
        assert "completion.structured" in model_endpoint_capabilities_for_provider("acme-plugin")


def test_unknown_plugin_provider_is_not_structured() -> None:
    registry = MagicMock()
    registry.has_model_backend.return_value = False
    fake_module = SimpleNamespace(get_plugin_registry=lambda: registry)
    with patch("farna.model_endpoint_capabilities.importlib.import_module", return_value=fake_module):
        assert supports_native_structured_output("missing-plugin") is False


def test_plugin_probe_failure_is_unstructured() -> None:
    registry = MagicMock()
    registry.has_model_backend.return_value = True
    registry.build_model_backend.side_effect = RuntimeError("plugin exploded")
    fake_module = SimpleNamespace(get_plugin_registry=lambda: registry)
    with patch("farna.model_endpoint_capabilities.importlib.import_module", return_value=fake_module):
        assert supports_native_structured_output("broken-plugin") is False


def test_adapter_import_error_returns_no_class() -> None:
    with patch("farna.model_endpoint_capabilities.importlib.import_module", side_effect=ImportError("missing")):
        assert model_backend_class_for_provider("openai") is None


def test_non_type_adapter_attribute_is_ignored() -> None:
    fake_module = SimpleNamespace(OpenAICompatibleBackend="not-a-class")
    with patch("farna.model_endpoint_capabilities.importlib.import_module", return_value=fake_module):
        assert model_backend_class_for_provider("openai") is None


def test_capabilities_intersect_across_primary_and_fallback_providers() -> None:
    assert model_endpoint_capabilities_for_providers(["anthropic", "openai"]) == (
        "completion.invoke",
        "completion.stream",
        "completion.structured",
        "health.probe",
    )
    assert model_endpoint_capabilities_for_providers(["openai", "custom"]) == (
        "completion.invoke",
        "completion.stream",
        "health.probe",
    )
    assert not model_endpoint_capabilities_for_providers([])
