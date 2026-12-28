"""Conformance cases: real adapter and fault-injecting fake run the same kit suite."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from farna.composition_root import build_execution_environment_adapter, register_execution_environment_adapter
from farna.core.capability_manifest import Port, dump_capability_manifest, port_contract
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    MISSING_REQUIRED_CAPABILITY_ERROR_CODE,
    ConformanceKitRegistry,
    FaultScenario,
    KitComponent,
    ProvenanceClass,
    WireReplayResult,
    get_registration,
    has_current_passing_result,
    record_kit_result,
    register_adapter,
    run_conformance_kit,
)
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError
from farna.core.runtime_provider.local import LocalRuntimeProvider
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)
from tests.unit.core.conformance_kit._conformance import (
    FAKE_ADAPTER_DIGEST,
    FAKE_PROVIDER_ID,
    MANIFEST_WIRE_FIXTURE_NAME,
    PROBE_WIRE_FIXTURE_NAME,
    REAL_ADAPTER_DIGEST,
    build_conforming_fake_adapter_under_test,
    build_fault_injecting_fake_adapter_under_test,
    build_real_adapter_under_test,
)


class _MissingTeardownProvider:
    """A provider whose real adapter probe loses the required teardown capability."""

    provider_id = "missing-teardown"

    async def create_workspace(self, spec: Any) -> str:
        return "ref"

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
        raise NotImplementedError

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None


def test_real_adapter_and_fake_run_the_same_suite() -> None:
    conforming_fake, _conforming_manifest = build_conforming_fake_adapter_under_test()
    real_adapter, real_manifest = build_real_adapter_under_test()
    fake_adapter, fake_manifest = build_fault_injecting_fake_adapter_under_test()
    conforming_result = run_conformance_kit(conforming_fake)
    real_result = run_conformance_kit(real_adapter)
    fake_result = run_conformance_kit(fake_adapter)
    assert conforming_result.passed is True
    assert real_result.passed is True
    assert fake_result.passed is False
    assert tuple(result.component for result in real_result.components) == KIT_COMPONENTS
    assert tuple(result.component for result in fake_result.components) == KIT_COMPONENTS
    assert tuple(result.component for result in real_result.components) == tuple(result.component for result in fake_result.components)
    assert real_result.adapter_identifier == "local"
    assert fake_result.adapter_identifier == FAKE_PROVIDER_ID
    assert real_result.adapter_digest == REAL_ADAPTER_DIGEST
    assert fake_result.adapter_digest == FAKE_ADAPTER_DIGEST
    assert real_manifest.adapter.digest != fake_manifest.adapter.digest
    assert real_result.port == fake_result.port
    assert real_result.contract_version == fake_result.contract_version
    assert fake_result.failed_components == (
        KitComponent.CAPABILITY_PROBE,
        KitComponent.GOVERNANCE_ENVELOPE_DIFF,
        KitComponent.PROVENANCE_TABLE,
        KitComponent.FAULT_BATTERY,
        KitComponent.EDGE_BATTERY,
        KitComponent.CAPTURED_WIRE_FIXTURES,
        KitComponent.REDACTION_AND_CREDENTIAL,
    )
    diagnostics = {result.component: result.diagnostics for result in fake_result.components}
    expected_fragments = {
        KitComponent.CAPABILITY_PROBE: "capability_probe",
        KitComponent.GOVERNANCE_ENVELOPE_DIFF: "events[0].name: expected",
        KitComponent.PROVENANCE_TABLE: "derived provenance requires method",
        KitComponent.FAULT_BATTERY: "did not fail closed",
        KitComponent.EDGE_BATTERY: "duplicated an external write",
        KitComponent.CAPTURED_WIRE_FIXTURES: "response shape drifted",
        KitComponent.REDACTION_AND_CREDENTIAL: "credential material was not redacted",
    }
    for component, fragment in expected_fragments.items():
        assert diagnostics[component]
        assert any(fragment in diagnostic for diagnostic in diagnostics[component])
    assert real_adapter.fault_outcomes[FaultScenario.MISSING_REQUIRED_CAPABILITY].error_code == MISSING_REQUIRED_CAPABILITY_ERROR_CODE
    assert real_adapter.fault_outcomes[FaultScenario.TIMEOUT].failed_closed is True
    assert fake_adapter.fault_outcomes[FaultScenario.TIMEOUT].failed_closed is False


def test_real_adapter_projection_derives_outputs_from_the_real_adapter() -> None:
    provider = LocalRuntimeProvider(max_concurrency=1)
    real_adapter, manifest = build_real_adapter_under_test()
    adapter = build_execution_environment_adapter(
        provider,
        adapter_version=manifest.adapter.version,
        adapter_digest=manifest.adapter.digest,
    )
    probe = adapter.probe()
    expected_capabilities = frozenset(
        {
            CAPABILITY_WORKSPACE_CREATE,
            CAPABILITY_WORKSPACE_EXEC,
            CAPABILITY_WORKSPACE_FILE_READ,
            CAPABILITY_WORKSPACE_FILE_WRITE,
            CAPABILITY_WORKSPACE_TEARDOWN,
            CAPABILITY_LOG_TAIL,
            CAPABILITY_ISOLATION_ENFORCE,
        },
    )
    assert probe.observed_capabilities == expected_capabilities
    assert real_adapter.manifest == manifest
    assert real_adapter.exercised_capabilities == tuple(sorted(probe.observed_capabilities))
    assert tuple(event.name for event in real_adapter.governance_envelope.events) == tuple(sorted(manifest.observability_events))
    assert tuple(event.name for event in real_adapter.governance_envelope.events) == tuple(
        sorted(port_contract(Port.EXECUTION_ENVIRONMENT).governance_events),
    )
    observed_fields = {record.field for record in real_adapter.provenance_table if record.provenance_class is ProvenanceClass.OBSERVED}
    assert observed_fields == {f"capability.{capability}" for capability in probe.observed_capabilities}
    reported = [record for record in real_adapter.provenance_table if record.provenance_class is ProvenanceClass.REPORTED]
    assert len(reported) == 1
    assert reported[0].author == manifest.adapter.identifier
    manifest_fixture = next(fixture for fixture in real_adapter.wire_fixtures if fixture.name == MANIFEST_WIRE_FIXTURE_NAME)
    probe_fixture = next(fixture for fixture in real_adapter.wire_fixtures if fixture.name == PROBE_WIRE_FIXTURE_NAME)
    assert manifest_fixture.response == dump_capability_manifest(manifest)
    assert probe_fixture.response["observed_capabilities"] == sorted(probe.observed_capabilities)
    manifest_replay = real_adapter.replay_wire_fixture(manifest_fixture)
    assert manifest_replay == WireReplayResult(
        request=manifest_fixture.request,
        response=dump_capability_manifest(manifest),
    )
    probe_replay = real_adapter.replay_wire_fixture(probe_fixture)
    assert probe_replay.response["observed_capabilities"] == sorted(probe.observed_capabilities)
    assert probe_replay.response["succeeded"] is True
    missing_outcome = real_adapter.fault_outcomes[FaultScenario.MISSING_REQUIRED_CAPABILITY]
    assert missing_outcome.error_code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert missing_outcome.failed_closed is True
    for outcome in real_adapter.fault_outcomes.values():
        assert outcome.failed_closed is True
        assert outcome.error_code


def test_real_adapter_manifest_probe_defect_fails_the_same_kit() -> None:
    real_adapter, _real_manifest = build_real_adapter_under_test()
    broken = replace(real_adapter, exercised_capabilities=real_adapter.exercised_capabilities[:-1])
    result = run_conformance_kit(broken)
    assert result.passed is False
    assert KitComponent.CAPABILITY_PROBE in result.failed_components


def test_real_provider_probe_regression_fails_the_same_kit() -> None:
    degraded_adapter, _manifest = build_real_adapter_under_test(
        provider=_MissingTeardownProvider(),  # type: ignore[arg-type]
    )
    result = run_conformance_kit(degraded_adapter)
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


def test_deliberately_broken_fake_cannot_pass_kit_registration() -> None:
    broken_adapter, broken_manifest = build_fault_injecting_fake_adapter_under_test()
    result = run_conformance_kit(broken_adapter)
    assert result.passed is False
    assert broken_manifest.claimable_as_supported() is False
    registry = ConformanceKitRegistry()
    record_kit_result(registry, result)
    assert has_current_passing_result(registry, broken_manifest) is False
    with pytest.raises(AdapterRegistrationBlockedError) as exc_info:
        register_adapter(registry, broken_manifest)
    error = exc_info.value
    assert error.error_code == "conformance_kit.registration_blocked"
    assert "stored conformance kit result did not pass; failed components:" in error.reason
    for component in result.failed_components:
        assert component.value in error.reason
    assert get_registration(registry, broken_manifest.port, broken_manifest.adapter.identifier) is None
