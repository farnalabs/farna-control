"""Unit tests for concrete model-endpoint capability derivation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from farna.model_endpoint_capabilities import (
    GENERIC_NON_OPENAI_ADAPTER_CLASSES,
    NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS,
    NON_OPENAI_ADAPTER_CLASSES,
    OPENAI_COMPATIBLE_PROVIDERS,
    model_backend_class_for_provider,
    model_endpoint_capabilities_for_provider,
    model_endpoint_capabilities_for_providers,
    supports_native_structured_output,
)


def test_provider_sets_match_the_hub_maps() -> None:
    from farna.core.model_backend_hub import (
        _NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS,
        _NON_OPENAI_COMPATIBLE,
        _OPENAI_COMPATIBLE_BACKENDS,
        _resolve_openai_compatible_backends,
    )

    assert set(_OPENAI_COMPATIBLE_BACKENDS) == OPENAI_COMPATIBLE_PROVIDERS
    assert _NON_OPENAI_COMPATIBLE == GENERIC_NON_OPENAI_ADAPTER_CLASSES
    assert _NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS == NO_NATIVE_STRUCTURED_OUTPUT_PROVIDERS
    with pytest.raises(RuntimeError, match="drifted"):
        _resolve_openai_compatible_backends({})


@pytest.mark.parametrize(
    "provider",
    sorted([*OPENAI_COMPATIBLE_PROVIDERS, *NON_OPENAI_ADAPTER_CLASSES]),
)
def test_hub_dispatch_class_and_structured_flag_match_capability_source(
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core import model_backend_hub as hub_module
    from farna.model_backends import module as module_backend_module
    from farna.model_backends import opencode as opencode_backend_module

    built_non_openai: list[tuple[str, str]] = []

    class _FakeOpenAICompatibleBackend:
        supports_native_structured_output = True

        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    class _FakeOpenCodeBackend(_FakeOpenAICompatibleBackend):
        pass

    def _fake_backend_class(module_provider: str, class_name: str):
        assert module_provider == provider
        built_non_openai.append((module_provider, class_name))
        provider_cls = model_backend_class_for_provider(provider)

        def _factory(**_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(supports_native_structured_output=bool(getattr(provider_cls, "supports_native_structured_output", False)))

        return _factory

    monkeypatch.setattr(hub_module, "_backend_class", _fake_backend_class)
    # Both modules are already imported above, so replacing the base class here
    # cannot become the permanent base of OpenCodeBackend (import-order pollution
    # that breaks other model_backends test modules in the same process).
    monkeypatch.setattr(module_backend_module, "OpenAICompatibleBackend", _FakeOpenAICompatibleBackend)
    monkeypatch.setattr(opencode_backend_module, "OpenCodeBackend", _FakeOpenCodeBackend)

    creds = {
        "api_key": "test-key",
        "aws_access_key_id": "test",
        "aws_secret_access_key": "test",
        "project": "test-project",
        "azure_endpoint": "https://example.test",
        "project_id": "test-project",
    }
    backend = hub_module._build_backend(provider, "test-model", creds, {})

    if provider in OPENAI_COMPATIBLE_PROVIDERS:
        expected_type = model_backend_class_for_provider(provider)
        assert expected_type is not None
        assert isinstance(backend, expected_type)
    else:
        assert built_non_openai == [(provider, NON_OPENAI_ADAPTER_CLASSES[provider])]
    assert backend.supports_native_structured_output == supports_native_structured_output(provider)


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
    providers = sorted([*OPENAI_COMPATIBLE_PROVIDERS, *NON_OPENAI_ADAPTER_CLASSES])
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
