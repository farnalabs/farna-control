"""Unit tests for the conformance kit versioned result and adapter registration gate."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from farna.core.capability_manifest import (
    CURRENT_KIT_CONTRACT_VERSION,
    CapabilityManifest,
    Port,
    load_capability_manifest,
)
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    KIT_CONTRACT_VERSION,
    ConformanceKitRegistry,
    ConformanceKitResult,
    contract_reference_adapter,
    proof_reference_from_kit_result,
    run_conformance_kit,
)
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


def _manifest(
    *,
    digest: str = _DIGEST_A,
    version: str = "1.0.0",
    identifier: str = "test-adapter",
    contract_version: str = "1.0",
) -> CapabilityManifest:
    payload: dict[str, Any] = {
        "port": "tracker",
        "contract_version": contract_version,
        "adapter": {"identifier": identifier, "version": version, "digest": digest},
        "required_capabilities": ["ticket.read"],
        "optional_capabilities": ["ticket.write"],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": ["tracker.read"],
        "adapter_private_events": [],
        "licence_metadata": {"licence": "MIT", "bundled_components": []},
        "proof_references": [],
    }
    return load_capability_manifest(payload)


def _kit_result(manifest: CapabilityManifest) -> ConformanceKitResult:
    reference = contract_reference_adapter(manifest.port)
    adapter = replace(
        reference,
        manifest=manifest,
        exercised_capabilities=tuple(sorted(manifest.supported_capabilities)),
    )
    result = run_conformance_kit(adapter)
    assert result.passed is True
    return result


def test_registration_stores_kit_contract_version_result_and_digest() -> None:
    manifest = _manifest()
    result = _kit_result(manifest)
    registry = ConformanceKitRegistry()
    registry.record_kit_result(result)
    registration = registry.register_adapter(manifest)
    assert registration.port == Port.TRACKER
    assert registration.contract_version == manifest.contract_version
    assert registration.adapter_identifier == manifest.adapter.identifier
    assert registration.adapter_version == manifest.adapter.version
    assert registration.adapter_digest == manifest.adapter.digest
    assert registration.manifest_digest == manifest.manifest_digest
    assert registration.kit_contract_version == KIT_CONTRACT_VERSION
    assert registration.kit_contract_version == CURRENT_KIT_CONTRACT_VERSION
    assert registration.kit_result_digest == result.kit_result_digest
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registry.get_registration(Port.TRACKER, "test-adapter") == registration
    assert registry.get_registration(Port.TRACKER, "unknown-adapter") is None
    proof = registration.proof_reference()
    assert proof == proof_reference_from_kit_result(result)
    assert proof.kind == "conformance_kit"
    assert proof.passed is True
    assert proof.contract_version == manifest.contract_version
    assert proof.adapter_digest == manifest.adapter.digest
    assert proof.kit_contract_version == KIT_CONTRACT_VERSION


def test_registration_requires_stored_passing_kit_result() -> None:
    manifest = _manifest()
    registry = ConformanceKitRegistry()
    assert registry.has_current_passing_result(manifest) is False
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(manifest)
    error = exc_info.value
    assert error.error_code == "conformance_kit.registration_blocked"
    assert error.port == "tracker"
    assert error.contract_version == "1.0"
    assert error.adapter == "test-adapter"
    assert error.adapter_digest == _DIGEST_A
    assert error.kit_contract_version == KIT_CONTRACT_VERSION
    assert "no stored conformance kit result" in error.reason
    assert "test-adapter" in str(error)
    failed = replace(_kit_result(manifest), passed=False)
    registry.record_kit_result(failed)
    assert registry.has_current_passing_result(manifest) is False
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(manifest)
    assert exc_info.value.reason == "stored conformance kit result did not pass"


def test_registration_requires_complete_and_manifest_matching_kit_result() -> None:
    manifest = _manifest()
    result = _kit_result(manifest)
    registry = ConformanceKitRegistry()
    registry.record_kit_result(replace(result, components=result.components[:-1]))
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(manifest)
    assert exc_info.value.reason == "stored conformance kit result does not cover the full component list"
    registry.record_kit_result(result)
    changed_version = _manifest(version="2.0.0")
    assert registry.stored_kit_result(changed_version) == result
    assert registry.has_current_passing_result(changed_version) is False
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(changed_version)
    assert exc_info.value.reason == "stored conformance kit result manifest digest does not match the manifest"


def test_changing_adapter_digest_without_fresh_passing_kit_result_blocks_registration() -> None:
    original = _manifest()
    changed = _manifest(digest=_DIGEST_B)
    registry = ConformanceKitRegistry()
    registry.record_kit_result(_kit_result(original))
    original_registration = registry.register_adapter(original)
    assert registry.has_current_passing_result(changed) is False
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(changed)
    assert exc_info.value.adapter_digest == _DIGEST_B
    assert "no stored conformance kit result" in exc_info.value.reason
    assert registry.get_registration(Port.TRACKER, "test-adapter") == original_registration
    fresh = _kit_result(changed)
    registry.record_kit_result(fresh)
    assert registry.has_current_passing_result(changed) is True
    changed_registration = registry.register_adapter(changed)
    assert changed_registration.adapter_digest == _DIGEST_B
    assert changed_registration.kit_result_digest == fresh.kit_result_digest
    assert registry.get_registration(Port.TRACKER, "test-adapter") == changed_registration


def test_old_kit_contract_version_result_is_not_current() -> None:
    manifest = _manifest()
    result = replace(_kit_result(manifest), kit_contract_version="0.9")
    registry = ConformanceKitRegistry()
    registry.record_kit_result(result)
    assert registry.stored_kit_result(manifest) is None
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(manifest)
    assert "no stored conformance kit result" in exc_info.value.reason


def test_registration_blocks_non_current_contract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    monkeypatch.setattr("farna.core.conformance_kit.registration.CURRENT_CONTRACT_VERSION", "1.1")
    registry = ConformanceKitRegistry()
    registry.record_kit_result(_kit_result(manifest))
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        registry.register_adapter(manifest)
    assert "is not the current contract version" in exc_info.value.reason
