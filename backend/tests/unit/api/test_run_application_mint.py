"""Unit tests for the run-creation composition-root mint gate (ARCH-04)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, status

from farna.api.services import run_application as run_application_module
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.ports import (
    BindingDecision,
    BindingRefusedError,
    UnboundSlotError,
)


async def test_mint_run_installation_bindings_skips_a_snapshot_without_a_bound_profile() -> None:
    session = AsyncMock()
    assert await run_application_module.mint_run_installation_bindings(session, SimpleNamespace(environment_profile_id=None)) is None
    assert await run_application_module.mint_run_installation_bindings(session, SimpleNamespace(environment_profile_id="not-a-uuid")) is None


async def test_mint_run_installation_bindings_rejects_a_missing_bound_profile() -> None:
    profile_id = uuid.uuid4()
    snapshot = SimpleNamespace(environment_profile_id=profile_id)
    with (
        patch.object(run_application_module, "get_environment_profile", AsyncMock(return_value=None)),
        pytest.raises(UnboundSlotError) as exc_info,
    ):
        await run_application_module.mint_run_installation_bindings(AsyncMock(), snapshot)

    error = exc_info.value
    assert error.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.cause is not None
    assert str(profile_id) in error.cause


async def test_mint_run_installation_bindings_selects_and_assembles_a_bound_profile() -> None:
    profile_id = uuid.uuid4()
    profile = SimpleNamespace(id=profile_id)
    assembled = MagicMock()
    snapshot = SimpleNamespace(environment_profile_id=profile_id)
    with (
        patch.object(run_application_module, "get_environment_profile", AsyncMock(return_value=profile)),
        patch.object(run_application_module, "mint_installation_bindings", return_value=assembled) as mint,
    ):
        result = await run_application_module.mint_run_installation_bindings(AsyncMock(), snapshot)

    assert result is assembled
    mint.assert_called_once_with(profile)


async def test_require_run_mint_bindings_maps_an_unbound_slot_to_409() -> None:
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider")
    with (
        patch.object(run_application_module, "mint_run_installation_bindings", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module._require_run_mint_bindings(AsyncMock(), MagicMock())

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == str(error)


async def test_require_run_mint_bindings_maps_a_binding_refusal_to_409() -> None:
    decision = BindingDecision(
        port="execution_environment",
        eligible=False,
        refusal_code="missing_required_capability",
        missing_required=("workspace.exec",),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    error = BindingRefusedError(decision, adapter_identity="test-adapter")
    with (
        patch.object(run_application_module, "mint_run_installation_bindings", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module._require_run_mint_bindings(AsyncMock(), MagicMock())

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == "This execution environment does not provide required capabilities: workspace.exec."
