"""Conformance case: core decisions never consult adapter identity (ARCH-02)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from farna.adapters.execution_environment import (
    EXECUTION_ENVIRONMENT_PORT,
    RuntimeProviderAdapter,
)
from farna.core.controller import decide_binding
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.local import LocalRuntimeProvider
from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, BindingDecision
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_TEARDOWN,
)
from tests.conformance.core_boundary._conformance import (
    CONFORMANCE_CASES,
    ConformanceCase,
    DeclaredTestManifest,
    RenamedFaultInjectingAdapter,
    decide_for_case,
    faulting_adapter,
)


def _assert_case_decision(decision: BindingDecision, case: ConformanceCase) -> None:
    assert decision.eligible is case.eligible
    assert decision.refusal_code == case.refusal_code
    assert decision.missing_required == case.missing_required
    assert tuple((delta.capability, delta.reason) for delta in decision.capability_deltas) == case.delta_reasons


@pytest.mark.parametrize("case", CONFORMANCE_CASES, ids=lambda case: case.name)
def test_identity_alias_produces_identical_core_decisions(case: ConformanceCase) -> None:
    base = faulting_adapter(case, adapter_identity="fault-injecting")
    alias = faulting_adapter(case, adapter_identity="fault-injecting-alias")
    renamed = RenamedFaultInjectingAdapter(
        adapter_identity="renamed-fault-injecting",
        manifest=case.manifest,
        observed_capabilities=case.observed_capabilities,
        probe_succeeded=case.probe_succeeded,
        probe_port=case.probe_port,
        probe_contract_version=case.probe_contract_version,
    )
    base_decision = decide_for_case(base, case)
    alias_decision = decide_for_case(alias, case)
    renamed_decision = decide_for_case(renamed, case)
    _assert_case_decision(base_decision, case)
    assert alias_decision == base_decision
    assert renamed_decision == base_decision


@pytest.mark.parametrize("case", CONFORMANCE_CASES, ids=lambda case: case.name)
def test_manifest_adapter_identity_does_not_change_core_decisions(case: ConformanceCase) -> None:
    base_manifest = DeclaredTestManifest(
        port=case.manifest.port,
        contract_version=case.manifest.contract_version,
        required_capabilities=case.manifest.required_capabilities,
        optional_capabilities=case.manifest.optional_capabilities,
        adapter_identity="manifest-identity-one",
    )
    alias_manifest = DeclaredTestManifest(
        port=case.manifest.port,
        contract_version=case.manifest.contract_version,
        required_capabilities=case.manifest.required_capabilities,
        optional_capabilities=case.manifest.optional_capabilities,
        adapter_identity="manifest-identity-alias",
    )
    base = decide_binding(
        base_manifest,
        faulting_adapter(case, adapter_identity="one").probe(),
        required_capabilities=case.required_capabilities,
        optional_capabilities=case.optional_capabilities,
    )
    alias = decide_binding(
        alias_manifest,
        faulting_adapter(case, adapter_identity="two").probe(),
        required_capabilities=case.required_capabilities,
        optional_capabilities=case.optional_capabilities,
    )
    assert base == alias


def test_real_execution_environment_adapter_runs_the_same_conformance_decision() -> None:
    adapter = RuntimeProviderAdapter(LocalRuntimeProvider(max_concurrency=1), adapter_identity="local-real")
    decision = decide_binding(
        adapter.manifest(),
        adapter.probe(),
        required_capabilities=tuple(sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES)),
        optional_capabilities=(CAPABILITY_LOG_TAIL, CAPABILITY_ISOLATION_ENFORCE),
    )
    assert decision.port == EXECUTION_ENVIRONMENT_PORT
    assert decision.eligible is True
    assert decision.refusal_code is None
    assert not decision.missing_required
    delta_capabilities = tuple(delta.capability for delta in decision.capability_deltas)
    assert not delta_capabilities


class _MissingTeardownRuntimeProvider:
    provider_id = "missing-teardown-runtime"

    async def create_workspace(self, spec: Any) -> str:
        return "ref"

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
        return None

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        return []

    async def get_info(self, provider_ref: str, path: str) -> Any:
        return None


def test_identity_alias_runtime_provider_adapters_produce_identical_core_decisions() -> None:
    required = tuple(sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES))
    optional = (CAPABILITY_LOG_TAIL, CAPABILITY_ISOLATION_ENFORCE)
    base_adapter = RuntimeProviderAdapter(LocalRuntimeProvider(max_concurrency=1), adapter_identity="runtime-one")
    alias_adapter = RuntimeProviderAdapter(LocalRuntimeProvider(max_concurrency=1), adapter_identity="runtime-alias")
    base_decision = decide_binding(
        base_adapter.manifest(),
        base_adapter.probe(),
        required_capabilities=required,
        optional_capabilities=optional,
    )
    alias_decision = decide_binding(
        alias_adapter.manifest(),
        alias_adapter.probe(),
        required_capabilities=required,
        optional_capabilities=optional,
    )
    assert base_decision.eligible is True
    assert alias_decision == base_decision

    fault_one = RuntimeProviderAdapter(cast(RuntimeProvider, _MissingTeardownRuntimeProvider()), adapter_identity="fault-one")
    fault_alias = RuntimeProviderAdapter(cast(RuntimeProvider, _MissingTeardownRuntimeProvider()), adapter_identity="fault-alias")
    fault_one_decision = decide_binding(
        fault_one.manifest(),
        fault_one.probe(),
        required_capabilities=required,
        optional_capabilities=optional,
    )
    fault_alias_decision = decide_binding(
        fault_alias.manifest(),
        fault_alias.probe(),
        required_capabilities=required,
        optional_capabilities=optional,
    )
    assert fault_one_decision.eligible is False
    assert fault_one_decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert fault_one_decision.missing_required == (CAPABILITY_WORKSPACE_TEARDOWN,)
    assert fault_alias_decision == fault_one_decision
