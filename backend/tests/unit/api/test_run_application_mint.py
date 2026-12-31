"""Unit tests for the run-creation composition-root mint gate (ARCH-04)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, status

from farna.api.services import run_application as run_application_module
from farna.composition_root.binding_validation import validate_snapshot_installation_bindings
from farna.composition_root.selection import (
    DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER,
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.floor_components import FloorComponent, FloorComponentAbsentError
from farna.ports import (
    BindingDecision,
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

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        return []

    async def get_info(self, provider_ref: str, path: str) -> Any:
        return SimpleNamespace(path=path, size=0, is_dir=False)


def _hub_with(provider_type: str, provider: Any) -> RuntimeProviderHub:
    hub = RuntimeProviderHub()
    hub.register(provider_type, cast("RuntimeProvider", provider))
    return hub


async def test_mint_run_installation_bindings_rejects_a_snapshot_with_an_invalid_bound_profile_id() -> None:
    session = AsyncMock()
    snapshot = SimpleNamespace(environment_profile_id="not-a-uuid")
    with pytest.raises(UnboundSlotError) as exc_info:
        await validate_snapshot_installation_bindings(session, snapshot)

    error = exc_info.value
    assert error.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.cause is not None


async def test_mint_run_installation_bindings_resolves_the_default_e2b_route_for_a_profile_less_snapshot() -> None:
    hub = _hub_with(DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER, _BareProvider())
    snapshot = SimpleNamespace(environment_profile_id=None)

    decision = await validate_snapshot_installation_bindings(AsyncMock(), snapshot, hub=hub)

    assert decision.eligible is True
    assert decision.refusal_code is None


async def test_mint_run_installation_bindings_rejects_a_profile_less_snapshot_without_a_default_provider() -> None:
    hub = _hub_with("local", _BareProvider())
    snapshot = SimpleNamespace(environment_profile_id=None)
    with pytest.raises(UnboundSlotError) as exc_info:
        await validate_snapshot_installation_bindings(AsyncMock(), snapshot, hub=hub)

    error = exc_info.value
    assert error.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.cause is not None
    assert DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER in error.cause


async def test_mint_run_installation_bindings_rejects_a_missing_bound_profile() -> None:
    profile_id = uuid.uuid4()
    snapshot = SimpleNamespace(environment_profile_id=profile_id)
    with (
        patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=None)),
        pytest.raises(UnboundSlotError) as exc_info,
    ):
        await validate_snapshot_installation_bindings(AsyncMock(), snapshot)

    error = exc_info.value
    assert error.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert error.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert error.cause is not None
    assert str(profile_id) in error.cause


async def test_mint_run_installation_bindings_selects_and_assembles_a_bound_profile() -> None:
    profile_id = uuid.uuid4()
    profile = SimpleNamespace(id=profile_id)
    decision = MagicMock()
    snapshot = SimpleNamespace(environment_profile_id=profile_id)
    with (
        patch("farna.db.crud.environment_profile.get_environment_profile", AsyncMock(return_value=profile)),
        patch("farna.composition_root.binding_validation.validate_installation_bindings", return_value=decision) as validate,
    ):
        result = await validate_snapshot_installation_bindings(AsyncMock(), snapshot)

    assert result is decision
    validate.assert_called_once_with(profile, hub=None)


async def test_manual_run_maps_an_unbound_slot_at_create_run_to_409() -> None:
    profile_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": [], "edges": []})
    pipeline = SimpleNamespace(id=pipeline_id, owner_team_id=None)
    principal = SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4())
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider")
    with (
        patch.object(run_application_module, "get_pipeline", AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "create_snapshot_from_live_graph", AsyncMock(return_value=snapshot)),
        patch.object(run_application_module, "_validate_run_input_basics", AsyncMock()),
        patch.object(run_application_module, "_enforce_trigger_rate_limit", AsyncMock(return_value=None)),
        patch.object(run_application_module, "enforce_principal_team_scope"),
        patch.object(run_application_module, "create_run", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module.create_manual_run(
            AsyncMock(),
            principal,
            run_application_module.ManualRunCommand(pipeline_id=pipeline_id, input_payload={}),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == str(error)
    assert profile_id is not None


async def test_manual_run_maps_floor_component_absence_at_create_run_to_409() -> None:
    pipeline_id = uuid.uuid4()
    snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": [], "edges": []})
    pipeline = SimpleNamespace(id=pipeline_id, owner_team_id=None)
    principal = SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4())
    error = FloorComponentAbsentError(FloorComponent.POLICY_DECISION_POINT)
    with (
        patch.object(run_application_module, "get_pipeline", AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "create_snapshot_from_live_graph", AsyncMock(return_value=snapshot)),
        patch.object(run_application_module, "_validate_run_input_basics", AsyncMock()),
        patch.object(run_application_module, "_enforce_trigger_rate_limit", AsyncMock(return_value=None)),
        patch.object(run_application_module, "enforce_principal_team_scope"),
        patch.object(run_application_module, "create_run", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module.create_manual_run(
            AsyncMock(),
            principal,
            run_application_module.ManualRunCommand(pipeline_id=pipeline_id, input_payload={}),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == str(error)
    assert error.error_code in exc_info.value.detail


async def test_rerun_maps_a_binding_refusal_at_create_run_to_409() -> None:
    decision = BindingDecision(
        port="execution_environment",
        eligible=False,
        refusal_code="missing_required_capability",
        missing_required=("workspace.exec",),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    error = BindingRefusedError(decision, adapter_identity="test-adapter")
    pipeline_id = uuid.uuid4()
    snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": [], "edges": []})
    source_run = SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        snapshot_id=snapshot.id,
        status="complete",
        input_payload={},
    )
    pipeline = SimpleNamespace(id=pipeline_id, owner_team_id=None)
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=snapshot)))
    principal = SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4())
    with (
        patch.object(run_application_module, "get_pipeline", AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "_require_rerun_team_gate", AsyncMock()),
        patch.object(run_application_module, "_validate_run_input_basics", AsyncMock()),
        patch.object(run_application_module, "create_run", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module.create_rerun_run(session, principal, source_run)

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == ("This execution environment binding (port 'execution_environment', adapter 'test-adapter') does not provide required capabilities: workspace.exec.")
    assert "test-adapter" in exc_info.value.detail
    assert "execution_environment" in exc_info.value.detail
    assert "workspace.exec" in exc_info.value.detail


async def test_rerun_maps_floor_component_absence_at_create_run_to_409() -> None:
    pipeline_id = uuid.uuid4()
    snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": [], "edges": []})
    source_run = SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        snapshot_id=snapshot.id,
        status="complete",
        input_payload={},
    )
    pipeline = SimpleNamespace(id=pipeline_id, owner_team_id=None)
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=snapshot)))
    principal = SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4())
    error = FloorComponentAbsentError(FloorComponent.POLICY_ENFORCEMENT_POINT)
    with (
        patch.object(run_application_module, "get_pipeline", AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "_require_rerun_team_gate", AsyncMock()),
        patch.object(run_application_module, "_validate_run_input_basics", AsyncMock()),
        patch.object(run_application_module, "create_run", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module.create_rerun_run(session, principal, source_run)

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == str(error)
    assert error.error_code in exc_info.value.detail


async def test_manual_run_maps_environment_profile_binding_error_to_422() -> None:
    from farna.core.environment_profile_pinning import EnvironmentProfileBindingError

    pipeline_id = uuid.uuid4()
    pipeline = SimpleNamespace(id=pipeline_id, owner_team_id=None)
    principal = SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4())
    error = EnvironmentProfileBindingError("missing environment profile", error_code="node_environment_profile_invalid")
    create_run = AsyncMock()
    with (
        patch.object(run_application_module, "get_pipeline", AsyncMock(return_value=pipeline)),
        patch.object(run_application_module, "create_snapshot_from_live_graph", AsyncMock(side_effect=error)),
        patch.object(run_application_module, "create_run", create_run),
        pytest.raises(HTTPException) as exc_info,
    ):
        await run_application_module.create_manual_run(
            AsyncMock(),
            principal,
            run_application_module.ManualRunCommand(pipeline_id=pipeline_id, input_payload={}),
        )
    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "node_environment_profile_invalid" in exc_info.value.detail
    create_run.assert_not_awaited()
