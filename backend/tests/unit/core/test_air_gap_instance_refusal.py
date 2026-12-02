"""Shared policy + error-code tests for air-gap execution-time refusal (FAR-2978).

The two hubs (connectors and model backends) refuse a retained instance whose
capability is not in-perimeter while air-gap mode is ON. This module pins the
ONE shared policy they call and the error-code vocabulary the refusals publish,
so the predicates, the messages and the taxonomy cannot drift apart.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from farna.connectors.base import ConnectorType
from farna.core.air_gap import (
    AIR_GAP_MODE_KEY,
    connector_air_gap_refusal_message,
    connector_type_is_air_gap_capable,
    is_air_gap_mode_enabled,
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
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store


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


class _Unstringable:
    """A value whose string conversion fails, as an unrelated object can."""

    def __str__(self) -> str:
        raise ValueError("not stringifiable")


@pytest.mark.parametrize(
    "predicate",
    [connector_type_is_air_gap_capable, model_provider_is_air_gap_capable],
)
def test_predicates_treat_an_unstringable_value_as_not_capable(predicate) -> None:
    """A value whose ``str()`` raises must be refused, never crash the caller."""
    assert predicate(_Unstringable()) is False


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


# ---------------------------------------------------------------------------
# FAR-2978: the connector-node resolver surfaces the air-gap refusal code
# ---------------------------------------------------------------------------


@pytest.fixture
def enable_air_gap() -> Iterator[None]:
    """Turn air-gap mode ON for one test, then restore the default."""
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    yield
    RuntimeConfigStore.reset()


@pytest.fixture
def disable_air_gap() -> Iterator[None]:
    """Guarantee air-gap mode is OFF for one test (the default)."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


class _AirGapAwareStubHub:
    """Hub stand-in that mirrors ``ConnectorHub.get``'s air-gap refusal.

    It delegates the decision to the real ``air_gap`` predicate and raises the
    real :class:`AirGapConnectorRefusedError`, so the resolver is exercised
    against exactly the exception production raises rather than a hand-rolled
    look-alike. A non-refused ``get`` returns a bare connector stand-in (never
    queried by these tests).
    """

    def __init__(self, *, connector_name: str, connector_type: str) -> None:
        self.connector_name = connector_name
        self.connector_type = connector_type
        self.get_calls = 0

    def get(self, instance_id: uuid.UUID) -> object:
        self.get_calls += 1
        if is_air_gap_mode_enabled() and not connector_type_is_air_gap_capable(self.connector_type):
            raise AirGapConnectorRefusedError(
                connector_name=self.connector_name,
                connector_type=self.connector_type,
            )
        return object()


class _RaisingStubHub:
    """Hub stand-in whose ``get`` always raises the supplied exception."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.get_calls = 0

    def get(self, instance_id: uuid.UUID) -> object:
        self.get_calls += 1
        raise self.exc


def _github_binding() -> dict[str, object]:
    return {"instance_id": str(uuid.uuid4()), "type": "github", "operation": "query"}


def test_resolver_air_gap_refusal_carries_the_taxonomy_code(enable_air_gap: None) -> None:
    """A refused cloud connector yields a failure envelope with the code + message."""
    from farna.core.pipeline_engine.decorator import set_connector_hub
    from farna.core.pipeline_engine.node_runner import _resolve_binding_connector

    hub = _AirGapAwareStubHub(connector_name="prod-github", connector_type="github")
    set_connector_hub(hub)
    try:
        connector, artifact = _resolve_binding_connector(_github_binding(), "gh-node")
    finally:
        set_connector_hub(None)

    assert connector is None
    assert artifact is not None
    # The envelope-level code (what a caller returning the result verbatim sees).
    assert artifact["error_code"] == "connector.air_gap_refused"
    failure = artifact["artifacts"][0]
    assert failure["status"] == "failed"
    # The artifact-level code (what the executor's failure classifier reads).
    assert failure["error_code"] == "connector.air_gap_refused"
    # The message still names the connector and the remediation.
    assert "prod-github" in failure["error"]
    assert "github" in failure["error"]
    assert "air-gap mode" in failure["error"]
    assert "turn air-gap mode off" in failure["error"]


def test_resolver_air_gap_off_resolves_cloud_connector_unchanged(disable_air_gap: None) -> None:
    """OFF mode is unchanged: the same cloud connector resolves normally."""
    from farna.core.pipeline_engine.decorator import set_connector_hub
    from farna.core.pipeline_engine.node_runner import _resolve_binding_connector

    hub = _AirGapAwareStubHub(connector_name="prod-github", connector_type="github")
    set_connector_hub(hub)
    try:
        connector, artifact = _resolve_binding_connector(_github_binding(), "gh-node")
    finally:
        set_connector_hub(None)

    assert artifact is None
    assert connector is not None
    assert hub.get_calls == 1


def test_resolver_generic_hub_error_does_not_carry_the_air_gap_code() -> None:
    """Every other hub error keeps the generic envelope with NO error_code."""
    from farna.core.pipeline_engine.decorator import set_connector_hub
    from farna.core.pipeline_engine.node_runner import _resolve_binding_connector

    hub = _RaisingStubHub(RuntimeError("hub exploded"))
    set_connector_hub(hub)
    try:
        connector, artifact = _resolve_binding_connector(_github_binding(), "gh-node")
    finally:
        set_connector_hub(None)

    assert connector is None
    assert artifact is not None
    assert "error_code" not in artifact
    failure = artifact["artifacts"][0]
    assert failure["status"] == "failed"
    assert "error_code" not in failure
    assert failure["error"] == "connector error: hub exploded"


async def test_connector_node_result_carries_the_air_gap_code(enable_air_gap: None) -> None:
    """The node returns the resolver envelope verbatim, so the code reaches the result."""
    from farna.core.pipeline_engine.decorator import set_connector_hub
    from farna.core.pipeline_engine.node_runner import make_connector_fn

    hub = _AirGapAwareStubHub(connector_name="prod-github", connector_type="github")
    set_connector_hub(hub)
    try:
        node_def = {"id": str(uuid.uuid4()), "connector_binding": _github_binding()}
        fn = make_connector_fn(node_def, timeout=30)
        result = await fn({"run_context": {"input": {}}})
    finally:
        set_connector_hub(None)

    assert result["error_code"] == "connector.air_gap_refused"
    artifact = result["artifacts"][0]
    assert artifact["status"] == "failed"
    assert artifact["error_code"] == "connector.air_gap_refused"
    assert "prod-github" in artifact["error"]
