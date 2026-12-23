"""SNAP-04 dispatch proofs: sandbox route resolution reads the frozen snapshot."""

from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from farna.binding_snapshot import (
    FrozenEnvironmentProfile,
    build_slot_snapshots,
    clear_run_binding_snapshot,
    frozen_environment_profile,
    get_run_binding_snapshot,
    get_run_binding_snapshot_run_id,
    set_run_binding_snapshot,
)
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import (
    SandboxCapabilityRefusedError,
    SandboxDispatchUnboundError,
    resolve_sandbox_dispatch_route,
)
from farna.core.pipeline_engine import node_runner
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
from farna.ports import REFUSAL_PORT_MISMATCH, REFUSAL_PROBE_FAILED, BindingDecision
from farna.ports.execution_environment import CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_TEARDOWN
from tests.unit.pipeline_engine.conftest import FakeDispatchProvider

_ORG = uuid.uuid4()
_PROFILE_ID = uuid.uuid4()


def _install_e2b_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = RuntimeProviderHub()
    hub.register("e2b", FakeDispatchProvider())
    monkeypatch.setattr(runner_dispatch, "build_hub", lambda **_kwargs: hub)


def _frozen_profile() -> FrozenEnvironmentProfile:
    profile = SimpleNamespace(
        id=_PROFILE_ID,
        organisation_id=_ORG,
        name="Frozen Profile",
        provider_type="e2b",
        image_ref="python:3.12-slim",
        capabilities_json=[],
        config_json={"timeout_seconds": 900},
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=1800,
        visibility="org",
        owner_team_id=None,
        status="active",
    )
    return FrozenEnvironmentProfile.from_profile(profile)


def _snapshots(profile: Any | None = None) -> tuple[Any, ...]:
    return build_slot_snapshots(environment_profile=profile or _frozen_profile())


@pytest.mark.asyncio
async def test_resolve_route_uses_frozen_profile_without_loading_live_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_e2b_provider(monkeypatch)

    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live environment profile must not be loaded when a frozen profile is supplied")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    route = await resolve_sandbox_dispatch_route(
        None,
        str(_ORG),
        str(_PROFILE_ID),
        frozen_profile=_frozen_profile(),
    )
    assert route.provider_type == "e2b"
    assert route.profile is not None
    assert route.profile.id == _PROFILE_ID
    assert route.profile.provider_type == "e2b"


@pytest.mark.asyncio
async def test_production_seam_resolves_route_from_run_binding_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_e2b_provider(monkeypatch)

    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live environment profile must not be loaded for a run with a frozen snapshot")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    snapshots = _snapshots()
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        node_runner.set_conformance_ctx(
            None,
            _ORG,
            _PROFILE_ID,
            uuid.uuid4(),
            [],
            False,
            run_id,
        )
        route = await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)
    assert route.provider_type == "e2b"
    assert route.profile is not None
    assert route.profile.provider_type == "e2b"


@pytest.mark.asyncio
async def test_resumed_snapshot_with_changed_live_profile_keeps_frozen_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_e2b_provider(monkeypatch)

    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live environment profile must not be loaded after pause/resume")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    snapshots = _snapshots()
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        slot = next(entry for entry in snapshots if entry.slot == "execution_environment")
        route = await resolve_sandbox_dispatch_route(
            None,
            str(_ORG),
            str(uuid.uuid4()),
            frozen_profile=frozen_environment_profile(slot),
        )
    finally:
        clear_run_binding_snapshot()
    assert route.provider_type == "e2b"


@pytest.mark.asyncio
async def test_snapshot_missing_required_capability_fails_before_dispatch_with_named_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = _snapshots()
    degraded = tuple(
        replace(
            entry,
            resolved_capabilities=tuple(capability for capability in entry.resolved_capabilities if capability != CAPABILITY_WORKSPACE_EXEC),
        )
        if entry.slot == "execution_environment"
        else entry
        for entry in snapshots
    )
    dispatcher = AsyncMock(side_effect=AssertionError("dispatch must not resolve a route after a capability refusal"))
    monkeypatch.setattr(runner_dispatch, "resolve_sandbox_dispatch_route", dispatcher)

    def _unexpected_hub(**_kwargs: Any) -> Any:
        raise AssertionError("no runtime provider hub may be built for a capability-refused dispatch")

    monkeypatch.setattr(runner_dispatch, "build_hub", _unexpected_hub)
    run_id = uuid.uuid4()
    set_run_binding_snapshot(degraded, run_id=run_id)
    node_runner.set_conformance_ctx(None, _ORG, _PROFILE_ID, uuid.uuid4(), [], False, run_id)
    try:
        with pytest.raises(SandboxCapabilityRefusedError) as exc_info:
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)
    error = exc_info.value
    assert isinstance(error, SandboxDispatchUnboundError)
    assert error.code == "missing_required_capability"
    assert error.port == "execution_environment"
    assert error.adapter_identity == "e2b"
    assert CAPABILITY_WORKSPACE_EXEC in error.missing_capabilities
    assert CAPABILITY_WORKSPACE_EXEC in str(error)
    assert "e2b" in str(error)
    dispatcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_route_refuses_provider_missing_required_capability_with_named_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = RuntimeProviderHub()

    class _MissingTeardownProvider:
        provider_id = "missing-teardown-provider"
        create_workspace = AsyncMock(return_value="ref")
        exec_command = AsyncMock(return_value=None)
        read_file = AsyncMock(return_value=b"")
        write_file = AsyncMock(return_value=None)
        list_files = AsyncMock(return_value=[])
        get_info = AsyncMock(return_value=SimpleNamespace(path="p", size=0, is_dir=False))
        close = AsyncMock()

    provider = _MissingTeardownProvider()
    hub.register("e2b", provider)
    monkeypatch.setattr(runner_dispatch, "build_hub", lambda **_kwargs: hub)
    with pytest.raises(SandboxCapabilityRefusedError) as exc_info:
        await resolve_sandbox_dispatch_route(
            None,
            str(_ORG),
            str(_PROFILE_ID),
            frozen_profile=_frozen_profile(),
        )
    error = exc_info.value
    assert isinstance(error, SandboxDispatchUnboundError)
    assert error.code == "missing_required_capability"
    assert error.port == "execution_environment"
    assert error.adapter_identity == "missing-teardown-provider"
    assert CAPABILITY_WORKSPACE_TEARDOWN in error.missing_capabilities
    assert CAPABILITY_WORKSPACE_TEARDOWN in str(error)
    assert "missing-teardown-provider" in str(error)
    provider.create_workspace.assert_not_awaited()
    provider.close.assert_awaited_once()
    assert hub.get("e2b") is provider


@pytest.mark.asyncio
async def test_profile_less_snapshot_pins_default_provider_and_keeps_legacy_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live profile must not be loaded for a profile-less frozen snapshot")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    snapshots = build_slot_snapshots()
    execution_slot = next(entry for entry in snapshots if entry.slot == "execution_environment")
    assert execution_slot.adapter_identifier == "e2b"
    assert set(execution_slot.resolved_capabilities) >= EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    node_runner.set_conformance_ctx(None, _ORG, _PROFILE_ID, uuid.uuid4(), [], False, run_id)
    try:
        route = await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)
    assert route.provider_type == "none"
    assert route.profile is None


@pytest.mark.asyncio
async def test_profile_less_snapshot_missing_required_capability_fails_before_dispatch_with_named_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = tuple(
        replace(
            entry,
            resolved_capabilities=tuple(capability for capability in entry.resolved_capabilities if capability != CAPABILITY_WORKSPACE_EXEC),
        )
        if entry.slot == "execution_environment"
        else entry
        for entry in build_slot_snapshots()
    )
    dispatcher = AsyncMock(side_effect=AssertionError("dispatch must not resolve a route after a capability refusal"))
    monkeypatch.setattr(runner_dispatch, "resolve_sandbox_dispatch_route", dispatcher)

    def _unexpected_hub(**_kwargs: Any) -> Any:
        raise AssertionError("no runtime provider hub may be built for a capability-refused dispatch")

    monkeypatch.setattr(runner_dispatch, "build_hub", _unexpected_hub)
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    node_runner.set_conformance_ctx(None, _ORG, _PROFILE_ID, uuid.uuid4(), [], False, run_id)
    try:
        with pytest.raises(SandboxCapabilityRefusedError) as exc_info:
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)
    error = exc_info.value
    assert error.code == "missing_required_capability"
    assert error.port == "execution_environment"
    assert error.adapter_identity == "e2b"
    assert CAPABILITY_WORKSPACE_EXEC in error.missing_capabilities
    dispatcher.assert_not_awaited()


def test_dispatch_capability_refusal_without_missing_capabilities_names_refusal_code() -> None:
    decision = BindingDecision(
        port="execution_environment",
        eligible=False,
        refusal_code=REFUSAL_PORT_MISMATCH,
        missing_required=(),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    error = runner_dispatch._dispatch_capability_refusal(decision, adapter_identity="probe-adapter")
    assert isinstance(error, SandboxDispatchUnboundError)
    assert not isinstance(error, SandboxCapabilityRefusedError)
    assert REFUSAL_PORT_MISMATCH in str(error)
    assert "probe-adapter" in str(error)
    assert "execution_environment" in str(error)

    probe_failed = BindingDecision(
        port="execution_environment",
        eligible=False,
        refusal_code=REFUSAL_PROBE_FAILED,
        missing_required=(CAPABILITY_WORKSPACE_EXEC,),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    probe_error = runner_dispatch._dispatch_capability_refusal(probe_failed, adapter_identity="probe-adapter")
    assert isinstance(probe_error, SandboxDispatchUnboundError)
    assert not isinstance(probe_error, SandboxCapabilityRefusedError)
    assert REFUSAL_PROBE_FAILED in str(probe_error)
    assert CAPABILITY_WORKSPACE_EXEC in str(probe_error)


@pytest.mark.asyncio
async def test_snapshot_missing_execution_environment_slot_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live profile must not be used when the snapshot is incomplete")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    snapshots = tuple(entry for entry in _snapshots() if entry.slot != "execution_environment")
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        with pytest.raises(SandboxDispatchUnboundError, match="execution_environment slot"):
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()


@pytest.mark.asyncio
async def test_binding_snapshot_context_is_task_local() -> None:
    import asyncio

    snapshots_a = _snapshots()
    snapshots_b = _snapshots()
    ready_a = asyncio.Event()
    ready_b = asyncio.Event()

    async def _worker(snapshots: tuple[Any, ...], run_id: uuid.UUID, own: asyncio.Event, other: asyncio.Event) -> tuple[Any, ...] | None:
        set_run_binding_snapshot(snapshots, run_id=run_id)
        own.set()
        await other.wait()
        await asyncio.sleep(0)
        observed = get_run_binding_snapshot()
        clear_run_binding_snapshot()
        assert get_run_binding_snapshot() is None
        return observed

    run_a = uuid.uuid4()
    run_b = uuid.uuid4()
    task_a = asyncio.create_task(_worker(snapshots_a, run_a, ready_a, ready_b))
    task_b = asyncio.create_task(_worker(snapshots_b, run_b, ready_b, ready_a))
    await ready_a.wait()
    await ready_b.wait()
    assert await task_a is snapshots_a
    assert await task_b is snapshots_b
    assert get_run_binding_snapshot() is None
    assert get_run_binding_snapshot_run_id() is None


@pytest.mark.asyncio
async def test_run_scoped_dispatch_fails_closed_when_snapshot_cannot_be_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live profile must not be used when a run-scoped snapshot cannot be resolved")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    clear_run_binding_snapshot()
    node_runner.set_conformance_ctx(None, _ORG, _PROFILE_ID, uuid.uuid4(), [], False, uuid.uuid4())
    try:
        with pytest.raises(SandboxDispatchUnboundError, match="refusing live dispatch"):
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": "not-a-uuid"}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)


@pytest.mark.asyncio
async def test_connector_scope_grants_use_frozen_snapshot_agents() -> None:
    from farna.core.pipeline_engine.executor_parts.hubs import HubsMixin

    github_agent = uuid.uuid4()
    gated_agent = uuid.uuid4()
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [], "edges": []},
        conformance_agents=(
            {
                "agent_id": str(github_agent),
                "present": True,
                "connector_type_refs": [{"connector_type": "github", "capabilities": []}],
                "registry_gated": False,
            },
            {
                "agent_id": str(gated_agent),
                "present": True,
                "connector_type_refs": ["linear"],
                "registry_gated": True,
            },
        ),
    )
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        grants, gated = await HubsMixin()._load_connector_scope_grants(None, _ORG, [github_agent, gated_agent])
    finally:
        clear_run_binding_snapshot()
    assert grants == {str(github_agent): {"github"}}
    assert gated == {str(gated_agent)}
