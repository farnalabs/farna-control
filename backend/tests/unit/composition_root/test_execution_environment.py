"""Unit tests for execution-environment adapter assembly and refusal messages."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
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
from farna.core.capability_manifest import (
    IncompatibleContractVersionError,
    Port,
    UnknownCapabilityError,
    UnknownContractVersionError,
    dump_capability_manifest,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    AdapterRegistrationBlockedError,
    ConformanceKitRegistry,
    contract_reference_adapter,
    record_kit_result,
    run_conformance_kit,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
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

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        return []

    async def get_info(self, provider_ref: str, path: str) -> Any:
        return SimpleNamespace(path=path, size=0, is_dir=False)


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
            CAPABILITY_WORKSPACE_FILE_READ,
            CAPABILITY_WORKSPACE_FILE_WRITE,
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
    message = execution_environment_refusal_message(decision, adapter_identity="probe-provider")
    assert expected_fragment in message
    assert "port 'execution_environment'" in message
    assert "adapter 'probe-provider'" in message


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


_CAPABILITY_METHOD_NAMES: dict[str, tuple[str, ...]] = {
    CAPABILITY_WORKSPACE_CREATE: ("create_workspace",),
    CAPABILITY_WORKSPACE_EXEC: ("exec_command", "exec_command_stream"),
    CAPABILITY_WORKSPACE_FILE_READ: ("read_file", "list_files", "get_info"),
    CAPABILITY_WORKSPACE_FILE_WRITE: ("write_file",),
    CAPABILITY_WORKSPACE_TEARDOWN: ("destroy_workspace", "destroy_workspace_by_ref"),
    CAPABILITY_LOG_TAIL: ("read_log_tail",),
    CAPABILITY_ISOLATION_ENFORCE: ("apply_isolation",),
}


def _probe_provider(
    *,
    omitted_capabilities: frozenset[str] = frozenset(),
    with_log_tail: bool = True,
    with_isolation: bool = True,
) -> Any:
    async def _noop(*_args: Any, **_kwargs: Any) -> Any:
        return None

    attrs: dict[str, Any] = {"provider_id": "probe-provider"}
    for capability, methods in _CAPABILITY_METHOD_NAMES.items():
        if capability in omitted_capabilities:
            continue
        if capability == CAPABILITY_LOG_TAIL and not with_log_tail:
            continue
        if capability == CAPABILITY_ISOLATION_ENFORCE and not with_isolation:
            continue
        for method_name in methods:
            attrs[method_name] = _noop
    return type("_ProbeProvider", (), attrs)()


def test_runtime_adapter_exposes_closed_capability_manifest() -> None:
    provider = cast("RuntimeProvider", _probe_provider())
    default_adapter = build_execution_environment_adapter(provider, adapter_version="2")
    default_manifest = default_adapter.capability_manifest()
    assert default_manifest.port == Port.EXECUTION_ENVIRONMENT
    assert default_manifest.contract_version == EXECUTION_ENVIRONMENT_CONTRACT_VERSION
    assert default_manifest.adapter.identifier == "probe-provider"
    assert default_manifest.adapter.version == "2"
    assert default_manifest.adapter.digest.startswith("sha256:")
    assert set(default_manifest.required_capabilities) == EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
    assert CAPABILITY_LOG_TAIL in default_manifest.optional_capabilities
    assert CAPABILITY_LOG_TAIL in default_manifest.supported_capabilities
    assert default_adapter.capability_manifest() == default_manifest

    explicit_adapter = RuntimeProviderAdapter(
        provider,
        adapter_identity="probe-provider",
        adapter_version="2",
        adapter_digest=_DIGEST,
    )
    explicit_manifest = explicit_adapter.capability_manifest()
    assert explicit_manifest.adapter.digest == _DIGEST
    assert explicit_manifest == execution_environment_capability_manifest(
        provider,
        adapter_version="2",
        adapter_digest=_DIGEST,
    )


def test_execution_environment_manifest_rejects_unknown_capability_with_named_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.runtime_provider import execution_environment_capabilities

    monkeypatch.setattr(
        execution_environment_capabilities,
        "declared_optional_capabilities_for_provider_class",
        lambda _provider_cls: ("workspace.teleport",),
    )
    provider = cast("RuntimeProvider", _IsolatingProvider())
    adapter = RuntimeProviderAdapter(
        provider,
        adapter_identity="isolating-provider",
        adapter_version="1",
        adapter_digest=_DIGEST,
    )
    with pytest.raises(UnknownCapabilityError) as adapter_info:
        adapter.capability_manifest()
    adapter_error = adapter_info.value
    assert adapter_error.error_code == "capability_manifest.unknown_capability"
    assert adapter_error.capability == "workspace.teleport"
    assert adapter_error.port == EXECUTION_ENVIRONMENT_PORT
    assert adapter_error.contract_version == EXECUTION_ENVIRONMENT_CONTRACT_VERSION
    assert adapter_error.adapter == "isolating-provider"
    assert "workspace.teleport" in str(adapter_error)
    with pytest.raises(UnknownCapabilityError) as helper_info:
        execution_environment_capability_manifest(
            provider,
            adapter_version="1",
            adapter_digest=_DIGEST,
        )
    helper_error = helper_info.value
    assert helper_error.capability == "workspace.teleport"
    assert helper_error.port == EXECUTION_ENVIRONMENT_PORT
    assert helper_error.contract_version == EXECUTION_ENVIRONMENT_CONTRACT_VERSION
    assert helper_error.adapter == "isolating-provider"


def test_execution_environment_manifest_rejects_unknown_and_incompatible_contract_versions() -> None:
    manifest = execution_environment_capability_manifest(
        cast("RuntimeProvider", _IsolatingProvider()),
        adapter_version="1",
        adapter_digest=_DIGEST,
    )
    payload = dump_capability_manifest(manifest)
    malformed = dict(payload, contract_version="v-next")
    with pytest.raises(UnknownContractVersionError) as malformed_info:
        load_capability_manifest(malformed)
    malformed_error = malformed_info.value
    assert malformed_error.error_code == "capability_manifest.unknown_contract_version"
    assert malformed_error.port == EXECUTION_ENVIRONMENT_PORT
    assert malformed_error.contract_version == "v-next"
    assert malformed_error.adapter == "isolating-provider"
    newer_major = dict(payload, contract_version="2.0")
    with pytest.raises(IncompatibleContractVersionError) as incompatible_info:
        load_capability_manifest(newer_major)
    incompatible_error = incompatible_info.value
    assert incompatible_error.error_code == "capability_manifest.incompatible_contract_version"
    assert incompatible_error.port == EXECUTION_ENVIRONMENT_PORT
    assert incompatible_error.contract_version == "2.0"
    assert incompatible_error.adapter == "isolating-provider"


def test_runtime_provider_adapter_manifest_rejects_incompatible_contract_version() -> None:
    adapter = RuntimeProviderAdapter(
        cast("RuntimeProvider", _IsolatingProvider()),
        adapter_identity="isolating-provider",
        contract_version="2.0",
        adapter_digest=_DIGEST,
    )
    with pytest.raises(IncompatibleContractVersionError) as exc_info:
        adapter.manifest()
    error = exc_info.value
    assert error.port == EXECUTION_ENVIRONMENT_PORT
    assert error.contract_version == "2.0"
    assert error.adapter == "isolating-provider"
    malformed = RuntimeProviderAdapter(
        cast("RuntimeProvider", _IsolatingProvider()),
        adapter_identity="isolating-provider",
        contract_version="v-next",
        adapter_digest=_DIGEST,
    )
    with pytest.raises(UnknownContractVersionError) as malformed_info:
        malformed.capability_manifest()
    malformed_error = malformed_info.value
    assert malformed_error.port == EXECUTION_ENVIRONMENT_PORT
    assert malformed_error.contract_version == "v-next"
    assert malformed_error.adapter == "isolating-provider"


@pytest.mark.parametrize("capability", sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES))
def test_capability_probe_covers_each_required_capability_and_refuses_its_absence(capability: str) -> None:
    provider = _probe_provider()
    adapter = RuntimeProviderAdapter(cast("RuntimeProvider", provider), adapter_identity="probe-provider")
    manifest = adapter.manifest()
    assert capability in manifest.required_capabilities
    assert capability in manifest.supported_capabilities
    assert capability in adapter.probe().observed_capabilities

    missing_provider = _probe_provider(omitted_capabilities=frozenset({capability}))
    missing_adapter = RuntimeProviderAdapter(cast("RuntimeProvider", missing_provider), adapter_identity="probe-provider")
    assert capability not in missing_adapter.probe().observed_capabilities
    with pytest.raises(BindingRefusedError) as exc_info:
        require_execution_environment_binding(cast("RuntimeProvider", missing_provider))
    error = exc_info.value
    assert error.code == REFUSAL_MISSING_REQUIRED_CAPABILITY
    assert error.adapter_identity == "probe-provider"
    assert error.decision.port == EXECUTION_ENVIRONMENT_PORT
    assert capability in error.decision.missing_required
    assert capability in str(error)


def test_execution_environment_manifest_covers_log_tail_and_records_optional_delta() -> None:
    contract = port_contract(Port.EXECUTION_ENVIRONMENT)
    assert CAPABILITY_LOG_TAIL in contract.capabilities
    with_log_tail = _probe_provider()
    with_adapter = RuntimeProviderAdapter(cast("RuntimeProvider", with_log_tail), adapter_identity="probe-provider")
    assert CAPABILITY_LOG_TAIL in with_adapter.manifest().optional_capabilities
    assert CAPABILITY_LOG_TAIL in with_adapter.probe().observed_capabilities
    with_decision = require_execution_environment_binding(
        cast("RuntimeProvider", with_log_tail),
        optional_capabilities=(CAPABILITY_LOG_TAIL,),
    )
    assert not with_decision.capability_deltas

    without_log_tail = _probe_provider(with_log_tail=False)
    without_adapter = RuntimeProviderAdapter(cast("RuntimeProvider", without_log_tail), adapter_identity="probe-provider")
    assert CAPABILITY_LOG_TAIL not in without_adapter.manifest().optional_capabilities
    assert CAPABILITY_LOG_TAIL not in without_adapter.probe().observed_capabilities
    without_decision = require_execution_environment_binding(
        cast("RuntimeProvider", without_log_tail),
        optional_capabilities=(CAPABILITY_LOG_TAIL,),
    )
    assert without_decision.eligible is True
    delta = next(entry for entry in without_decision.capability_deltas if entry.capability == CAPABILITY_LOG_TAIL)
    assert delta.required is False
    assert delta.reason == DELTA_REASON_NOT_DECLARED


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
