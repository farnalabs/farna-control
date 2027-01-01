"""Endpoint profile bindings for the direct-provider and external-gateway profiles (EGRESS-03)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.adapters.model_endpoint import (
    DirectProviderEndpointAdapter,
    GatewayEndpointAdapter,
    ModelEndpointError,
)
from farna.binding_snapshot import build_slot_snapshots, frozen_endpoint_profile, snapshot_by_slot
from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget
from farna.composition_root.model_endpoint import (
    build_endpoint_profile_adapter,
    build_endpoint_profile_adapter_for_binding,
    endpoint_profile_adapter_identity,
)
from farna.core.capability_manifest import Port
from farna.core.egress_broker import PROVIDER_UPSTREAM_URLS
from farna.core.model_endpoint_contract import DEFAULT_MODEL
from farna.core.provider_endpoints import PROVIDER_BASE_URLS
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    DIRECT_PROVIDER_PROFILE,
    ENDPOINT_PROFILES,
    ERROR_INVALID_CONFIGURATION,
    ERROR_INVALID_ENDPOINT,
    ERROR_PROVIDER_NOT_SUPPORTED,
    ERROR_UNKNOWN_BINDING,
    ERROR_UNKNOWN_PROFILE,
    GATEWAY_ENDPOINT_BINDING,
    GATEWAY_PROFILE,
    EndpointProfileConfigurationError,
    binding_for_profile,
    endpoint_profile_configuration_schema,
    endpoint_profile_configuration_schemas,
    endpoint_profile_from_config,
    endpoint_profile_from_pipeline_config,
    permitted_networks_for_endpoint,
    profile_for_binding,
    resolve_upstream_base_url,
    validate_binding_configuration,
    validate_endpoint_profile_configuration,
)
from farna.reference_bindings import named_binding_payload

pytestmark = pytest.mark.transport_allow_live_http


def _config_for(profile: str, base_url: str) -> dict[str, Any]:
    if profile == DIRECT_PROVIDER_PROFILE:
        return {"profile": profile, "provider": "OpenAI", "base_url": base_url}
    return {"profile": profile, "base_url": base_url}


def test_endpoint_profile_schemas_bindings_and_identities_are_closed() -> None:
    schemas = endpoint_profile_configuration_schemas()
    assert set(schemas) == set(ENDPOINT_PROFILES)
    assert schemas[DIRECT_PROVIDER_PROFILE]["required"] == ["profile", "provider"]
    assert schemas[GATEWAY_PROFILE]["required"] == ["profile", "base_url"]
    assert schemas[DIRECT_PROVIDER_PROFILE]["additionalProperties"] is False
    assert schemas[GATEWAY_PROFILE]["additionalProperties"] is False

    assert binding_for_profile(DIRECT_PROVIDER_PROFILE) == DIRECT_PROVIDER_ENDPOINT_BINDING
    assert binding_for_profile(GATEWAY_PROFILE) == GATEWAY_ENDPOINT_BINDING
    assert profile_for_binding(DIRECT_PROVIDER_ENDPOINT_BINDING) == DIRECT_PROVIDER_PROFILE
    assert profile_for_binding(GATEWAY_ENDPOINT_BINDING) == GATEWAY_PROFILE
    assert endpoint_profile_adapter_identity(DIRECT_PROVIDER_PROFILE) == DIRECT_PROVIDER_ENDPOINT_BINDING
    assert endpoint_profile_adapter_identity(GATEWAY_PROFILE) == GATEWAY_ENDPOINT_BINDING

    for profile, binding in (
        (DIRECT_PROVIDER_PROFILE, DIRECT_PROVIDER_ENDPOINT_BINDING),
        (GATEWAY_PROFILE, GATEWAY_ENDPOINT_BINDING),
    ):
        payload = named_binding_payload(Port.MODEL_ENDPOINT, binding)
        assert payload["configuration_schema"] == endpoint_profile_configuration_schema(profile)
        assert payload["credential_requirements"] == [{"name": "api_key", "target": "authorization", "injection": "host_side_broker"}]


def test_direct_provider_configuration_normalizes_provider_and_canonical_endpoint() -> None:
    normalized = validate_endpoint_profile_configuration(
        DIRECT_PROVIDER_PROFILE,
        {"profile": DIRECT_PROVIDER_PROFILE, "provider": " OpenAI ", "timeout_seconds": 12},
    )
    assert normalized == {
        "profile": DIRECT_PROVIDER_PROFILE,
        "provider": "openai",
        "base_url": PROVIDER_BASE_URLS["openai"].rstrip("/"),
        "timeout_seconds": 12.0,
    }
    assert validate_binding_configuration(
        DIRECT_PROVIDER_ENDPOINT_BINDING,
        {"profile": DIRECT_PROVIDER_PROFILE, "provider": "OPENAI", "base_url": "https://api.openai.com/v1/"},
    ) == {
        "profile": DIRECT_PROVIDER_PROFILE,
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
    }
    assert endpoint_profile_from_config(normalized) == normalized


def test_gateway_configuration_normalizes_loopback_url_and_timeout() -> None:
    assert validate_endpoint_profile_configuration(
        GATEWAY_PROFILE,
        {"profile": GATEWAY_PROFILE, "base_url": " http://127.0.0.1:8080/ ", "timeout_seconds": 2.5},
    ) == {
        "profile": GATEWAY_PROFILE,
        "base_url": "http://127.0.0.1:8080",
        "timeout_seconds": 2.5,
    }


@pytest.mark.parametrize(
    ("profile", "config", "code"),
    [
        pytest.param("mystery", {"profile": "mystery"}, ERROR_UNKNOWN_PROFILE, id="unknown-profile"),
        pytest.param(DIRECT_PROVIDER_PROFILE, {"profile": DIRECT_PROVIDER_PROFILE}, ERROR_INVALID_CONFIGURATION, id="missing-provider"),
        pytest.param(DIRECT_PROVIDER_PROFILE, {"profile": DIRECT_PROVIDER_PROFILE, "provider": "openai", "extra": True}, ERROR_INVALID_CONFIGURATION, id="extra-property"),
        pytest.param(DIRECT_PROVIDER_PROFILE, {"profile": DIRECT_PROVIDER_PROFILE, "provider": "mystery"}, ERROR_PROVIDER_NOT_SUPPORTED, id="unsupported-provider"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE}, ERROR_INVALID_CONFIGURATION, id="missing-gateway-url"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": "http://example.com"}, ERROR_INVALID_ENDPOINT, id="non-loopback-http"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": "https://user:pass@example.com"}, ERROR_INVALID_ENDPOINT, id="url-credentials"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": "http://[::1"}, ERROR_INVALID_ENDPOINT, id="malformed-ipv6-url"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": "http://127.0.0.1:8080", "timeout_seconds": 0}, ERROR_INVALID_CONFIGURATION, id="zero-timeout"),
        pytest.param(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": "http://127.0.0.1:8080", "timeout_seconds": 601}, ERROR_INVALID_CONFIGURATION, id="oversized-timeout"),
    ],
)
def test_endpoint_profile_configuration_rejects_invalid_values(profile: str, config: Any, code: str) -> None:
    with pytest.raises(EndpointProfileConfigurationError, match=code):
        validate_endpoint_profile_configuration(profile, config)


def test_endpoint_profile_helpers_reject_non_mapping_and_unknown_bindings() -> None:
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_INVALID_CONFIGURATION):
        validate_endpoint_profile_configuration(GATEWAY_PROFILE, None)
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_INVALID_CONFIGURATION):
        endpoint_profile_from_config(["not", "a", "mapping"])  # type: ignore[arg-type]
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        endpoint_profile_from_config({"profile": None})
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        binding_for_profile("mystery")
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_BINDING):
        profile_for_binding("mystery")
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_BINDING):
        validate_binding_configuration("mystery", {"profile": GATEWAY_PROFILE})
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        endpoint_profile_configuration_schema("mystery")
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        build_endpoint_profile_adapter("mystery", {})


def test_resolve_upstream_base_url_uses_profile_or_direct_provider_table() -> None:
    profile_config = {"profile": GATEWAY_PROFILE, "base_url": "http://127.0.0.1:9000/"}
    assert resolve_upstream_base_url("OPENAI_API_KEY", profile_config, PROVIDER_UPSTREAM_URLS) == "http://127.0.0.1:9000"
    assert resolve_upstream_base_url("OPENAI_API_KEY", None, PROVIDER_UPSTREAM_URLS) == PROVIDER_UPSTREAM_URLS["OPENAI_API_KEY"]
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        resolve_upstream_base_url("MYSTERY_KEY", None, PROVIDER_UPSTREAM_URLS)


def test_permitted_networks_for_endpoint_matches_the_validator_contract() -> None:
    assert permitted_networks_for_endpoint("https://api.openai.com/v1") is None
    assert permitted_networks_for_endpoint("not-a-url") is None
    assert permitted_networks_for_endpoint("http://127.0.0.1:8080") == ("127.0.0.1/32", "::1/128")
    assert permitted_networks_for_endpoint("http://localhost:8080") == ("127.0.0.1/32", "::1/128")
    assert permitted_networks_for_endpoint("http://[::1]:8080") == ("127.0.0.1/32", "::1/128")
    # The URL the validator accepts is covered by the same permitted networks
    # the broker proxy and adapter pass to the pinned client.
    loopback_url = "http://127.0.0.1:8080"
    validated = validate_endpoint_profile_configuration(GATEWAY_PROFILE, {"profile": GATEWAY_PROFILE, "base_url": loopback_url})
    assert permitted_networks_for_endpoint(validated["base_url"]) == ("127.0.0.1/32", "::1/128")


def test_endpoint_profile_from_pipeline_config_validates_and_normalizes_selection() -> None:
    assert endpoint_profile_from_pipeline_config(None) is None
    assert endpoint_profile_from_pipeline_config({}) is None
    assert endpoint_profile_from_pipeline_config(["not", "a", "mapping"]) is None
    assert endpoint_profile_from_pipeline_config({"endpoint_profile": {"profile": DIRECT_PROVIDER_PROFILE, "provider": "OpenAI", "timeout_seconds": 5}}) == {
        "profile": DIRECT_PROVIDER_PROFILE,
        "provider": "openai",
        "base_url": PROVIDER_BASE_URLS["openai"].rstrip("/"),
        "timeout_seconds": 5.0,
    }
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        endpoint_profile_from_pipeline_config({"endpoint_profile": {"profile": "mystery"}})
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_INVALID_CONFIGURATION):
        endpoint_profile_from_pipeline_config({"endpoint_profile": None})


@pytest.mark.parametrize(
    ("profile", "binding", "adapter_type"),
    [
        (DIRECT_PROVIDER_PROFILE, DIRECT_PROVIDER_ENDPOINT_BINDING, DirectProviderEndpointAdapter),
        (GATEWAY_PROFILE, GATEWAY_ENDPOINT_BINDING, GatewayEndpointAdapter),
    ],
)
def test_endpoint_profile_adapters_bind_and_round_trip_the_model_endpoint_contract(
    profile: str,
    binding: str,
    adapter_type: type[Any],
) -> None:
    with LocalModelEndpointTarget() as target:
        raw_config = _config_for(profile, f"{target.base_url}/")
        adapter = build_endpoint_profile_adapter(profile, raw_config)
        assert isinstance(adapter, adapter_type)
        assert adapter.endpoint_profile == profile
        normalized = validate_endpoint_profile_configuration(profile, raw_config)
        assert adapter.profile_config == normalized
        assert build_endpoint_profile_adapter_for_binding(binding, raw_config).profile_config == normalized
        snapshots = build_slot_snapshots(endpoint_profile=adapter)
        frozen = frozen_endpoint_profile(snapshot_by_slot(snapshots).get("model_endpoint"))
        assert frozen == normalized
        rebuilt = build_endpoint_profile_adapter_for_binding(binding, frozen)
        assert rebuilt.profile_config == normalized

        manifest = adapter.manifest()
        payload = named_binding_payload(Port.MODEL_ENDPOINT, binding)
        assert manifest.adapter.identifier == binding
        assert manifest.adapter.digest == payload["adapter"]["digest"]
        assert manifest.configuration_schema == endpoint_profile_configuration_schema(profile)

        completion = adapter.complete("profile round-trip prompt")
        assert completion["content"]
        assert completion["model"]
        structured = adapter.structured("profile structured prompt")
        assert structured["structured"]
        streamed = adapter.stream("profile stream prompt")
        assert streamed["content"]
        assert adapter.embeddings("profile embedding text")["embedding"]
        assert adapter.health()["status"] == "ok"
        assert DEFAULT_MODEL in adapter.models()["models"]
        assert adapter.usage()["calls"] >= 1
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_input"):
            adapter.complete("")
