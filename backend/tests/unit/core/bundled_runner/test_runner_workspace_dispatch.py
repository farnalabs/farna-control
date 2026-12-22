"""Dispatch-time allowlist enforcement and workspace selection tests (FAR-3546)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.bundled_runner import runner_dispatch
from farna.core.bundled_runner.runner_dispatch import (
    SandboxDispatchUnboundError,
    WorkspaceFolderRefusedError,
    _provision_workspace,
    _resolve_workspace_folder_for_dispatch,
    _workspace_spec_for_dispatch,
)
from farna.core.workspace_allowlist import RUNNER_WORKSPACE_FOLDERS_KEY
from farna.core.workspace_paths import SelectedWorkspaceFolder
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000b1")


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Organisation.__table__]))
    yield eng
    await eng.dispose()


@pytest.fixture
def allowed_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "allowed-folder"
    folder.mkdir()
    return folder


@pytest.fixture
async def maker(engine: AsyncEngine, allowed_folder: Path) -> async_sessionmaker[AsyncSession]:
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    entry = {
        "name": "Allowed project",
        "path": str(allowed_folder),
        "read_only": False,
        "is_default": False,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    async with factory() as session, session.begin():
        session.add(
            Organisation(
                id=_ORG,
                name="Org",
                slug="org-dispatch",
                settings_json={RUNNER_WORKSPACE_FOLDERS_KEY: {str(_ALLOWED_ID): entry}},
            )
        )
    return factory


_ALLOWED_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _profile(config_json: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Runner",
        provider_type="runner_docker",
        config_json=config_json,
        capabilities_json=[],
        image_ref="modulo-runner:opencode@sha256:" + "0" * 64,
        network_policy="outbound",
        persistence_policy="ephemeral",
        organisation_id=_ORG,
    )


class _RecordingAudit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def __call__(self, session_factory: Any, org_uuid: uuid.UUID, *, event_type: str, resource_id: uuid.UUID | None, payload: dict[str, Any]) -> None:
        self.events.append({"session_factory": session_factory, "org_uuid": org_uuid, "event_type": event_type, "resource_id": resource_id, "payload": payload})


async def test_resolve_returns_selected_allowlisted_folder(maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})

    selected = await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=maker, run_id="run-1", node_id="node-1")

    assert isinstance(selected, SelectedWorkspaceFolder)
    assert selected.id == _ALLOWED_ID
    assert selected.name == "Allowed project"
    assert selected.read_only is False
    assert await anyio.Path(selected.path).is_dir()
    assert len(audit.events) == 1
    assert audit.events[0]["event_type"] == "runner_workspace_mounted"
    assert audit.events[0]["resource_id"] == _ALLOWED_ID
    assert audit.events[0]["payload"]["run_id"] == "run-1"
    assert audit.events[0]["payload"]["path"] == selected.path


async def test_no_selection_returns_none_without_db_access(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"memory_mb": 1024})

    selected = await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=None, run_id="run-1", node_id="node-1")

    assert selected is None
    assert not audit.events


async def test_raw_workspace_path_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_path": "/etc"})

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=None, run_id="run-1", node_id="node-1")

    assert excinfo.value.code == "workspace_path_not_allowed"
    assert isinstance(excinfo.value, SandboxDispatchUnboundError)
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_path_not_allowed"


async def test_non_allowlisted_folder_id_is_refused_and_audited(maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    missing_id = uuid.uuid4()
    profile = _profile({"workspace_folder_id": str(missing_id)})

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=maker, run_id="run-2", node_id="node-2")

    assert excinfo.value.code == "workspace_folder_not_allowlisted"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["resource_id"] == missing_id
    assert audit.events[0]["payload"]["run_id"] == "run-2"


@pytest.mark.parametrize("raw_id", [123, "not-a-uuid", "  "])
async def test_invalid_folder_id_is_refused(raw_id: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_folder_id": raw_id})

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=None, run_id="run-3", node_id="node-3")

    assert excinfo.value.code == "workspace_folder_id_invalid"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"


async def test_unusable_allowlisted_folder_is_refused_at_dispatch(
    maker: async_sessionmaker[AsyncSession],
    allowed_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})
    # Delete the allowlisted folder after it was added: dispatch must fail closed.
    await anyio.Path(allowed_folder).rmdir()

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=maker, run_id="run-4", node_id="node-4")

    assert excinfo.value.code == "workspace_folder_unavailable"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_folder_unavailable"


def test_workspace_spec_carries_selected_host_folder() -> None:
    selected = SelectedWorkspaceFolder(id=_ALLOWED_ID, name="Allowed project", path="/srv/workspace", read_only=True)
    spec = _workspace_spec_for_dispatch(
        _profile({}),
        org_id=_ORG,
        run_id="run-1",
        node_id="node-1",
        run_uuid=uuid.uuid4(),
        workspace_folder=selected,
    )
    assert spec.host_workspace_path == "/srv/workspace"
    assert spec.host_workspace_read_only is True


def test_workspace_spec_defaults_to_no_host_workspace() -> None:
    spec = _workspace_spec_for_dispatch(
        _profile({}),
        org_id=_ORG,
        run_id="run-1",
        node_id="node-1",
        run_uuid=uuid.uuid4(),
    )
    assert not spec.host_workspace_path
    assert spec.host_workspace_read_only is False


class _CapturingProvider:
    def __init__(self) -> None:
        self.created: list[Any] = []

    async def create_workspace(self, spec: Any) -> str:
        self.created.append(spec)
        return "provider-ref"


async def test_provision_workspace_passes_selected_folder_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = SelectedWorkspaceFolder(id=_ALLOWED_ID, name="Allowed project", path="/srv/workspace", read_only=False)
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=selected))
    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", AsyncMock())

    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value="attempt-1"))
    monkeypatch.setattr(node_runner, "_sandbox_store_dispatch_marker_sandbox", AsyncMock(return_value=None))
    monkeypatch.setattr(node_runner, "_emit_script_span_event", lambda *a, **k: None)

    provider = _CapturingProvider()
    profile = _profile({})
    request = runner_dispatch._ProvisionRequest(
        state={},
        org_id=str(_ORG),
        run_id="run-1",
        node_id="node-1",
        route=SimpleNamespace(provider_type="runner_docker", profile=profile, provider=provider),
        org_uuid=_ORG,
        run_uuid=uuid.uuid4(),
        sandbox_mode="script",
        context_files={},
        input_json="{}",
        raw_input={},
        rendered_prompt="prompt",
    )

    result = await _provision_workspace(None, request)

    assert result.provider_ref == "provider-ref"
    assert len(provider.created) == 1
    spec = provider.created[0]
    assert spec.host_workspace_path == "/srv/workspace"
    assert spec.host_workspace_read_only is False


async def test_provision_workspace_fails_closed_before_provider_on_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = WorkspaceFolderRefusedError("workspace_folder_not_allowlisted", "not allowed")
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(side_effect=refusal))

    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value="attempt-1"))
    provider = _CapturingProvider()
    request = runner_dispatch._ProvisionRequest(
        state={},
        org_id=str(_ORG),
        run_id="run-1",
        node_id="node-1",
        route=SimpleNamespace(provider_type="runner_docker", profile=_profile({}), provider=provider),
        org_uuid=_ORG,
        run_uuid=uuid.uuid4(),
        sandbox_mode="script",
        context_files={},
        input_json="{}",
        raw_input={},
        rendered_prompt="prompt",
    )

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _provision_workspace(None, request)

    assert excinfo.value.code == "workspace_folder_not_allowlisted"
    assert not provider.created


async def test_audit_helper_calls_background_append_with_given_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def _append(factory: Any, **kwargs: Any) -> bool:
        calls.append({"factory": factory, **kwargs})
        return True

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _append)
    factory = object()
    await runner_dispatch._emit_workspace_mount_audit(
        factory,
        _ORG,
        event_type="runner_workspace_mounted",
        resource_id=_ALLOWED_ID,
        payload={"run_id": "run-1"},
    )
    assert len(calls) == 1
    assert calls[0]["factory"] is factory
    assert calls[0]["org_id"] == _ORG
    assert calls[0]["event_type"] == "runner_workspace_mounted"
    assert calls[0]["resource_id"] == _ALLOWED_ID
    assert calls[0]["payload_json"] == {"run_id": "run-1"}


async def test_audit_helper_falls_back_to_process_session_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Any] = []

    async def _append(factory: Any, **kwargs: Any) -> bool:
        del kwargs
        captured.append(factory)
        return True

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _append)
    await runner_dispatch._emit_workspace_mount_audit(
        None,
        _ORG,
        event_type="runner_workspace_mounted",
        resource_id=None,
        payload={},
    )
    assert len(captured) == 1
    assert captured[0] is not None


async def test_audit_helper_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def _cancelled(factory: Any, **kwargs: Any) -> bool:
        del factory, kwargs
        raise asyncio.CancelledError

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        await runner_dispatch._emit_workspace_mount_audit(
            object(),
            _ORG,
            event_type="runner_workspace_mounted",
            resource_id=None,
            payload={},
        )


async def test_audit_helper_swallows_errors_with_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    async def _boom(factory: Any, **kwargs: Any) -> bool:
        del factory, kwargs
        raise RuntimeError("audit store down")

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _boom)
    with caplog.at_level("WARNING", logger="farna.core.bundled_runner.runner_dispatch"):
        await runner_dispatch._emit_workspace_mount_audit(
            object(),
            _ORG,
            event_type="runner_workspace_mounted",
            resource_id=None,
            payload={},
        )
    assert "runner_dispatch.workspace_mount_audit_failed" in caplog.text


async def test_non_dict_profile_config_is_treated_as_no_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile(["not", "a", "dict"])  # type: ignore[arg-type]
    selected = await _resolve_workspace_folder_for_dispatch(profile, org_id=str(_ORG), session_factory=None, run_id="run-1", node_id="node-1")
    assert selected is None
    assert not audit.events


async def test_raw_workspace_path_refusal_without_org_context_skips_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(_profile({"workspace_path": "/etc"}), org_id=None, session_factory=None, run_id="run-1", node_id="node-1")
    assert excinfo.value.code == "workspace_path_not_allowed"
    assert not audit.events


async def test_invalid_folder_id_without_org_context_skips_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(_profile({"workspace_folder_id": "bad"}), org_id=None, session_factory=None, run_id="run-1", node_id="node-1")
    assert excinfo.value.code == "workspace_folder_id_invalid"
    assert not audit.events


async def test_valid_folder_id_without_org_context_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(_profile({"workspace_folder_id": str(_ALLOWED_ID)}), org_id=None, session_factory=None, run_id="run-1", node_id="node-1")
    assert excinfo.value.code == "workspace_allowlist_unavailable"


async def test_local_route_resolution_attaches_selected_folder_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})
    profile.provider_type = "local"
    provider = SimpleNamespace()
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    selected = SelectedWorkspaceFolder(id=_ALLOWED_ID, name="Allowed project", path="/srv/workspace", read_only=False)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=selected))

    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(None, str(_ORG), str(profile.id))

    assert resolved is route
    assert resolved.provider.selected_workspace_folder is selected
