"""Branch-focused coverage for the frozen conformance manifest and run-scoped recheck.

Covers the frozen-manifest surface lookups (missing/inactive entries, missing or
mismatched profile, sandbox node surface) and the run-scoped snapshot failure
arms of ``check_node_start`` (no session factory, unresolved snapshot, failures
while building the frozen manifest).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot
from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.guardrails.conformance import (
    _frozen_surface_entry,
    build_frozen_manifest,
    check_node_start,
)

_ORG_ID = uuid.uuid4()


def _gr(name: str, action: str, required: list[str] | None = None) -> CheckDefinition:
    config: dict[str, Any] = {"action": action, "interception_point": "input"}
    if required is not None:
        config["required_capabilities"] = required
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        pipeline_id=uuid.uuid4(),
        name=name,
        check_type=CheckType.GUARDRAIL,
        config=config,
        failure_behaviour="block" if action == "block" else "warn",
    )


def _profile(profile_id: uuid.UUID, *, status: str = "active") -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id,
        organisation_id=_ORG_ID,
        name="Profile",
        provider_type="e2b",
        image_ref="python:3.12-slim",
        capabilities_json=["workspace.exec"],
        config_json={},
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=1800,
        visibility="org",
        owner_team_id=None,
        status=status,
    )


def test_frozen_surface_entry_rejects_non_list_and_returns_none() -> None:
    assert _frozen_surface_entry(None, "agent_id", "x") is None
    assert _frozen_surface_entry({"agent_id": "x"}, "agent_id", "x") is None
    entries = [{"agent_id": "other"}, "not-a-dict", {"agent_id": "x"}]
    assert _frozen_surface_entry(entries, "agent_id", "missing") is None
    assert _frozen_surface_entry(entries, "agent_id", "x") == {"agent_id": "x"}


def test_build_frozen_manifest_missing_execution_environment_slot_raises() -> None:
    snapshots = tuple(entry for entry in build_slot_snapshots() if entry.slot != "execution_environment")
    with pytest.raises(ValueError, match="execution_environment slot"):
        build_frozen_manifest(
            snapshots,
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
        )


def test_build_frozen_manifest_inactive_frozen_connector_is_ignored() -> None:
    connector_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        conformance_connectors=(
            {
                "connector_instance_id": str(connector_id),
                "present": True,
                "status": "disabled",
                "connector_type_id": "github",
                "allowed_operations": ["read"],
            },
        ),
    )
    registered = build_frozen_manifest(
        snapshots,
        connector_instance_ids=[connector_id],
        environment_profile_id=None,
        agent_id=None,
    )
    assert not registered


def test_build_frozen_manifest_missing_frozen_profile_contributes_nothing() -> None:
    snapshots = build_slot_snapshots()
    registered = build_frozen_manifest(
        snapshots,
        connector_instance_ids=[],
        environment_profile_id=uuid.uuid4(),
        agent_id=None,
    )
    assert not registered


def test_build_frozen_manifest_mismatched_frozen_profile_contributes_nothing() -> None:
    frozen_id = uuid.uuid4()
    snapshots = build_slot_snapshots(environment_profile=_profile(frozen_id))
    registered = build_frozen_manifest(
        snapshots,
        connector_instance_ids=[],
        environment_profile_id=uuid.uuid4(),
        agent_id=None,
    )
    assert not registered


def test_build_frozen_manifest_node_def_derives_sandbox_surface_with_frozen_profile() -> None:
    profile_id = uuid.uuid4()
    snapshots = build_slot_snapshots(environment_profile=_profile(profile_id))
    node_def = {"id": "n1", "node_type": "sandbox_agent", "egress_policy": "deny_all"}
    registered = build_frozen_manifest(
        snapshots,
        connector_instance_ids=[],
        environment_profile_id=profile_id,
        agent_id=None,
        node_def=node_def,
    )
    assert registered.get("sandbox.egress") is True
    assert registered.get("workspace.exec") is True


def test_build_frozen_manifest_node_def_derives_sandbox_surface_without_profile() -> None:
    snapshots = build_slot_snapshots()
    node_def = {"id": "n1", "node_type": "sandbox_agent", "egress_policy": "deny_all"}
    registered = build_frozen_manifest(
        snapshots,
        connector_instance_ids=[],
        environment_profile_id=None,
        agent_id=None,
        node_def=node_def,
    )
    assert registered.get("sandbox.egress") is True


async def test_check_node_start_run_scoped_without_session_factory_fails_closed() -> None:
    clear_run_binding_snapshot()
    try:
        result = await check_node_start(
            None,
            org_id=_ORG_ID,
            pipeline_id=uuid.uuid4(),
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
            claimed_guardrails=[_gr("g_block", "block", ["workspace.exec"])],
            run_id=uuid.uuid4(),
        )
    finally:
        clear_run_binding_snapshot()
    assert result.blocked is True
    assert result.state == "unknown"
    assert result.review_id == "guardrail_conformance_snapshot_failed"
    assert "requires the run binding snapshot" in result.detail


async def test_check_node_start_run_scoped_unresolved_snapshot_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ensure_none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("farna.binding_snapshot.ensure_run_binding_snapshot", _ensure_none)
    clear_run_binding_snapshot()
    try:
        result = await check_node_start(
            object(),
            org_id=_ORG_ID,
            pipeline_id=uuid.uuid4(),
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
            claimed_guardrails=[_gr("g_block", "block", ["workspace.exec"])],
            run_id=uuid.uuid4(),
        )
    finally:
        clear_run_binding_snapshot()
    assert result.blocked is True
    assert result.state == "unknown"
    assert result.review_id == "guardrail_conformance_snapshot_failed"
    assert "could not load the run binding snapshot" in result.detail


async def test_check_node_start_frozen_manifest_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.guardrails.conformance as conformance

    snapshots = build_slot_snapshots()
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, bool | None]:
        raise RuntimeError("manifest failed")

    monkeypatch.setattr(conformance, "build_frozen_manifest", _boom)
    try:
        result = await check_node_start(
            None,
            org_id=_ORG_ID,
            pipeline_id=uuid.uuid4(),
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
            claimed_guardrails=[_gr("g_block", "block", ["workspace.exec"])],
            run_id=run_id,
        )
    finally:
        clear_run_binding_snapshot()
    assert result.blocked is True
    assert result.state == "unknown"
    assert result.review_id == "guardrail_conformance_snapshot_failed"
    assert "could not resolve the frozen capability manifest" in result.detail


async def test_check_node_start_run_scoped_loads_snapshot_via_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots = build_slot_snapshots()
    run_id = uuid.uuid4()
    ensure = AsyncMock(return_value=snapshots)
    monkeypatch.setattr("farna.binding_snapshot.ensure_run_binding_snapshot", ensure)
    clear_run_binding_snapshot()
    session_factory = object()
    try:
        result = await check_node_start(
            session_factory,
            org_id=_ORG_ID,
            pipeline_id=uuid.uuid4(),
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=None,
            agent_id=None,
            claimed_guardrails=[_gr("g_block", "block", ["workspace.exec"])],
            run_id=run_id,
        )
    finally:
        clear_run_binding_snapshot()
    assert result.blocked is True
    assert result.state == "unknown"
    assert result.review_id == "guardrail_conformance_g_block"
    ensure.assert_awaited_once_with(session_factory, org_id=_ORG_ID, run_id=run_id)


async def test_check_node_start_frozen_snapshot_loads_live_effective_node_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    import farna.core.guardrails.conformance as conformance

    frozen_id = uuid.uuid4()
    live_id = uuid.uuid4()
    snapshots = build_slot_snapshots(environment_profile=_profile(frozen_id))
    run_id = uuid.uuid4()
    set_run_binding_snapshot(snapshots, run_id=run_id)
    live_profile = _profile(live_id)
    seen: list[uuid.UUID] = []

    class _Result:
        def scalar_one_or_none(self) -> Any:
            return live_profile

    class _Session:
        async def execute(self, _stmt: Any) -> _Result:
            return _Result()

    @contextlib.asynccontextmanager
    async def _background(*_args: Any, **_kwargs: Any) -> Any:
        yield _Session()

    monkeypatch.setattr(conformance, "background_session", _background)
    original_build = conformance.build_frozen_manifest

    def _capture(*args: Any, **kwargs: Any) -> dict[str, bool | None]:
        seen.append(kwargs["effective_profile"].id)  # type: ignore[union-attr]
        return original_build(*args, **kwargs)

    monkeypatch.setattr(conformance, "build_frozen_manifest", _capture)
    try:
        result = await check_node_start(
            object(),
            org_id=_ORG_ID,
            pipeline_id=uuid.uuid4(),
            node_id="n1",
            connector_instance_ids=[],
            environment_profile_id=live_id,
            agent_id=None,
            claimed_guardrails=[_gr("g_block", "block", ["workspace.exec"])],
            run_id=run_id,
        )
    finally:
        clear_run_binding_snapshot()
    assert seen == [live_id]
    assert result.blocked is False
