"""SNAP-04 dispatch proofs: sandbox route resolution reads the frozen snapshot."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.binding_snapshot import (
    FrozenEnvironmentProfile,
    build_slot_snapshots,
    clear_run_binding_snapshot,
    frozen_environment_profile,
    set_run_binding_snapshot,
)
from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import SandboxDispatchUnboundError, resolve_sandbox_dispatch_route
from farna.core.pipeline_engine import node_runner

_ORG = uuid.uuid4()
_PROFILE_ID = uuid.uuid4()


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
