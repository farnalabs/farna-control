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
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.local import LocalRuntimeProvider
from farna.core.workspace_allowlist import (
    RUNNER_WORKSPACE_FOLDERS_KEY,
    add_runner_workspace_folder,
    list_runner_workspace_folders,
    remove_runner_workspace_folder,
)
from farna.core.workspace_labels import NODE_ID, RUN_ID
from farna.core.workspace_paths import SelectedWorkspaceFolder
from farna.core.workspace_selection import (
    WorkspaceSelectionRefusedError,
    build_workspace_audit_payload,
    emit_workspace_mount_audit,
    resolve_selected_workspace,
)
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.rls import set_rls_org
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV, LOCAL_WORKSPACE_HOST_DIR_ENV
from farna.policy_bundle_pin import control_plane_policy_bundle_pin
from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox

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
    # Model a folder the Docker runner user (1001:1001) can read/write.
    folder.chmod(0o777)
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
        image_ref="runner:latest@sha256:" + "0" * 64,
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
    # Route/selection resolution never emits the mounted audit; the caller
    # emits it only after the workspace is actually created.
    assert not audit.events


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


@pytest.mark.parametrize("provider_type", ["runner_docker", "docker"])
def test_workspace_spec_enables_enforcement_sidecar_for_local_docker(provider_type: str) -> None:
    profile = _profile({})
    profile.provider_type = provider_type
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=_ORG,
        run_id="run-1",
        node_id="node-1",
        run_uuid=uuid.uuid4(),
    )
    assert spec.enforcement_sidecar is True


@pytest.mark.parametrize("provider_type", ["kubernetes", "e2b"])
def test_workspace_spec_disables_enforcement_sidecar_for_other_providers(provider_type: str) -> None:
    profile = _profile({})
    profile.provider_type = provider_type
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=_ORG,
        run_id="run-1",
        node_id="node-1",
        run_uuid=uuid.uuid4(),
    )
    assert spec.enforcement_sidecar is False


class _CapturingProvider:
    def __init__(self) -> None:
        self.created: list[Any] = []

    async def create_workspace(self, spec: Any) -> str:
        self.created.append(spec)
        return "provider-ref"

    async def exec_command(self, _ref: str, _command: list[str], *, cmd_timeout: int | None = None) -> SimpleNamespace:
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


async def test_provision_workspace_passes_selected_folder_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = SelectedWorkspaceFolder(id=_ALLOWED_ID, name="Allowed project", path="/srv/workspace", read_only=False)
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=selected))
    audit_events: list[dict[str, Any]] = []

    async def _capture_audit(_factory: Any, _org: uuid.UUID, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture_audit)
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
        policy_bundle_pin=control_plane_policy_bundle_pin(),
    )

    result = await _provision_workspace(None, request)

    assert result.provider_ref == "provider-ref"
    assert len(provider.created) == 1
    spec = provider.created[0]
    assert spec.host_workspace_path == "/srv/workspace"
    assert spec.host_workspace_read_only is False
    assert spec.host_workspace_daemon_mapped is False
    assert len(audit_events) == 1
    assert audit_events[0]["event_type"] == "runner_workspace_mounted"
    assert audit_events[0]["resource_id"] == _ALLOWED_ID
    payload = audit_events[0]["payload"]
    assert payload["folder_id"] == str(_ALLOWED_ID)
    assert payload["run_id"] == "run-1"
    assert payload["node_id"] == "node-1"
    assert "path" not in payload
    assert "/srv/workspace" not in str(payload)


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
    profile = _profile(["not", "a", "dict"])  # type: ignore[arg-type]  # malformed config_json under test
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


async def test_local_route_resolution_carries_raw_selection_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})
    profile.provider_type = "local"
    provider = SimpleNamespace()
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    resolver = AsyncMock(side_effect=AssertionError("route resolution must not resolve the allowlist"))
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", resolver)
    session_factory = object()

    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(session_factory, str(_ORG), str(profile.id))

    assert resolved.provider is route.provider
    pending = resolved.pending_workspace_selection
    assert pending.profile_config == {"workspace_folder_id": str(_ALLOWED_ID)}
    assert pending.org_id == str(_ORG)
    assert pending.session_factory is session_factory
    resolver.assert_not_awaited()


async def test_compose_default_maps_host_path_for_docker_and_keeps_container_path_for_local(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000b9")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Compose Org", slug="runner-workspace-compose", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    assert len(seeded) == 1
    default = seeded[0]
    assert default.is_default is True
    assert default.path == str(container_dir.resolve())
    profile = _profile({"workspace_folder_id": str(default.id)})
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    selected = await _resolve_workspace_folder_for_dispatch(
        profile,
        org_id=str(org),
        session_factory=maker,
        run_id="run-compose",
        node_id="node-compose",
        provider_type="runner_docker",
    )

    assert selected is not None
    assert selected.path == str(container_dir.resolve())
    assert selected.docker_bind_path() == ("/host/farna/workspace", True)
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=org,
        run_id="run-compose",
        node_id="node-compose",
        run_uuid=uuid.uuid4(),
        workspace_folder=selected,
    )
    assert spec.host_workspace_path == "/host/farna/workspace"
    assert spec.host_workspace_daemon_mapped is True
    assert str(container_dir.resolve()) not in str(audit.events)

    local_selected = await resolve_selected_workspace(
        profile_config={"workspace_folder_id": str(default.id)},
        org_id=str(org),
        session_factory=maker,
        provider_type="local",
    )
    assert local_selected is not None
    assert local_selected.path == str(container_dir.resolve())
    assert local_selected.docker_host_path is None
    assert local_selected.docker_host_mapped is False


async def test_invalid_host_mapping_is_refused_without_leaking_paths(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000ba")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "relative/host")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Bad Map Org", slug="runner-workspace-bad-map", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    profile = _profile({"workspace_folder_id": str(seeded[0].id)})
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(
            profile,
            org_id=str(org),
            session_factory=maker,
            run_id="run-bad-map",
            node_id="node-bad-map",
            provider_type="runner_docker",
        )

    assert excinfo.value.code == "workspace_host_mapping_invalid"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_host_mapping_invalid"
    assert str(container_dir.resolve()) not in str(audit.events)


async def test_refusal_audit_payload_contains_no_host_path(
    maker: async_sessionmaker[AsyncSession],
    allowed_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await anyio.Path(allowed_folder).rmdir()
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})

    with pytest.raises(WorkspaceFolderRefusedError):
        await _resolve_workspace_folder_for_dispatch(
            profile,
            org_id=str(_ORG),
            session_factory=maker,
            run_id="run-refused",
            node_id="node-refused",
        )

    payload = audit.events[0]["payload"]
    assert "path" not in payload
    assert "detail" not in payload
    assert str(allowed_folder) not in str(payload)


async def test_local_route_to_provider_uses_allowlist_and_preserves_host_folder(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
    folder = tmp_path / "e2e-folder"
    folder.mkdir()
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Local Org", slug="runner-workspace-local-e2e", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        added = await add_runner_workspace_folder(session, org, path=str(folder), name="E2E")
    profile = _profile({"workspace_folder_id": str(added.id)})
    profile.provider_type = "local"
    profile.organisation_id = org
    provider = LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    audits: list[dict[str, Any]] = []

    async def _audit(*_args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _audit)

    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(maker, str(org), str(profile.id))
    spec = WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=org,
        run_id=uuid.uuid4(),
        workspace_metadata={RUN_ID: "run-e2e", NODE_ID: "node-e2e"},
        pending_workspace_selection=resolved.pending_workspace_selection,
    )
    ref = await resolved.provider.create_workspace(spec)
    await resolved.provider.write_file(ref, "written.txt", b"live on host")
    assert (folder / "written.txt").read_bytes() == b"live on host"
    await resolved.provider.destroy_workspace(ref)

    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert (folder / "written.txt").read_bytes() == b"live on host"
    assert not resolved.provider._workspaces
    mounted = [event for event in audits if event["event_type"] == "runner_workspace_mounted"]
    assert len(mounted) == 1
    assert mounted[0]["payload"]["folder_id"] == str(added.id)
    assert mounted[0]["payload"]["run_id"] == "run-e2e"
    assert mounted[0]["payload"]["node_id"] == "node-e2e"
    assert str(folder.resolve()) not in str(mounted[0]["payload"])


async def test_local_folder_removed_after_route_resolution_is_refused_at_creation(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000bc")
    folder = tmp_path / "removed-folder"
    folder.mkdir()
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Removed Org", slug="runner-workspace-removed", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        added = await add_runner_workspace_folder(session, org, path=str(folder), name="Removed")
    profile = _profile({"workspace_folder_id": str(added.id)})
    profile.provider_type = "local"
    profile.organisation_id = org
    provider = LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    audits: list[dict[str, Any]] = []

    async def _audit(*_args: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _audit)
    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(maker, str(org), str(profile.id))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        removed = await remove_runner_workspace_folder(session, org, added.id)
    assert removed is not None
    spec = WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=org,
        run_id=uuid.uuid4(),
        workspace_metadata={RUN_ID: "run-removed", NODE_ID: "node-removed"},
        pending_workspace_selection=resolved.pending_workspace_selection,
    )
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await resolved.provider.create_workspace(spec)
    assert excinfo.value.code == "workspace_folder_not_allowlisted"
    assert not resolved.provider._workspaces
    assert audits[-1]["event_type"] == "runner_workspace_mount_refused"
    assert audits[-1]["payload"]["code"] == "workspace_folder_not_allowlisted"
    assert audits[-1]["payload"]["run_id"] == "run-removed"
    assert audits[-1]["payload"]["node_id"] == "node-removed"
    assert str(folder.resolve()) not in str(audits[-1]["payload"])


class _FailingProvider:
    def __init__(self) -> None:
        self.created: list[Any] = []

    async def create_workspace(self, spec: Any) -> str:
        self.created.append(spec)
        raise RuntimeError("docker create failed")


async def test_provision_workspace_emits_refusal_audit_when_creation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = SelectedWorkspaceFolder(id=_ALLOWED_ID, name="Allowed project", path="/srv/workspace", read_only=False, is_default=True)
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=selected))
    audit_events: list[dict[str, Any]] = []

    async def _capture(_factory: Any, _org: uuid.UUID, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture)

    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value="attempt-1"))
    monkeypatch.setattr(node_runner, "_emit_script_span_event", lambda *a, **k: None)
    provider = _FailingProvider()
    request = runner_dispatch._ProvisionRequest(
        state={},
        org_id=str(_ORG),
        run_id="run-fail",
        node_id="node-fail",
        route=SimpleNamespace(provider_type="runner_docker", profile=_profile({}), provider=provider),
        org_uuid=_ORG,
        run_uuid=uuid.uuid4(),
        sandbox_mode="script",
        context_files={},
        input_json="{}",
        raw_input={},
        rendered_prompt="prompt",
    )

    with pytest.raises(RuntimeError, match="docker create failed"):
        await _provision_workspace(None, request)

    assert len(provider.created) == 1
    assert len(audit_events) == 1
    assert audit_events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit_events[0]["payload"]["code"] == "workspace_provision_failed"
    assert audit_events[0]["payload"]["folder_id"] == str(_ALLOWED_ID)
    assert "path" not in audit_events[0]["payload"]


async def test_provision_workspace_creation_failure_without_selection_emits_no_refusal_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=None))
    audit_events: list[dict[str, Any]] = []

    async def _capture(_factory: Any, _org: uuid.UUID, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture)

    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value="attempt-1"))
    monkeypatch.setattr(node_runner, "_emit_script_span_event", lambda *a, **k: None)
    provider = _FailingProvider()
    request = runner_dispatch._ProvisionRequest(
        state={},
        org_id=str(_ORG),
        run_id="run-fail-none",
        node_id="node-fail-none",
        route=SimpleNamespace(provider_type="runner_docker", profile=_profile({}), provider=provider),
        org_uuid=_ORG,
        run_uuid=uuid.uuid4(),
        sandbox_mode="script",
        context_files={},
        input_json="{}",
        raw_input={},
        rendered_prompt="prompt",
    )

    with pytest.raises(RuntimeError, match="docker create failed"):
        await _provision_workspace(None, request)

    assert not audit_events


async def test_provision_workspace_without_selection_emits_no_mount_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_dispatch, "_resolve_workspace_folder_for_dispatch", AsyncMock(return_value=None))
    audit_events: list[dict[str, Any]] = []

    async def _capture(_factory: Any, _org: uuid.UUID, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture)
    monkeypatch.setattr(runner_dispatch, "_write_file_via_exec", AsyncMock())

    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_sandbox_acquire_dispatch_marker", AsyncMock(return_value="attempt-1"))
    monkeypatch.setattr(node_runner, "_sandbox_store_dispatch_marker_sandbox", AsyncMock(return_value=None))
    monkeypatch.setattr(node_runner, "_emit_script_span_event", lambda *a, **k: None)
    provider = _CapturingProvider()
    request = runner_dispatch._ProvisionRequest(
        state={},
        org_id=str(_ORG),
        run_id="run-none",
        node_id="node-none",
        route=SimpleNamespace(provider_type="runner_docker", profile=_profile({}), provider=provider),
        org_uuid=None,
        run_uuid=uuid.uuid4(),
        sandbox_mode="script",
        context_files={},
        input_json="{}",
        raw_input={},
        rendered_prompt="prompt",
        policy_bundle_pin=control_plane_policy_bundle_pin(),
    )

    result = await _provision_workspace(None, request)

    assert result.provider_ref == "provider-ref"
    assert not audit_events


def test_build_workspace_audit_payload_optional_fields() -> None:
    payload = build_workspace_audit_payload(
        provider_type="local",
        run_id="run-1",
        node_id="node-1",
        profile_id="profile-1",
    )
    assert payload == {"provider_type": "local", "run_id": "run-1", "node_id": "node-1", "profile_id": "profile-1"}
    full = build_workspace_audit_payload(
        provider_type="runner_docker",
        run_id="run-2",
        node_id="node-2",
        profile_id="profile-2",
        folder_id=_ALLOWED_ID,
        is_default=True,
        read_only=True,
        code="workspace_provider_failed",
    )
    assert full["folder_id"] == str(_ALLOWED_ID)
    assert full["is_default"] is True
    assert full["read_only"] is True
    assert full["code"] == "workspace_provider_failed"


async def test_emit_workspace_mount_audit_skips_without_org(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def _append(factory: Any, **kwargs: Any) -> bool:
        calls.append({"factory": factory, **kwargs})
        return True

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _append)
    await emit_workspace_mount_audit(object(), None, event_type="runner_workspace_mounted", resource_id=None, payload={})
    assert not calls


async def test_emit_workspace_mount_audit_calls_background_append(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def _append(factory: Any, **kwargs: Any) -> bool:
        calls.append({"factory": factory, **kwargs})
        return True

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _append)
    factory = object()
    await emit_workspace_mount_audit(
        factory,
        _ORG,
        event_type="runner_workspace_mounted",
        resource_id=_ALLOWED_ID,
        payload={"run_id": "run-1"},
    )
    assert len(calls) == 1
    assert calls[0]["factory"] is factory
    assert calls[0]["event_type"] == "runner_workspace_mounted"
    assert calls[0]["payload_json"] == {"run_id": "run-1"}


async def test_emit_workspace_mount_audit_falls_back_to_process_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Any] = []

    async def _append(factory: Any, **kwargs: Any) -> bool:
        del kwargs
        captured.append(factory)
        return True

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _append)
    await emit_workspace_mount_audit(None, _ORG, event_type="runner_workspace_mounted", resource_id=None, payload={})
    assert len(captured) == 1
    assert captured[0] is not None


async def test_emit_workspace_mount_audit_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def _cancelled(factory: Any, **kwargs: Any) -> bool:
        del factory, kwargs
        raise asyncio.CancelledError

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        await emit_workspace_mount_audit(object(), _ORG, event_type="runner_workspace_mounted", resource_id=None, payload={})


async def test_emit_workspace_mount_audit_swallows_errors_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _boom(factory: Any, **kwargs: Any) -> bool:
        del factory, kwargs
        raise RuntimeError("audit store down")

    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", _boom)
    with caplog.at_level("WARNING", logger="farna.core.workspace_selection"):
        await emit_workspace_mount_audit(object(), _ORG, event_type="runner_workspace_mounted", resource_id=None, payload={})
    assert "runner_dispatch.workspace_mount_audit_failed" in caplog.text


async def test_default_docker_selection_without_host_mapping_keeps_container_path(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000bd")
    container_dir = tmp_path / "native-default"
    container_dir.mkdir()
    container_dir.chmod(0o777)
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.delenv(LOCAL_WORKSPACE_HOST_DIR_ENV, raising=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Native Org", slug="runner-workspace-native", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    selected = await resolve_selected_workspace(
        profile_config={"workspace_folder_id": str(seeded[0].id)},
        org_id=str(org),
        session_factory=maker,
        provider_type="runner_docker",
    )
    assert selected is not None
    assert selected.path == str(container_dir.resolve())
    assert selected.docker_host_path is None
    assert selected.docker_host_mapped is False


async def test_default_docker_selection_with_equal_host_path_keeps_unmapped(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000be")
    container_dir = tmp_path / "same-path"
    container_dir.mkdir()
    container_dir.chmod(0o777)
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, str(container_dir.resolve()))
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Same Path Org", slug="runner-workspace-same", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    selected = await resolve_selected_workspace(
        profile_config={"workspace_folder_id": str(seeded[0].id)},
        org_id=str(org),
        session_factory=maker,
        provider_type="runner_docker",
    )
    assert selected is not None
    assert selected.docker_host_path is None
    assert selected.docker_host_mapped is False


async def test_compose_mapping_translates_readded_default_folder_entry(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the seeded default and re-adding the same path (to switch
    read-only) creates a custom entry; it must still map to the host root."""
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c6")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Compose Readd Org", slug="runner-workspace-compose-readd", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
        removed = await remove_runner_workspace_folder(session, org, seeded[0].id)
        assert removed is not None
        readded = await add_runner_workspace_folder(session, org, path=str(container_dir), name="Default workspace", read_only=True)
    assert readded.is_default is False
    profile = _profile({"workspace_folder_id": str(readded.id)})

    selected = await resolve_selected_workspace(
        profile_config=profile.config_json,
        org_id=str(org),
        session_factory=maker,
        provider_type="runner_docker",
    )

    assert selected is not None
    assert selected.read_only is True
    assert selected.docker_bind_path() == ("/host/farna/workspace", True)
    assert selected.docker_host_mapped is True


async def test_compose_mapping_translates_custom_subfolder_to_host_root(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c4")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    subfolder = container_dir / "projects"
    subfolder.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Compose Subfolder Org", slug="runner-workspace-compose-sub", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        added = await add_runner_workspace_folder(session, org, path=str(subfolder), name="Projects")
    profile = _profile({"workspace_folder_id": str(added.id)})

    selected = await resolve_selected_workspace(
        profile_config=profile.config_json,
        org_id=str(org),
        session_factory=maker,
        provider_type="runner_docker",
    )

    assert selected is not None
    assert selected.path == str(subfolder.resolve())
    assert selected.docker_bind_path() == ("/host/farna/workspace/projects", True)
    assert selected.docker_host_mapped is True


async def test_compose_mapping_refuses_custom_folder_outside_default_root(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c5")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    outside = tmp_path / "outside-workspace"
    outside.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Compose Outside Org", slug="runner-workspace-compose-outside", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        added = await add_runner_workspace_folder(session, org, path=str(outside), name="Outside")
    profile = _profile({"workspace_folder_id": str(added.id)})
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(
            profile,
            org_id=str(org),
            session_factory=maker,
            run_id="run-outside",
            node_id="node-outside",
            provider_type="runner_docker",
        )

    assert excinfo.value.code == "workspace_host_mapping_unavailable"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_host_mapping_unavailable"
    assert str(outside.resolve()) not in str(audit.events[0]["payload"])


async def test_default_docker_mapping_refuses_unavailable_configured_default(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000bf")
    container_dir = tmp_path / "container-workspace"
    container_dir.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(container_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Vanished Org", slug="runner-workspace-vanished", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    # The seeded folder still exists, but the configured default path now
    # points at a missing directory, so the host mapping cannot be validated.
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(tmp_path / "missing-default"))
    with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
        await resolve_selected_workspace(
            profile_config={"workspace_folder_id": str(seeded[0].id)},
            org_id=str(org),
            session_factory=maker,
            provider_type="runner_docker",
        )
    assert excinfo.value.code == "workspace_host_mapping_mismatch"


async def test_default_docker_mapping_refuses_mismatched_configured_default(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c0")
    first_dir = tmp_path / "first-default"
    second_dir = tmp_path / "second-default"
    first_dir.mkdir()
    second_dir.mkdir()
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(first_dir))
    monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/host/farna/workspace")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Mismatch Org", slug="runner-workspace-mismatch", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(second_dir))
    with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
        await resolve_selected_workspace(
            profile_config={"workspace_folder_id": str(seeded[0].id)},
            org_id=str(org),
            session_factory=maker,
            provider_type="runner_docker",
        )
    assert excinfo.value.code == "workspace_host_mapping_mismatch"


async def test_read_only_folder_is_refused_for_local_provider(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    folder = tmp_path / "readonly-folder"
    folder.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        added = await add_runner_workspace_folder(session, _ORG, path=str(folder), read_only=True)
    with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
        await resolve_selected_workspace(
            profile_config={"workspace_folder_id": str(added.id)},
            org_id=str(_ORG),
            session_factory=maker,
            provider_type="local",
        )
    assert excinfo.value.code == "workspace_read_only_unsupported"


@pytest.mark.parametrize("provider_type", ["e2b", "kubernetes"])
async def test_workspace_selection_is_refused_on_unsupported_providers(
    provider_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})
    profile.provider_type = provider_type
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await runner_dispatch.resolve_sandbox_dispatch_route(None, str(_ORG), str(profile.id))

    assert excinfo.value.code == "workspace_selection_unsupported"
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event["event_type"] == "runner_workspace_mount_refused"
    assert event["payload"]["code"] == "workspace_selection_unsupported"
    assert event["payload"]["profile_id"] == str(profile.id)
    assert event["payload"]["folder_id"] == str(_ALLOWED_ID)
    assert "run_id" not in event["payload"]
    assert "node_id" not in event["payload"]
    assert "path" not in event["payload"]


async def test_unsupported_provider_selection_refusal_without_org_context_skips_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})
    profile.provider_type = "e2b"
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await runner_dispatch.resolve_sandbox_dispatch_route(None, None, str(profile.id))

    assert excinfo.value.code == "workspace_selection_unsupported"
    assert not audit.events


async def test_workspace_path_on_unsupported_provider_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile({"workspace_path": "/srv/raw"})
    profile.provider_type = "e2b"
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await runner_dispatch.resolve_sandbox_dispatch_route(None, str(_ORG), str(profile.id))

    assert excinfo.value.code == "workspace_selection_unsupported"
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_selection_unsupported"
    assert "/srv/raw" not in str(audit.events[0]["payload"])


def test_unsupported_provider_without_selection_does_not_refuse() -> None:
    assert runner_dispatch._reject_workspace_selection_for_unsupported_provider(_profile(["not", "a", "dict"]), "e2b") is None
    assert runner_dispatch._reject_workspace_selection_for_unsupported_provider(_profile({}), "kubernetes") is None


async def test_misconfigured_default_path_on_never_seeded_org_is_typed_refusal_with_audit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A never-seeded org whose default workspace path is invalid (e.g. '/')
    must fail with the typed refusal (path-free) and emit the refusal audit."""
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Misconfigured Org", slug="runner-workspace-misconfigured", settings_json={}))
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, "/")
    audit = _RecordingAudit()
    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", audit)
    profile = _profile({"workspace_folder_id": str(_ALLOWED_ID)})

    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await _resolve_workspace_folder_for_dispatch(
            profile,
            org_id=str(org),
            session_factory=maker,
            run_id="run-misconfigured",
            node_id="node-misconfigured",
        )

    assert excinfo.value.code == "workspace_allowlist_unavailable"
    assert "workspace_path_root_forbidden" in str(excinfo.value)
    assert "Refusing to allow the filesystem root" not in str(excinfo.value)
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_allowlist_unavailable"
    assert audit.events[0]["payload"]["run_id"] == "run-misconfigured"
    assert "path" not in audit.events[0]["payload"]


async def test_local_route_refusal_without_org_context_skips_audit(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _profile({"workspace_path": "/srv/raw"})
    profile.provider_type = "local"
    provider = LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    audit_events: list[dict[str, Any]] = []

    async def _capture(*_args: Any, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture)
    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(maker, "not-a-uuid", str(profile.id))
    spec = WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=_ORG,
        run_id=uuid.uuid4(),
        workspace_metadata={RUN_ID: "run-no-org", NODE_ID: "node-no-org"},
        pending_workspace_selection=resolved.pending_workspace_selection,
    )
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await resolved.provider.create_workspace(spec)
    assert excinfo.value.code == "workspace_path_not_allowed"
    assert not audit_events


async def test_local_route_mount_without_org_context_skips_audit(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
    folder = tmp_path / "no-org-folder"
    folder.mkdir()
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="No Org Ctx", slug="runner-workspace-no-org", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        added = await add_runner_workspace_folder(session, org, path=str(folder), name="No-ctx")
    profile = _profile({"workspace_folder_id": str(added.id)})
    profile.provider_type = "local"
    provider = LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))
    route = runner_dispatch.RunnerDispatchRoute(provider_type="local", profile=profile, provider=provider)
    monkeypatch.setattr(runner_dispatch, "load_environment_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(runner_dispatch, "_assert_team_scope_backstop", AsyncMock(return_value=None))
    monkeypatch.setattr(runner_dispatch, "_resolve_local_dispatch_route", AsyncMock(return_value=route))
    audit_events: list[dict[str, Any]] = []

    async def _capture(*_args: Any, **kwargs: Any) -> None:
        audit_events.append(kwargs)

    monkeypatch.setattr(runner_dispatch, "_emit_workspace_mount_audit", _capture)
    resolved = await runner_dispatch.resolve_sandbox_dispatch_route(maker, None, str(profile.id))
    spec = WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=org,
        run_id=uuid.uuid4(),
        workspace_metadata={RUN_ID: "run-no-org-mount", NODE_ID: "node-no-org-mount"},
    )
    ref = await resolved.provider.create_workspace(spec)
    await resolved.provider.destroy_workspace(ref)
    assert not audit_events
    assert folder.is_dir()


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="Linux-only Docker uid permission check")
async def test_docker_selection_refuses_folder_inaccessible_to_runner_uid(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
    locked_dir = tmp_path / "owner-only"
    locked_dir.mkdir()
    locked_dir.chmod(0o000)
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(locked_dir))
    monkeypatch.delenv(LOCAL_WORKSPACE_HOST_DIR_ENV, raising=False)
    async with maker() as session, session.begin():
        session.add(Organisation(id=org, name="Locked Org", slug="runner-workspace-locked", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org)
        seeded = await list_runner_workspace_folders(session, org)
    try:
        with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
            await resolve_selected_workspace(
                profile_config={"workspace_folder_id": str(seeded[0].id)},
                org_id=str(org),
                session_factory=maker,
                provider_type="runner_docker",
            )
        assert excinfo.value.code == "workspace_folder_not_accessible_to_runner"
    finally:
        locked_dir.chmod(0o700)
