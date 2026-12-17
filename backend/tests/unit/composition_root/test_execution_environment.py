"""Unit tests for execution-environment adapter assembly and refusal messages."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import pytest

from farna.adapters.execution_environment import (
    EXECUTION_ENVIRONMENT_CONTRACT_VERSION,
    EXECUTION_ENVIRONMENT_PORT,
    RuntimeProviderAdapter,
)
from farna.composition_root.execution_environment import (
    build_execution_environment_adapter,
    execution_environment_capability_manifest,
    execution_environment_refusal_message,
    register_execution_environment_adapter,
    require_execution_environment_binding,
)
from farna.core.capability_manifest import Port, port_contract
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    AdapterRegistrationBlockedError,
    ConformanceKitRegistry,
    contract_reference_adapter,
    record_kit_result,
    run_conformance_kit,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingDecision,
    BindingRefusedError,
    CapabilityDelta,
)
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)


class _BareProvider:
    provider_id = "bare-test-provider"

    async def create_workspace(self, spec: Any) -> str:
        return "ref"

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
        raise NotImplementedError

    async def destroy_workspace(self, provider_ref: str) -> None:
        return None


class _IsolatingProvider(_BareProvider):
    provider_id = "isolating-provider"

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None

    async def read_log_tail(self, provider_ref: str, *, max_bytes: int) -> bytes:
        return b""

    async def apply_isolation(self, provider_ref: str, spec: Any, policy: Any) -> None:
        return None


class _AnonymousProvider(_BareProvider):
    provider_id = 42


def test_build_adapter_uses_provider_identity() -> None:
    adapter = build_execution_environment_adapter(cast("RuntimeProvider", _BareProvider()))
    assert adapter.adapter_identity == "bare-test-provider"
    assert adapter.manifest().contract_version == EXECUTION_ENVIRONMENT_CONTRACT_VERSION
    assert adapter.manifest().adapter_identity == "bare-test-provider"


@pytest.mark.asyncio
async def test_adapter_forwards_workspace_operations_to_the_bound_provider() -> None:
    class _Provider(_BareProvider):
        def __init__(self) -> None:
            self.calls: list[tuple[Any, ...]] = []

        async def create_workspace(self, spec: Any) -> str:
            self.calls.append(("create", spec))
            return "ws-forwarded"

        async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
            self.calls.append(("exec", provider_ref, command, kwargs))
            return "exec-result"

        async def destroy_workspace(self, provider_ref: str) -> None:
            self.calls.append(("destroy", provider_ref))

    provider = _Provider()
    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", provider), adapter_identity="forwarding-provider")
    assert await adapter.create_workspace({"spec": 1}) == "ws-forwarded"
    assert await adapter.exec_command("ws-forwarded", ["echo", "hi"], cmd_timeout=30) == "exec-result"
    await adapter.destroy_workspace("ws-forwarded")
    assert provider.calls == [
        ("create", {"spec": 1}),
        ("exec", "ws-forwarded", ["echo", "hi"], {"cmd_timeout": 30}),
        ("destroy", "ws-forwarded"),
    ]


def test_build_adapter_falls_back_to_class_name() -> None:
    adapter = build_execution_environment_adapter(cast("RuntimeProvider", _AnonymousProvider()))
    assert adapter.adapter_identity == "_AnonymousProvider"


def test_real_adapter_manifest_and_probe_match_structural_capabilities() -> None:
    provider = _IsolatingProvider()
    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", provider), adapter_identity="isolating")
    manifest = adapter.manifest()
    probe = adapter.probe()
    expected = frozenset(
        {
            CAPABILITY_WORKSPACE_CREATE,
            CAPABILITY_WORKSPACE_EXEC,
            CAPABILITY_WORKSPACE_TEARDOWN,
            CAPABILITY_WORKSPACE_FILE_READ,
            CAPABILITY_WORKSPACE_FILE_WRITE,
            CAPABILITY_LOG_TAIL,
            CAPABILITY_ISOLATION_ENFORCE,
        },
    )
    assert manifest.supported_capabilities == expected
    assert probe.observed_capabilities == expected
    assert manifest.required_capabilities == (
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_FILE_READ,
        CAPABILITY_WORKSPACE_FILE_WRITE,
        CAPABILITY_WORKSPACE_TEARDOWN,
    )
    assert manifest.optional_capabilities == (CAPABILITY_ISOLATION_ENFORCE, CAPABILITY_LOG_TAIL)
    assert manifest.port == EXECUTION_ENVIRONMENT_PORT
    assert probe.port == EXECUTION_ENVIRONMENT_PORT


def test_absent_methods_are_not_observed_by_the_probe() -> None:
    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", _BareProvider()), adapter_identity="bare")
    observed = adapter.probe().observed_capabilities
    assert observed == frozenset(
        {
            CAPABILITY_WORKSPACE_CREATE,
            CAPABILITY_WORKSPACE_EXEC,
            CAPABILITY_WORKSPACE_TEARDOWN,
        },
    )
    assert CAPABILITY_WORKSPACE_FILE_READ not in adapter.manifest().optional_capabilities
    assert CAPABILITY_LOG_TAIL not in adapter.manifest().optional_capabilities
    assert CAPABILITY_ISOLATION_ENFORCE not in adapter.manifest().optional_capabilities


def test_require_binding_returns_eligible_decision_for_bare_provider() -> None:
    decision = require_execution_environment_binding(cast("RuntimeProvider", _BareProvider()))
    assert decision.eligible is True
    assert decision.refusal_code is None
    assert decision.port == EXECUTION_ENVIRONMENT_PORT


def test_require_binding_records_optional_delta() -> None:
    decision = require_execution_environment_binding(
        cast("RuntimeProvider", _BareProvider()),
        optional_capabilities=(CAPABILITY_LOG_TAIL,),
    )
    assert decision.eligible is True
    assert decision.capability_deltas[0].capability == CAPABILITY_LOG_TAIL
    assert decision.capability_deltas[0].reason == DELTA_REASON_NOT_DECLARED


def test_probe_fails_closed_when_provider_exposes_no_capability_method() -> None:
    class _Empty:
        pass

    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", _Empty()), adapter_identity="empty")
    probe = adapter.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "no execution-environment capability" in probe.detail
    with pytest.raises(BindingRefusedError) as exc_info:
        require_execution_environment_binding(cast("RuntimeProvider", _Empty()))
    assert exc_info.value.code == REFUSAL_PROBE_FAILED


def test_require_binding_raises_named_refusal_when_capability_missing() -> None:
    with pytest.raises(BindingRefusedError) as exc_info:
        require_execution_environment_binding(
            cast("RuntimeProvider", _BareProvider()),
            required_capabilities=(CAPABILITY_LOG_TAIL,),
        )
    error = exc_info.value
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert error.adapter_identity == "bare-test-provider"
    assert CAPABILITY_LOG_TAIL in str(error)


def test_missing_method_attributes_are_not_observed_capabilities() -> None:
    class _Missing:
        pass

    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", _Missing()), adapter_identity="missing")
    assert adapter.manifest().supported_capabilities
    assert not adapter.probe().observed_capabilities


@pytest.mark.parametrize(
    ("refusal_code", "expected_fragment"),
    [
        (REFUSAL_MISSING_REQUIRED_CAPABILITY, "does not provide required capabilities"),
        (REFUSAL_PORT_MISMATCH, "did not match the execution-environment port"),
        (REFUSAL_CONTRACT_VERSION_MISMATCH, "incompatible contract version"),
        (REFUSAL_PROBE_FAILED, "capability probe failed"),
        (REFUSAL_UNDECLARED_CAPABILITY, "undeclared capabilities"),
        ("unknown_refusal", "cannot satisfy the required capabilities"),
    ],
)
def test_refusal_messages_are_specific_per_code(refusal_code: str, expected_fragment: str) -> None:
    decision = BindingDecision(
        port=EXECUTION_ENVIRONMENT_PORT,
        eligible=False,
        refusal_code=refusal_code,
        missing_required=("workspace.exec",),
        capability_deltas=(CapabilityDelta(port=EXECUTION_ENVIRONMENT_PORT, capability="x", required=False, reason="not_observed", effect="e"),),
        available_capabilities=frozenset(),
    )
    assert expected_fragment in execution_environment_refusal_message(decision)


def test_probe_fails_closed_when_provider_attribute_raises() -> None:
    class _RaisingProvider:
        provider_id = "raising-provider"

        @property
        def exec_command(self) -> Any:
            raise RuntimeError("capability probe exploded")

    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", _RaisingProvider()), adapter_identity="raising")
    probe = adapter.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "RuntimeError: capability probe exploded" in probe.detail


_DIGEST = "sha256:" + "3" * 64


def test_capability_manifest_builds_closed_manifest_for_bound_provider() -> None:
    manifest = execution_environment_capability_manifest(
        cast("RuntimeProvider", _IsolatingProvider()),
        adapter_version="2",
        adapter_digest=_DIGEST,
    )
    assert manifest.port == Port.EXECUTION_ENVIRONMENT
    assert manifest.contract_version == EXECUTION_ENVIRONMENT_CONTRACT_VERSION
    assert manifest.adapter.identifier == "isolating-provider"
    assert manifest.adapter.version == "2"
    assert manifest.adapter.digest == _DIGEST
    assert manifest.required_capabilities == (
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_FILE_READ,
        CAPABILITY_WORKSPACE_FILE_WRITE,
        CAPABILITY_WORKSPACE_TEARDOWN,
    )
    assert manifest.optional_capabilities == (CAPABILITY_ISOLATION_ENFORCE, CAPABILITY_LOG_TAIL)
    assert manifest.observability_events == tuple(sorted(port_contract(Port.EXECUTION_ENVIRONMENT).governance_events))
    assert not manifest.degraded_modes
    assert not manifest.adapter_private_events
    assert not manifest.proof_references
    assert manifest.claimable_as_supported() is False


def _passing_kit_result(manifest: Any) -> Any:
    reference = contract_reference_adapter(manifest.port)
    adapter = replace(reference, manifest=manifest, exercised_capabilities=tuple(sorted(manifest.supported_capabilities)))
    result = run_conformance_kit(adapter)
    assert result.passed is True
    return result


def test_register_execution_environment_adapter_uses_passing_kit_gate() -> None:
    provider = cast("RuntimeProvider", _IsolatingProvider())
    manifest = execution_environment_capability_manifest(
        provider,
        adapter_version="1",
        adapter_digest=_DIGEST,
    )
    result = _passing_kit_result(manifest)
    registry = ConformanceKitRegistry()
    with pytest.raises(AdapterRegistrationBlockedError):
        register_execution_environment_adapter(
            provider,
            registry,
            adapter_version="1",
            adapter_digest=_DIGEST,
        )
    record_kit_result(registry, result)
    registration = register_execution_environment_adapter(
        provider,
        registry,
        adapter_version="1",
        adapter_digest=_DIGEST,
    )
    assert registration.adapter_identifier == "isolating-provider"
    assert registration.adapter_digest == _DIGEST
    assert registration.kit_result_digest == result.kit_result_digest
    assert registration.kit_components == KIT_COMPONENTS
