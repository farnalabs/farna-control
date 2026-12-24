"""Branch coverage for sandbox dispatch route snapshot resolution and
provider-ID resolution from a frozen binding snapshot.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from farna.binding_snapshot import (
    FrozenEnvironmentProfile,
    build_slot_snapshots,
    clear_run_binding_snapshot,
    get_run_binding_snapshot,
    get_run_binding_snapshot_run_id,
    set_run_binding_snapshot,
)
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.sandbox_agent.provisioning import _provider_id_from_binding_snapshot
from farna.core.runtime_provider.hub import RuntimeProviderHub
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


def _snapshots() -> tuple[Any, ...]:
    return build_slot_snapshots(environment_profile=_frozen_profile())


def _ctx(*, run_id: uuid.UUID) -> None:
    node_runner.set_conformance_ctx(None, _ORG, _PROFILE_ID, uuid.uuid4(), [], False, run_id)


async def test_dispatch_route_stale_active_snapshot_without_session_factory_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_e2b_provider(monkeypatch)
    stale = _snapshots()
    active_run_id = uuid.uuid4()
    ctx_run_id = uuid.uuid4()
    set_run_binding_snapshot(stale, run_id=active_run_id)
    _ctx(run_id=ctx_run_id)
    try:
        with pytest.raises(SandboxDispatchUnboundError, match="could not be resolved for this run"):
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, None)
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)


async def test_dispatch_route_loads_and_caches_run_snapshot_when_no_active_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_e2b_provider(monkeypatch)

    async def _live_loader(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live environment profile must not be loaded for a run with a frozen snapshot")

    monkeypatch.setattr(runner_dispatch, "load_environment_profile", _live_loader)
    snapshots = _snapshots()
    run_id = uuid.uuid4()
    ensure = AsyncMock(return_value=snapshots)
    monkeypatch.setattr("farna.binding_snapshot.ensure_run_binding_snapshot", ensure)
    clear_run_binding_snapshot()
    _ctx(run_id=run_id)
    session_factory = object()
    try:
        route = await node_runner._resolve_sandbox_dispatch_route_for_run(
            {"_org_id": str(_ORG)},
            session_factory,
        )
        assert get_run_binding_snapshot() is snapshots
        assert get_run_binding_snapshot_run_id() == run_id
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)
    assert route.provider_type == "e2b"
    ensure.assert_awaited_once_with(session_factory, org_id=_ORG, run_id=run_id)


async def test_dispatch_route_ensure_snapshot_returns_none_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_e2b_provider(monkeypatch)
    ensure = AsyncMock(return_value=None)
    monkeypatch.setattr("farna.binding_snapshot.ensure_run_binding_snapshot", ensure)
    clear_run_binding_snapshot()
    _ctx(run_id=uuid.uuid4())
    try:
        with pytest.raises(SandboxDispatchUnboundError, match="could not be loaded or minted"):
            await node_runner._resolve_sandbox_dispatch_route_for_run({"_org_id": str(_ORG)}, object())
    finally:
        clear_run_binding_snapshot()
        node_runner._conformance_ctx_cv.set(None)


def test_provider_from_snapshot_non_dict_node_def_and_no_agent_returns_none() -> None:
    snapshots = build_slot_snapshots()
    assert _provider_id_from_binding_snapshot(snapshots, node_def=None, agent_id=None) is None
    assert _provider_id_from_binding_snapshot(snapshots, node_def="not-a-dict", agent_id=None) is None


def test_provider_from_snapshot_agent_entries_not_a_list_returns_none() -> None:
    agent_id = uuid.uuid4()
    snapshots = (
        SimpleNamespace(
            slot="execution_environment",
            binding_config={"environment_profile": None, "conformance_agents": "not-a-list"},
        ),
        SimpleNamespace(
            slot="model_endpoint",
            binding_config={"model_backends": [{"model_backend_id": "mb-1", "provider": "openai"}]},
        ),
    )
    result = _provider_id_from_binding_snapshot(snapshots, node_def={}, agent_id=agent_id)
    assert result is None


def test_provider_from_snapshot_ignores_malformed_and_blank_agent_entries() -> None:
    agent_id = uuid.uuid4()
    other_agent = uuid.uuid4()
    snapshots = (
        SimpleNamespace(
            slot="execution_environment",
            binding_config={
                "environment_profile": None,
                "conformance_agents": [
                    "not-a-dict",
                    {"agent_id": str(other_agent), "model_backend_id": "other-backend"},
                    {"agent_id": str(agent_id), "model_backend_id": "   "},
                    {"agent_id": str(agent_id), "model_backend_id": "blank-provider-backend"},
                ],
            },
        ),
        SimpleNamespace(
            slot="model_endpoint",
            binding_config={
                "model_backends": [
                    {"model_backend_id": "other-backend", "provider": "Other"},
                    {"model_backend_id": "blank-provider-backend", "provider": "   "},
                ]
            },
        ),
    )
    result = _provider_id_from_binding_snapshot(snapshots, node_def={}, agent_id=agent_id)
    assert result is None
