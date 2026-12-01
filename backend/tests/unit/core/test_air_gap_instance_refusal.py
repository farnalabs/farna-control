"""Shared policy + error-code tests for air-gap execution-time refusal (FAR-2978).

The two hubs (connectors and model backends) refuse a retained instance whose
capability is not in-perimeter while air-gap mode is ON. This module pins the
ONE shared policy they call and the error-code vocabulary the refusals publish,
so the predicates, the messages and the taxonomy cannot drift apart.
"""

from __future__ import annotations

import uuid

import pytest

from farna.connectors.base import ConnectorType
from farna.core.air_gap import (
    connector_air_gap_refusal_message,
    connector_type_is_air_gap_capable,
    model_backend_air_gap_refusal_message,
    model_provider_is_air_gap_capable,
)
from farna.core.connector_hub import AirGapConnectorRefusedError, ConnectorNotFoundError
from farna.core.model_backend_hub import AirGapModelBackendRefusedError, BackendUnavailableError
from farna.core.pipeline_engine.error_codes import (
    ERROR_CODE_REGISTRY,
    class_for,
    error_code_map_conflicts,
    is_retryable,
    known_error_codes,
    map_legacy_code,
)


@pytest.mark.parametrize("connector_type", ["filesystem", "shell", "rest", "gitlab_ci", "woodpecker", "grafana"])
def test_capable_connector_types_are_in_perimeter(connector_type: str) -> None:
    assert connector_type_is_air_gap_capable(connector_type) is True


@pytest.mark.parametrize("connector_type", ["github", "github_actions_ci", "slack", "datadog", "linear"])
def test_incompatible_connector_types_are_refused(connector_type: str) -> None:
    assert connector_type_is_air_gap_capable(connector_type) is False


def test_connector_enum_member_reduces_to_its_canonical_value() -> None:
    """A ConnectorType member is compared by its value, not its repr."""
    assert connector_type_is_air_gap_capable(ConnectorType.FILESYSTEM) is True
    assert connector_type_is_air_gap_capable(ConnectorType.GITHUB) is False


def test_connector_predicate_is_case_and_whitespace_insensitive() -> None:
    assert connector_type_is_air_gap_capable("  GitLab_CI  ") is True
    assert connector_type_is_air_gap_capable("  GitHub  ") is False


@pytest.mark.parametrize("provider", ["jan", "llamacpp", "lm_studio", "localai", "ollama", "tgi", "vllm"])
def test_capable_model_providers_are_in_perimeter(provider: str) -> None:
    assert model_provider_is_air_gap_capable(provider) is True


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "deepseek", "opencode", "openrouter"])
def test_incompatible_model_providers_are_refused(provider: str) -> None:
    assert model_provider_is_air_gap_capable(provider) is False


def test_model_provider_predicate_is_case_and_whitespace_insensitive() -> None:
    assert model_provider_is_air_gap_capable("  Ollama  ") is True
    assert model_provider_is_air_gap_capable("  OpenAI  ") is False


def test_connector_refusal_message_names_the_connector_and_remediation() -> None:
    message = connector_air_gap_refusal_message("prod-github", "github")
    assert "prod-github" in message
    assert "github" in message
    assert "air-gap mode" in message
    assert "turn air-gap mode off" in message


def test_model_refusal_message_names_the_backend_and_remediation() -> None:
    message = model_backend_air_gap_refusal_message("gpt-4", "openai")
    assert "gpt-4" in message
    assert "openai" in message
    assert "air-gap mode" in message
    assert "turn air-gap mode off" in message


def test_connector_refusal_is_a_value_error_and_not_a_not_found() -> None:
    """The record exists: callers that special-case "not found" must not trap it."""
    err = AirGapConnectorRefusedError(connector_name="prod-github", connector_type="github")
    assert isinstance(err, ValueError)
    assert not isinstance(err, ConnectorNotFoundError)
    assert err.connector_name == "prod-github"
    assert err.connector_type == "github"


def test_model_refusal_is_a_backend_unavailable_error() -> None:
    """Existing model-path handlers keep catching the refusal (no raw 500)."""
    bid = uuid.uuid4()
    err = AirGapModelBackendRefusedError(backend_id=bid, backend_name="gpt-4", provider="openai")
    assert isinstance(err, BackendUnavailableError)
    assert err.backend_id == bid
    assert err.backend_name == "gpt-4"
    assert err.provider == "openai"


def test_connector_refusal_code_is_registered_as_a_config_fault() -> None:
    assert map_legacy_code("AirGapConnectorRefusedError") == "connector.air_gap_refused"
    assert "connector.air_gap_refused" in ERROR_CODE_REGISTRY
    assert class_for("AirGapConnectorRefusedError") == "config"
    assert is_retryable("AirGapConnectorRefusedError") is False
    assert "AirGapConnectorRefusedError" in known_error_codes()


def test_model_refusal_code_is_registered_as_a_config_fault() -> None:
    assert map_legacy_code("AirGapModelBackendRefusedError") == "model.air_gap_refused"
    assert "model.air_gap_refused" in ERROR_CODE_REGISTRY
    assert class_for("AirGapModelBackendRefusedError") == "config"
    assert is_retryable("AirGapModelBackendRefusedError") is False
    assert "AirGapModelBackendRefusedError" in known_error_codes()


def test_refusal_error_codes_do_not_conflict_with_the_aliases() -> None:
    assert not error_code_map_conflicts()


def test_exception_class_names_are_the_aliased_spellings() -> None:
    """The alias keys are the class names the executor's generic catch publishes."""
    assert AirGapConnectorRefusedError.__name__ in known_error_codes()
    assert AirGapModelBackendRefusedError.__name__ in known_error_codes()
