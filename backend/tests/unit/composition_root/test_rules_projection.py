"""Unit tests for the rules-projection adapter and composition root."""

from __future__ import annotations

from dataclasses import replace

import pytest

from farna.adapters.rules_projection import RulesProjectionAdapter, RulesProjectionUnsupportedStackError
from farna.composition_root import (
    BETA_RULES_PROJECTION_BINDING_NAME,
    build_rules_projection_adapter,
    register_rules_projection_adapter,
    require_rules_projection_binding,
    rules_projection_binding_manifest_payload,
    rules_projection_capability_manifest,
)
from farna.core.capability_manifest import CapabilityManifest, Port, load_capability_manifest
from farna.core.conformance_kit import ConformanceKitRegistry, record_kit_result, run_conformance_kit
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError
from farna.ports import (
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PROBE_FAILED,
    BindingRefusedError,
    CapabilityProbeResult,
)
from farna.ports.rules_projection import (
    CAPABILITY_RULES_COMPILE,
    CAPABILITY_RULES_DIGEST_PIN,
    CAPABILITY_RULES_DRIFT_DETECT,
    CAPABILITY_RULES_PROJECT,
    RULES_PROJECTION_REQUIRED_CAPABILITIES,
)
from farna.reference_bindings import (
    BETA_RULES_PROJECTION_BINDING,
    RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
    reference_adapter_digest,
    reference_binding_payload,
)
from tests.unit.core.conformance_kit._rules_projection_conformance import build_rules_projection_adapter_under_test


class _StaticBinding:
    def __init__(self, manifest: CapabilityManifest, probe: CapabilityProbeResult) -> None:
        self._manifest = manifest
        self._probe = probe

    def manifest(self) -> CapabilityManifest:
        return self._manifest

    def probe(self) -> CapabilityProbeResult:
        return self._probe


def test_build_rules_projection_adapter_exposes_named_beta_binding_and_closed_manifest() -> None:
    adapter = build_rules_projection_adapter()
    manifest = adapter.manifest()
    assert isinstance(adapter, RulesProjectionAdapter)
    assert BETA_RULES_PROJECTION_BINDING_NAME == BETA_RULES_PROJECTION_BINDING
    assert BETA_RULES_PROJECTION_BINDING == "python-workspace-rules"
    assert adapter.adapter_identity == BETA_RULES_PROJECTION_BINDING
    assert adapter.stack_tuple == RULES_PROJECTION_SUPPORTED_STACK_TUPLE
    assert manifest.port is Port.RULES_PROJECTION
    assert manifest.adapter.identifier == BETA_RULES_PROJECTION_BINDING
    assert manifest.adapter.version == "1"
    assert manifest.adapter.digest == reference_adapter_digest(Port.RULES_PROJECTION)
    assert manifest.required_capabilities == tuple(sorted(RULES_PROJECTION_REQUIRED_CAPABILITIES))
    assert not manifest.optional_capabilities
    assert not manifest.credential_requirements


def test_rules_projection_binding_manifest_payload_matches_reference_binding_payload() -> None:
    assert rules_projection_binding_manifest_payload() == reference_binding_payload(Port.RULES_PROJECTION)
    assert rules_projection_capability_manifest() == build_rules_projection_adapter().manifest()


def test_build_rules_projection_adapter_honours_version_and_digest_overrides() -> None:
    digest = "sha256:" + "f" * 64
    adapter = build_rules_projection_adapter(adapter_version="2", adapter_digest=digest)
    manifest = adapter.manifest()
    assert manifest.adapter.version == "2"
    assert manifest.adapter.digest == digest
    assert manifest.manifest_digest != build_rules_projection_adapter().manifest().manifest_digest


def test_register_rules_projection_adapter_requires_a_passing_conformance_kit_result() -> None:
    empty_registry = ConformanceKitRegistry()
    with pytest.raises(AdapterRegistrationBlockedError) as blocked:
        register_rules_projection_adapter(empty_registry)
    assert blocked.value.error_code == "conformance_kit.registration_blocked"
    adapter_under_test, manifest, _adapter = build_rules_projection_adapter_under_test()
    result = run_conformance_kit(adapter_under_test)
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    registration = register_rules_projection_adapter(registry)
    assert registration.adapter_identifier == manifest.adapter.identifier
    assert registration.adapter_digest == manifest.adapter.digest
    assert registration.kit_passed is True
    assert registration.kit_result_digest == result.kit_result_digest


def test_require_rules_projection_binding_accepts_python_stack_and_refuses_typescript_stack() -> None:
    decision = require_rules_projection_binding()
    assert decision.eligible is True
    assert decision.port == Port.RULES_PROJECTION.value
    assert decision.available_capabilities == frozenset(
        {
            CAPABILITY_RULES_COMPILE,
            CAPABILITY_RULES_DIGEST_PIN,
            CAPABILITY_RULES_DRIFT_DETECT,
            CAPABILITY_RULES_PROJECT,
        },
    )
    assert not decision.capability_deltas
    adapter = build_rules_projection_adapter()
    assert require_rules_projection_binding(adapter).eligible is True
    typescript_adapter = build_rules_projection_adapter(stack_tuple="typescript-pnpm-vitest")
    with pytest.raises(BindingRefusedError) as exc_info:
        require_rules_projection_binding(typescript_adapter)
    assert exc_info.value.code == REFUSAL_PROBE_FAILED
    assert "typescript-pnpm-vitest" in typescript_adapter.probe().detail


def test_require_rules_projection_binding_refuses_missing_required_capability() -> None:
    payload = reference_binding_payload(Port.RULES_PROJECTION)
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != CAPABILITY_RULES_PROJECT]
    manifest = load_capability_manifest(payload)
    probe = CapabilityProbeResult(
        port=manifest.port.value,
        contract_version=manifest.contract_version,
        observed_capabilities=manifest.supported_capabilities,
        succeeded=True,
    )
    with pytest.raises(BindingRefusedError) as exc_info:
        require_rules_projection_binding(_StaticBinding(manifest, probe))
    assert exc_info.value.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert exc_info.value.decision.missing_required == (CAPABILITY_RULES_PROJECT,)


def test_rules_projection_composition_entry_points_reject_unsupported_stack() -> None:
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        rules_projection_capability_manifest(stack_tuple="typescript-pnpm-vitest")
    registry = ConformanceKitRegistry()
    adapter_under_test, _manifest, _adapter = build_rules_projection_adapter_under_test()
    record_kit_result(registry, run_conformance_kit(adapter_under_test))
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        register_rules_projection_adapter(registry, stack_tuple="typescript-pnpm-vitest")


def test_require_rules_projection_binding_refuses_a_failed_probe() -> None:
    manifest = build_rules_projection_adapter().manifest()
    failed_probe = replace(
        CapabilityProbeResult(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            observed_capabilities=manifest.supported_capabilities,
            succeeded=True,
        ),
        succeeded=False,
        observed_capabilities=frozenset(),
        detail="injected probe failure",
    )
    with pytest.raises(BindingRefusedError) as exc_info:
        require_rules_projection_binding(_StaticBinding(manifest, failed_probe))
    assert exc_info.value.code == REFUSAL_PROBE_FAILED
