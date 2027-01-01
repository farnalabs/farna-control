"""Single-seam swap and mint-pinning proofs for the model-endpoint profiles (EGRESS-03)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from farna.binding_snapshot import build_slot_snapshots, frozen_endpoint_profile
from farna.composition_root.model_endpoint import build_endpoint_profile_adapter, build_model_endpoint_adapter
from farna.core.capability_manifest import Port
from farna.core.controller import decide_binding
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    DIRECT_PROVIDER_PROFILE,
    ERROR_INVALID_CONFIGURATION,
    ERROR_UNKNOWN_PROFILE,
    GATEWAY_ENDPOINT_BINDING,
    GATEWAY_PROFILE,
    EndpointProfileConfigurationError,
    validate_endpoint_profile_configuration,
)
from farna.model_endpoint_capabilities import MODEL_ENDPOINT_REQUIRED_CAPABILITIES

PIPELINE_GRAPH_DEFINITION: dict[str, Any] = {
    "id": "beta-endpoint-profile-swap",
    "description": "Binding-agnostic pipeline graph naming no endpoint profile or adapter identity.",
    "nodes": [
        {"id": "call-model", "node_type": "agent", "model_class": "builder"},
    ],
    "edges": [],
}


def _graph_digest(definition: dict[str, Any]) -> str:
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _slot(snapshots: tuple[Any, ...], slot: str) -> Any:
    return next(snapshot for snapshot in snapshots if snapshot.slot == slot)


def _profile_snapshots(profile: str, binding: str) -> tuple[Any, Any]:
    config: dict[str, Any] = {"profile": DIRECT_PROVIDER_PROFILE, "provider": "openai", "base_url": "https://provider.example.test/v1"} if profile == DIRECT_PROVIDER_PROFILE else {"profile": GATEWAY_PROFILE, "base_url": "https://gateway.example.test"}
    adapter = build_endpoint_profile_adapter(profile, config)
    before = json.loads(json.dumps(PIPELINE_GRAPH_DEFINITION))
    digest_before = _graph_digest(PIPELINE_GRAPH_DEFINITION)

    adapter_snapshots = build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, endpoint_profile=adapter)
    mapping_snapshots = build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, endpoint_profile=config)

    assert _graph_digest(PIPELINE_GRAPH_DEFINITION) == digest_before
    assert before == PIPELINE_GRAPH_DEFINITION
    assert adapter_snapshots == mapping_snapshots

    model_slot = _slot(adapter_snapshots, Port.MODEL_ENDPOINT.value)
    assert model_slot.adapter_identifier == binding
    assert model_slot.binding_config["endpoint_profile"] == validate_endpoint_profile_configuration(profile, config)
    assert frozen_endpoint_profile(model_slot) == validate_endpoint_profile_configuration(profile, config)
    serialized = json.dumps(PIPELINE_GRAPH_DEFINITION, sort_keys=True)
    assert binding not in serialized
    assert profile not in serialized
    return adapter_snapshots, model_slot


def test_endpoint_profile_swap_changes_only_the_model_endpoint_slot() -> None:
    direct_snapshots, direct_model = _profile_snapshots(DIRECT_PROVIDER_PROFILE, DIRECT_PROVIDER_ENDPOINT_BINDING)
    gateway_snapshots, gateway_model = _profile_snapshots(GATEWAY_PROFILE, GATEWAY_ENDPOINT_BINDING)

    for snapshot in direct_snapshots:
        if snapshot.slot != Port.MODEL_ENDPOINT.value:
            assert snapshot == _slot(gateway_snapshots, snapshot.slot)

    assert direct_model.adapter_identifier == DIRECT_PROVIDER_ENDPOINT_BINDING
    assert gateway_model.adapter_identifier == GATEWAY_ENDPOINT_BINDING
    assert direct_model.adapter_digest != gateway_model.adapter_digest
    assert direct_model.manifest_digest != gateway_model.manifest_digest
    assert direct_model.contract_version == gateway_model.contract_version
    assert direct_model.resolved_capabilities == gateway_model.resolved_capabilities
    assert direct_model.capability_deltas == gateway_model.capability_deltas

    direct_manifest = build_endpoint_profile_adapter(
        DIRECT_PROVIDER_PROFILE,
        {"profile": DIRECT_PROVIDER_PROFILE, "provider": "openai", "base_url": "https://provider.example.test/v1"},
    ).manifest()
    gateway_manifest = build_endpoint_profile_adapter(
        GATEWAY_PROFILE,
        {"profile": GATEWAY_PROFILE, "base_url": "https://gateway.example.test"},
    ).manifest()
    assert tuple(direct_manifest.observability_events) == tuple(gateway_manifest.observability_events)
    assert direct_manifest.configuration_schema != gateway_manifest.configuration_schema
    required = frozenset(MODEL_ENDPOINT_REQUIRED_CAPABILITIES)
    direct_decision = decide_binding(direct_manifest, direct_model_probe(), required_capabilities=required, optional_capabilities=frozenset())
    gateway_decision = decide_binding(gateway_manifest, direct_model_probe(), required_capabilities=required, optional_capabilities=frozenset())
    assert direct_decision.eligible is True
    assert gateway_decision.eligible is True
    assert gateway_decision.capability_deltas == direct_decision.capability_deltas


def test_default_loopback_adapter_and_unpinned_snapshots_carry_no_endpoint_profile() -> None:
    default_adapter = build_model_endpoint_adapter("http://127.0.0.1:1")
    snapshots = build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION)
    model_slot = _slot(snapshots, Port.MODEL_ENDPOINT.value)
    assert model_slot.binding_config["endpoint_profile"] is None
    assert frozen_endpoint_profile(model_slot) is None
    assert frozen_endpoint_profile(_slot(snapshots, Port.AGENT_RUNTIME.value)) is None
    assert frozen_endpoint_profile(None) is None
    assert not hasattr(default_adapter, "endpoint_profile")


def test_endpoint_profile_mint_rejects_invalid_configuration_before_pinning() -> None:
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_UNKNOWN_PROFILE):
        build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, endpoint_profile={"provider": "openai"})
    with pytest.raises(EndpointProfileConfigurationError, match=ERROR_INVALID_CONFIGURATION):
        build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, endpoint_profile=["not-a-mapping"])
    with pytest.raises(EndpointProfileConfigurationError, match=r"endpoint_profile\.invalid_endpoint"):
        build_slot_snapshots(graph_json=PIPELINE_GRAPH_DEFINITION, endpoint_profile={"profile": GATEWAY_PROFILE, "base_url": "http://example.com"})


def direct_model_probe() -> Any:
    from farna.ports import CapabilityProbeResult

    return CapabilityProbeResult(
        port=Port.MODEL_ENDPOINT.value,
        contract_version="1.0",
        observed_capabilities=frozenset(MODEL_ENDPOINT_REQUIRED_CAPABILITIES),
        succeeded=True,
    )
