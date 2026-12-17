"""Unit tests for composition-root binding selection, assembly and mint refusal (ARCH-04)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.composition_root.execution_environment import SANDBOX_TEST_REQUIRED_CAPABILITIES
from farna.composition_root.installation import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    mint_installation_bindings,
)
from farna.composition_root.selection import (
    is_runtime_provider_registered,
    select_execution_environment_provider,
    select_registered_execution_environment_provider,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.ports import (
    REFUSAL_PROBE_FAILED,
    SLOT_EXECUTION_ENVIRONMENT,
    UNBOUND_SLOT_ERROR_CODE,
    BindingRefusedError,
    UnboundSlotError,
)
from farna.ports.execution_environment import (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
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


class _NoCapabilityProvider:
    provider_id = "empty-provider"


def _hub_with(provider_type: str, provider: Any) -> RuntimeProviderHub:
    hub = RuntimeProviderHub()
    hub.register(provider_type, cast("RuntimeProvider", provider))
    return hub


def test_mint_assembles_bound_execution_environment_slot() -> None:
    hub = _hub_with("bare-test-provider", _BareProvider())
    profile = SimpleNamespace(provider_type="bare-test-provider")
    bindings = mint_installation_bindings(profile, hub=hub)
    assert bindings.execution_environment.adapter_identity == "bare-test-provider"
    assert bindings.execution_environment_decision.eligible is True
    assert bindings.execution_environment_decision.refusal_code is None


def test_mint_builds_a_fresh_hub_when_none_is_supplied(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.runtime_provider import ProviderNotConfiguredError

    hub = _hub_with("bare-test-provider", _BareProvider())
    calls: list[int] = []

    def _build_hub(max_local_concurrency: int = 2) -> RuntimeProviderHub:
        calls.append(max_local_concurrency)
        return hub

    monkeypatch.setattr("farna.core.runtime_provider.build_hub", _build_hub)
    bindings = mint_installation_bindings(SimpleNamespace(provider_type="bare-test-provider"))
    assert bindings.execution_environment.adapter_identity == "bare-test-provider"
    assert calls == [2]
    assert select_execution_environment_provider(
        SimpleNamespace(provider_type="bare-test-provider"),
        hub=hub,
        unbound_error_types=(ProviderNotConfiguredError,),
    ) is hub.get("bare-test-provider")


def test_mint_rejects_missing_profile_selection_naming_slot_and_requirement() -> None:
    with pytest.raises(UnboundSlotError) as exc_info:
        mint_installation_bindings(None, hub=RuntimeProviderHub())
    error = exc_info.value
    assert error.slot == SLOT_EXECUTION_ENVIRONMENT
    assert error.code == UNBOUND_SLOT_ERROR_CODE
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.slot in str(error)
    assert error.requirement in str(error)


@pytest.mark.parametrize("provider_type", ["e2b", "kubernetes", "unregistered-provider"])
def test_mint_rejects_unbound_required_slot_from_real_hub_naming_slot_and_requirement(
    provider_type: str,
) -> None:
    profile = SimpleNamespace(provider_type=provider_type)
    with pytest.raises(UnboundSlotError) as exc_info:
        mint_installation_bindings(profile, hub=RuntimeProviderHub())
    error = exc_info.value
    assert error.slot == SLOT_EXECUTION_ENVIRONMENT
    assert error.code == UNBOUND_SLOT_ERROR_CODE
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.slot in str(error)
    assert error.requirement in str(error)
    assert error.cause is not None
    assert "No runtime provider registered" in error.cause or "Unknown provider_type" in error.cause


def test_mint_rejects_bound_slot_that_fails_the_capability_decision() -> None:
    hub = _hub_with("empty-provider", _NoCapabilityProvider())
    profile = SimpleNamespace(provider_type="empty-provider")
    with pytest.raises(BindingRefusedError) as exc_info:
        mint_installation_bindings(profile, hub=hub)
    assert exc_info.value.code == REFUSAL_PROBE_FAILED


def test_select_registered_execution_environment_provider_reads_the_hub_registry() -> None:
    provider = _BareProvider()
    hub = _hub_with("bare-test-provider", provider)
    assert select_registered_execution_environment_provider(hub, "bare-test-provider") is provider
    assert select_registered_execution_environment_provider(hub, "missing") is None
    assert is_runtime_provider_registered(hub, "bare-test-provider") is True
    assert is_runtime_provider_registered(hub, "missing") is False


def test_unbound_slot_error_without_a_cause_omits_the_cause_clause() -> None:
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT)
    assert error.cause is None
    assert "Cause:" not in str(error)
    assert error.slot in str(error)


def test_required_installation_slots_name_the_execution_environment_requirement() -> None:
    assert REQUIRED_INSTALLATION_SLOTS == (EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,)
    assert EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot == SLOT_EXECUTION_ENVIRONMENT
    actual_capabilities = SANDBOX_TEST_REQUIRED_CAPABILITIES
    assert actual_capabilities == frozenset(
        {CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_TEARDOWN},
    )
    for capability in SANDBOX_TEST_REQUIRED_CAPABILITIES:
        assert capability in EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement


def test_adapter_free_validation_accepts_a_bound_runnable_provider() -> None:
    from farna.composition_root.binding_validation import validate_installation_bindings

    hub = _hub_with("local", _BareProvider())
    decision = validate_installation_bindings(SimpleNamespace(provider_type="local"), hub=hub)
    assert decision.eligible is True
    assert decision.refusal_code is None


def test_adapter_free_validation_rejects_a_profile_less_installation() -> None:
    from farna.composition_root.binding_validation import validate_installation_bindings

    with pytest.raises(UnboundSlotError) as exc_info:
        validate_installation_bindings(None, hub=RuntimeProviderHub())
    error = exc_info.value
    assert error.slot == SLOT_EXECUTION_ENVIRONMENT
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.cause == "no execution-environment binding profile is selected"


def test_adapter_free_validation_rejects_an_ineligible_bound_provider() -> None:
    from farna.composition_root.binding_validation import validate_installation_bindings

    hub = _hub_with("empty-provider", _NoCapabilityProvider())
    with pytest.raises(BindingRefusedError) as exc_info:
        validate_installation_bindings(SimpleNamespace(provider_type="empty-provider"), hub=hub)
    assert exc_info.value.code == REFUSAL_PROBE_FAILED


async def test_snapshot_validation_resolves_the_bound_profile_row() -> None:
    from farna.composition_root.binding_validation import validate_snapshot_installation_bindings

    profile = SimpleNamespace(id=uuid.uuid4(), provider_type="local")
    session = MagicMock()
    hub = _hub_with("local", _BareProvider())
    with patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile)) as load:
        decision = await validate_snapshot_installation_bindings(session, SimpleNamespace(environment_profile_id=profile.id), hub=hub)

    assert decision.eligible is True
    load.assert_awaited_once_with(session, profile.id)
