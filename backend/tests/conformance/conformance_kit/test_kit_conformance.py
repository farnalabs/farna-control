"""Conformance cases: real adapter and fault-injecting fake run the same kit suite."""

from __future__ import annotations

from dataclasses import replace

from farna.composition_root import register_execution_environment_adapter
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    ConformanceKitRegistry,
    FaultScenario,
    KitComponent,
    record_kit_result,
    run_conformance_kit,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider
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
    assert real_result.adapter_identifier == "local"
    assert fake_result.adapter_identifier == "fault-injecting-fake"
    assert real_result.adapter_digest != fake_result.adapter_digest
    assert real_result.port == fake_result.port
    assert real_result.contract_version == fake_result.contract_version
    assert real_adapter.fault_outcomes[FaultScenario.TIMEOUT].error_code == "local.fault.timeout"
    assert fake_adapter.fault_outcomes[FaultScenario.TIMEOUT].error_code == "fault-injecting-fake.fault.timeout"


def test_real_adapter_manifest_probe_defect_fails_the_same_kit() -> None:
    real_adapter, _real_manifest = build_real_adapter_under_test()
    broken = replace(real_adapter, exercised_capabilities=real_adapter.exercised_capabilities[:-1])
    result = run_conformance_kit(broken)
    assert result.passed is False
    assert KitComponent.CAPABILITY_PROBE in result.failed_components


def test_real_adapter_passing_kit_result_registers_adapter_manifest() -> None:
    real_adapter, real_manifest = build_real_adapter_under_test()
    result = run_conformance_kit(real_adapter)
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    registration = register_execution_environment_adapter(
        LocalRuntimeProvider(max_concurrency=1),
        registry,
        adapter_version="1",
        adapter_digest=real_manifest.adapter.digest,
    )
    assert registration.adapter_identifier == "local"
    assert registration.adapter_digest == real_manifest.adapter.digest
    assert registration.kit_contract_version == result.kit_contract_version
    assert registration.kit_result_digest == result.kit_result_digest
    assert registration.kit_passed is True
    assert registration.kit_components == KIT_COMPONENTS
    assert registry.get_registration(real_manifest.port, real_manifest.adapter.identifier) == registration
