"""Conformance cases: real adapter and fault-injecting fake run the same kit suite."""

from __future__ import annotations

from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    ConformanceKitRegistry,
    run_conformance_kit,
)
from tests.conformance.conformance_kit._conformance import (
    build_fault_injecting_fake_adapter_under_test,
    build_real_adapter_under_test,
)


def test_real_adapter_and_fake_run_the_same_suite() -> None:
    real_adapter, _real_manifest = build_real_adapter_under_test()
    fake_adapter, _fake_manifest = build_fault_injecting_fake_adapter_under_test()
    real_result = run_conformance_kit(real_adapter)
    fake_result = run_conformance_kit(fake_adapter)
    assert real_result.passed is True
    assert fake_result.passed is True
    assert tuple(result.component for result in real_result.components) == KIT_COMPONENTS
    assert tuple(result.component for result in fake_result.components) == KIT_COMPONENTS
    assert tuple(result.component for result in real_result.components) == tuple(result.component for result in fake_result.components)
    assert real_result.adapter_identifier == "local-real"
    assert fake_result.adapter_identifier == "fault-injecting-fake"
    assert real_result.adapter_digest != fake_result.adapter_digest
    assert real_result.port == fake_result.port
    assert real_result.contract_version == fake_result.contract_version


def test_real_adapter_passing_kit_result_registers_adapter_manifest() -> None:
    real_adapter, real_manifest = build_real_adapter_under_test()
    result = run_conformance_kit(real_adapter)
    registry = ConformanceKitRegistry()
    registry.record_kit_result(result)
    registration = registry.register_adapter(real_manifest)
    assert registration.adapter_identifier == "local-real"
    assert registration.adapter_digest == real_manifest.adapter.digest
    assert registration.kit_contract_version == result.kit_contract_version
    assert registration.kit_result_digest == result.kit_result_digest
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registry.get_registration(real_manifest.port, real_manifest.adapter.identifier) == registration
