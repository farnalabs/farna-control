"""Unit tests for composition-root binding assembly and mint refusal (ARCH-04)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from farna.composition_root import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    InstallationBindingSelection,
    mint_installation_bindings,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.ports import (
    REFUSAL_PROBE_FAILED,
    SLOT_EXECUTION_ENVIRONMENT,
    UNBOUND_SLOT_ERROR_CODE,
    BindingRefusedError,
    UnboundSlotError,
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


def test_mint_assembles_bound_execution_environment_slot() -> None:
    selection = InstallationBindingSelection(execution_environment=cast("RuntimeProvider", _BareProvider()))
    bindings = mint_installation_bindings(selection)
    assert bindings.execution_environment.adapter_identity == "bare-test-provider"
    assert bindings.execution_environment_decision.eligible is True
    assert bindings.execution_environment_decision.refusal_code is None


@pytest.mark.parametrize(
    "selection",
    [None, InstallationBindingSelection(), InstallationBindingSelection(execution_environment=None)],
)
def test_mint_rejects_unbound_required_slot_naming_slot_and_requirement(
    selection: InstallationBindingSelection | None,
) -> None:
    with pytest.raises(UnboundSlotError) as exc_info:
        mint_installation_bindings(selection)
    error = exc_info.value
    assert error.slot == SLOT_EXECUTION_ENVIRONMENT
    assert error.code == UNBOUND_SLOT_ERROR_CODE
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.slot in str(error)
    assert error.requirement in str(error)


def test_mint_rejects_bound_slot_that_fails_the_capability_decision() -> None:
    selection = InstallationBindingSelection(execution_environment=cast("RuntimeProvider", _NoCapabilityProvider()))
    with pytest.raises(BindingRefusedError) as exc_info:
        mint_installation_bindings(selection)
    assert exc_info.value.code == REFUSAL_PROBE_FAILED


def test_required_installation_slots_name_the_execution_environment_requirement() -> None:
    assert REQUIRED_INSTALLATION_SLOTS == (EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,)
    assert EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot == SLOT_EXECUTION_ENVIRONMENT
    for capability in SANDBOX_TEST_REQUIRED_CAPABILITIES:
        assert capability in EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
