"""Router-level tests for /api/v1/runners/workspaces (FAR-3546)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_plan_context_any_credential
from farna.api.main import app
from farna.api.routes import environment_profiles as env_profiles_routes
from farna.api.routes import runners as runners_routes
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.core.workspace_allowlist import (
    add_runner_workspace_folder,
    remove_runner_workspace_folder,
)
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.rls import set_rls_org
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV
from farna.settings import Settings, get_settings

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Organisation.__table__]))
    yield eng
    await eng.dispose()


@pytest.fixture
async def maker(engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker[AsyncSession]:
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(tmp_path / "default-workspace"))
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Test Org", slug="runner-workspaces-org", settings_json={}))
    return factory


@pytest.fixture
def audit_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(runners_routes, "append_audit_event_isolated", mock)
    return mock


@pytest.fixture(autouse=True)
def capability_doubles(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _local_status(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(state="available", detail="ok")

    monkeypatch.setattr(runners_routes, "local_runner_status", _local_status)
    monkeypatch.setattr(runners_routes, "_engine_gate_snapshot", lambda: (True, ("runner_docker",)))


def _make_client(
    maker: async_sessionmaker[AsyncSession],
    *,
    role: str,
    org_id: uuid.UUID = _ORG_ID,
    account_id: uuid.UUID = _USER_ID,
) -> AsyncClient:
    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=role,
        organisation_id=org_id,
        account_id=account_id,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username=role,
        organisation_id=org_id,
        account_id=account_id,
        org_role=role,
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username=role,
        organisation_id=org_id,
        account_id=account_id,
        org_role=role,
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    app.dependency_overrides[get_plan_context_any_credential] = lambda: mock_plan
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def admin_client(maker: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncClient, None]:
    async with _make_client(maker, role="admin") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
async def operator_client(maker: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncClient, None]:
    async with _make_client(maker, role="operator") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
async def viewer_client(maker: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncClient, None]:
    async with _make_client(maker, role="viewer") as client:
        yield client
    app.dependency_overrides.clear()


async def test_list_seeds_default_folder_and_capability(
    admin_client: AsyncClient,
    tmp_path: Path,
) -> None:
    resp = await admin_client.get("/api/v1/runners/workspaces")
    assert resp.status_code == 200
    body = resp.json()
    folders = body["folders"]
    assert len(folders) == 1
    assert folders[0]["is_default"] is True
    assert folders[0]["path"] == str((tmp_path / "default-workspace").resolve())
    capability = body["capability"]
    assert capability["allowlist_enforced"] is True
    assert capability["local_runner_available"] is True
    assert capability["default_workspace_exists"] is True
    # The capability payload is non-sensitive: never an absolute host path,
    # but it does carry path-free folder summaries for operators.
    assert "default_workspace_path" not in capability
    assert str(tmp_path) not in str(capability)
    summaries = capability["folders"]
    assert len(summaries) == 1
    assert summaries[0]["id"] == folders[0]["id"]
    assert summaries[0]["name"] == folders[0]["name"]
    assert summaries[0]["is_default"] is True
    assert summaries[0]["read_only"] is False
    assert summaries[0]["exists_on_disk"] is True
    assert "path" not in summaries[0]


async def test_add_list_remove_folder_and_audit(
    admin_client: AsyncClient,
    tmp_path: Path,
    audit_mock: AsyncMock,
) -> None:
    folder = tmp_path / "my project"
    folder.mkdir()
    raw_path = f"{folder}/./"

    created = await admin_client.post("/api/v1/runners/workspaces", json={"path": raw_path, "name": "My Project", "read_only": True})
    assert created.status_code == 201
    body = created.json()
    assert body["path"] == str(folder.resolve())
    assert body["name"] == "My Project"
    assert body["read_only"] is True
    assert body["is_default"] is False
    assert audit_mock.await_count == 1
    audit_kwargs = audit_mock.await_args.kwargs
    assert audit_kwargs["event_type"] == "runner_workspace_folder_added"
    assert audit_kwargs["resource_id"] == uuid.UUID(body["id"])
    # Audit payload is path-free: folder id/name/flags only.
    assert "path" not in audit_kwargs["payload"]
    assert str(folder.resolve()) not in str(audit_kwargs["payload"])

    listed = await admin_client.get("/api/v1/runners/workspaces")
    assert listed.status_code == 200
    paths = [item["path"] for item in listed.json()["folders"]]
    assert body["path"] in paths

    removed = await admin_client.delete(f"/api/v1/runners/workspaces/{body['id']}")
    assert removed.status_code == 200
    assert removed.json()["id"] == body["id"]
    assert folder.is_dir()
    assert (folder).exists()
    assert audit_mock.await_count == 2
    removed_kwargs = audit_mock.await_args.kwargs
    assert removed_kwargs["event_type"] == "runner_workspace_folder_removed"
    assert "path" not in removed_kwargs["payload"]
    assert str(folder.resolve()) not in str(removed_kwargs["payload"])

    after = await admin_client.get("/api/v1/runners/workspaces")
    assert body["id"] not in [item["id"] for item in after.json()["folders"]]


async def test_add_duplicate_is_conflict(admin_client: AsyncClient, tmp_path: Path) -> None:
    folder = tmp_path / "dup"
    folder.mkdir()
    first = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert first.status_code == 201
    second = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert second.status_code == 409
    assert "workspace_folder_already_allowed" in second.json()["detail"]


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/", "workspace_path_root_forbidden"),
        ("relative/folder", "workspace_path_not_absolute"),
        ("{tmp}/../escape", "workspace_path_traversal"),
        ("{tmp}/missing", "workspace_path_not_found"),
    ],
)
async def test_add_rejected_paths_return_422(admin_client: AsyncClient, tmp_path: Path, path: str, code: str) -> None:
    payload_path = path.format(tmp=tmp_path)
    resp = await admin_client.post("/api/v1/runners/workspaces", json={"path": payload_path})
    assert resp.status_code == 422
    assert code in resp.json()["detail"]


async def test_remove_missing_folder_is_404(admin_client: AsyncClient) -> None:
    resp = await admin_client.delete(f"/api/v1/runners/workspaces/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_capability_route_returns_no_host_path(operator_client: AsyncClient, tmp_path: Path) -> None:
    resp = await operator_client.get("/api/v1/runners/workspaces/capability")
    assert resp.status_code == 200
    body = resp.json()
    assert body["local_runner_available"] is True
    assert body["local_runner_state"] == "available"
    assert "default_workspace_path" not in body
    assert str(tmp_path) not in resp.text
    assert isinstance(body["default_workspace_exists"], bool)
    assert body["workspace_selection_field"] == "config_json.workspace_folder_id"
    assert body["docker_engine_configured"] is True
    # Operators get path-free folder summaries so they can select a folder.
    summaries = body["folders"]
    assert len(summaries) == 1
    assert summaries[0]["is_default"] is True
    assert summaries[0]["name"]
    assert summaries[0]["exists_on_disk"] is True
    assert "path" not in summaries[0]
    assert str(tmp_path) not in str(summaries)


async def test_capability_reports_a_missing_folder_without_exposing_its_path(
    admin_client: AsyncClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "vanished-folder"
    folder.mkdir()
    created = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder), "name": "Vanished"})
    assert created.status_code == 201
    folder_id = created.json()["id"]
    folder.rmdir()

    resp = await admin_client.get("/api/v1/runners/workspaces/capability")
    assert resp.status_code == 200
    summaries = {item["id"]: item for item in resp.json()["folders"]}
    assert summaries[folder_id]["name"] == "Vanished"
    assert summaries[folder_id]["exists_on_disk"] is False
    assert "path" not in summaries[folder_id]
    assert str(folder) not in resp.text


async def test_operator_can_read_capability_but_not_the_admin_folder_list_or_mutate(
    operator_client: AsyncClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    capability_resp = await operator_client.get("/api/v1/runners/workspaces/capability")
    assert capability_resp.status_code == 200
    capability_body = capability_resp.json()
    assert capability_body["folders"][0]["is_default"] is True
    assert str(tmp_path) not in capability_resp.text
    read_resp = await operator_client.get("/api/v1/runners/workspaces")
    assert read_resp.status_code == 403
    write_resp = await operator_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert write_resp.status_code == 403


async def test_capability_route_invalid_default_path_error_is_path_free(
    operator_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.workspace_paths import WorkspacePathValidationError

    async def _raise(*_args: object, **_kwargs: object) -> list[object]:
        raise WorkspacePathValidationError("workspace_path_not_found", "Workspace folder '/secret/host/path' does not exist on this host.")

    monkeypatch.setattr(runners_routes, "list_runner_workspace_folders", _raise)
    resp = await operator_client.get("/api/v1/runners/workspaces/capability")
    assert resp.status_code == 500
    assert "workspace_path_not_found" in resp.json()["detail"]
    assert "/secret/host/path" not in resp.text


async def test_capability_route_maps_missing_org_to_404(
    operator_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> list[object]:
        raise LookupError("organisation not found")

    monkeypatch.setattr(runners_routes, "list_runner_workspace_folders", _raise)
    resp = await operator_client.get("/api/v1/runners/workspaces/capability")
    assert resp.status_code == 404


async def test_mutation_success_records_coarse_audited_event(
    admin_client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audited dependency must emit the success event even though the
    handler also writes its rich event post-commit (fail-open)."""
    coarse = AsyncMock()
    monkeypatch.setattr("farna.core.audit_coverage.append_audit_event_isolated", coarse)
    folder = tmp_path / "audited"
    folder.mkdir()
    created = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert created.status_code == 201
    coarse.assert_awaited_once()
    kwargs = coarse.await_args.kwargs
    assert kwargs["event_type"] == "api_access_post"
    assert kwargs["resource_type"] == "runner_workspace_folder"
    assert kwargs["payload"]["outcome"] == "success"

    coarse.reset_mock()
    removed = await admin_client.delete(f"/api/v1/runners/workspaces/{created.json()['id']}")
    assert removed.status_code == 200
    coarse.assert_awaited_once()
    delete_kwargs = coarse.await_args.kwargs
    assert delete_kwargs["event_type"] == "api_access_delete"
    assert delete_kwargs["payload"]["outcome"] == "success"


async def test_viewer_cannot_read_or_mutate(viewer_client: AsyncClient, tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    read_resp = await viewer_client.get("/api/v1/runners/workspaces")
    assert read_resp.status_code == 403
    capability_resp = await viewer_client.get("/api/v1/runners/workspaces/capability")
    assert capability_resp.status_code == 403
    write_resp = await viewer_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert write_resp.status_code == 403
    delete_resp = await viewer_client.delete(f"/api/v1/runners/workspaces/{uuid.uuid4()}")
    assert delete_resp.status_code == 403


async def test_list_route_maps_default_folder_validation_error_to_500(
    admin_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.workspace_paths import WorkspacePathValidationError

    async def _raise(*_args: object, **_kwargs: object) -> list[object]:
        raise WorkspacePathValidationError("workspace_path_root_forbidden", "bad default")

    monkeypatch.setattr(runners_routes, "list_runner_workspace_folders", _raise)
    resp = await admin_client.get("/api/v1/runners/workspaces")
    assert resp.status_code == 500
    assert "Default workspace folder configuration is invalid" in resp.json()["detail"]


async def test_list_route_maps_missing_org_to_404(admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> list[object]:
        raise LookupError("organisation not found")

    monkeypatch.setattr(runners_routes, "list_runner_workspace_folders", _raise)
    resp = await admin_client.get("/api/v1/runners/workspaces")
    assert resp.status_code == 404


async def test_add_route_maps_missing_org_to_404(admin_client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()

    async def _raise(*_args: object, **_kwargs: object) -> object:
        raise LookupError("organisation not found")

    monkeypatch.setattr(runners_routes, "add_runner_workspace_folder", _raise)
    resp = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert resp.status_code == 404


async def test_delete_route_maps_missing_org_to_404(admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> object:
        raise LookupError("organisation not found")

    monkeypatch.setattr(runners_routes, "remove_runner_workspace_folder", _raise)
    resp = await admin_client.delete(f"/api/v1/runners/workspaces/{uuid.uuid4()}")
    assert resp.status_code == 404


async def test_add_route_maps_limit_error_to_conflict(
    admin_client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.workspace_allowlist import WorkspaceFolderLimitError

    folder = tmp_path / "folder"
    folder.mkdir()

    async def _raise(*_args: object, **_kwargs: object) -> object:
        raise WorkspaceFolderLimitError

    monkeypatch.setattr(runners_routes, "add_runner_workspace_folder", _raise)
    resp = await admin_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert resp.status_code == 409
    assert "workspace_folder_limit_reached" in resp.json()["detail"]


async def test_cross_org_isolation_through_api(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    org_a = _ORG_ID
    org_b = uuid.UUID("00000000-0000-0000-0000-0000000000c9")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org_b, name="Other Org", slug="runner-workspaces-other", settings_json={}))
    folder = tmp_path / "org-a-folder"
    folder.mkdir()
    try:
        async with _make_client(maker, role="admin", org_id=org_a, account_id=_USER_ID) as client_a:
            created = await client_a.post("/api/v1/runners/workspaces", json={"path": str(folder), "name": "A folder"})
            assert created.status_code == 201
            folder_id = created.json()["id"]

        async with _make_client(maker, role="admin", org_id=org_b, account_id=uuid.uuid4()) as client_b:
            listed = await client_b.get("/api/v1/runners/workspaces")
            assert listed.status_code == 200
            assert folder_id not in [item["id"] for item in listed.json()["folders"]]
            assert str(folder.resolve()) not in listed.text
            deleted = await client_b.delete(f"/api/v1/runners/workspaces/{folder_id}")
            assert deleted.status_code == 404
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Environment-profile sandbox test endpoint: workspace selection resolution
# ---------------------------------------------------------------------------


def _env_profile(config_json: dict[str, object], *, provider_type: str = "runner_docker", profile_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id or uuid.uuid4(),
        organisation_id=_ORG_ID,
        name="Runner test profile",
        provider_type=provider_type,
        config_json=config_json,
        capabilities_json=[],
        image_ref="runner:latest@sha256:" + "0" * 64,
        network_policy="outbound",
        persistence_policy="ephemeral",
    )


def _stub_hub(provider_type: str, *, create_error: Exception | None = None) -> tuple[RuntimeProviderHub, MagicMock]:
    hub = RuntimeProviderHub()
    provider = MagicMock()
    provider.create_workspace = AsyncMock(return_value="ws-ref-test", side_effect=create_error)
    provider.exec_command = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="ok", stderr="", duration_ms=1))
    provider.destroy_workspace = AsyncMock()
    provider.close = AsyncMock()
    hub.register(provider_type, provider)
    return hub, provider


class _AuditRecorder:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    async def __call__(self, session_factory: object, org_uuid: uuid.UUID, *, event_type: str, resource_id: uuid.UUID | None, payload: dict[str, object]) -> None:
        self.events.append(
            {
                "session_factory": session_factory,
                "org_uuid": org_uuid,
                "event_type": event_type,
                "resource_id": resource_id,
                "payload": payload,
            }
        )


async def _collect_test_stream(profile: SimpleNamespace) -> str:
    chunks: list[str] = []
    async for chunk in env_profiles_routes._sandbox_test_stream(profile):  # type: ignore[arg-type]  # SimpleNamespace stands in for the profile row
        chunks.append(chunk)
    return "".join(chunks)


async def test_env_profile_test_uses_selected_workspace_and_audits_mount(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "profile-workspace"
    folder.mkdir()
    folder.chmod(0o777)
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        added = await add_runner_workspace_folder(session, _ORG_ID, path=str(folder), name="Profile folder")
    profile = _env_profile({"workspace_folder_id": str(added.id)})
    hub, provider = _stub_hub("runner_docker")
    audit = _AuditRecorder()
    monkeypatch.setattr(env_profiles_routes, "_get_hub", lambda: hub)
    monkeypatch.setattr(env_profiles_routes, "_workspace_session_factory", lambda: maker)
    monkeypatch.setattr(env_profiles_routes, "emit_workspace_mount_audit", audit)

    body = await _collect_test_stream(profile)

    assert "provisioned" in body
    assert "command_complete" in body
    assert "destroyed" in body
    provider.create_workspace.assert_awaited_once()
    spec = provider.create_workspace.await_args.args[0]
    assert spec.host_workspace_path == str(folder.resolve())
    assert spec.host_workspace_read_only is False
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event["event_type"] == "runner_workspace_mounted"
    assert event["resource_id"] == added.id
    payload = event["payload"]
    assert payload["folder_id"] == str(added.id)
    assert payload["profile_id"] == str(profile.id)
    assert "path" not in payload
    assert "run_id" not in payload
    assert "node_id" not in payload
    assert str(folder.resolve()) not in str(payload)


async def test_env_profile_test_refuses_removed_workspace_and_audits_refusal(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "removed-workspace"
    folder.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        added = await add_runner_workspace_folder(session, _ORG_ID, path=str(folder))
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        removed = await remove_runner_workspace_folder(session, _ORG_ID, added.id)
        assert removed is not None
    profile = _env_profile({"workspace_folder_id": str(added.id)})
    hub, provider = _stub_hub("runner_docker")
    audit = _AuditRecorder()
    monkeypatch.setattr(env_profiles_routes, "_get_hub", lambda: hub)
    monkeypatch.setattr(env_profiles_routes, "_workspace_session_factory", lambda: maker)
    monkeypatch.setattr(env_profiles_routes, "emit_workspace_mount_audit", audit)

    body = await _collect_test_stream(profile)

    assert '"event": "failed"' in body
    assert "not in this organisation's runner workspace allowlist" in body
    assert '"event": "provisioned"' not in body
    provider.create_workspace.assert_not_awaited()
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event["event_type"] == "runner_workspace_mount_refused"
    assert event["payload"]["code"] == "workspace_folder_not_allowlisted"
    assert event["payload"]["folder_id"] == str(added.id)
    assert str(folder.resolve()) not in str(event["payload"])


async def test_env_profile_test_unsupported_provider_selection_is_refused_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _env_profile({"workspace_folder_id": str(uuid.uuid4())}, provider_type="e2b")
    audit = _AuditRecorder()
    hub_calls: list[object] = []

    def _get_hub() -> RuntimeProviderHub:
        hub_calls.append("called")
        return RuntimeProviderHub()

    monkeypatch.setattr(env_profiles_routes, "_get_hub", _get_hub)
    monkeypatch.setattr(env_profiles_routes, "emit_workspace_mount_audit", audit)

    body = await _collect_test_stream(profile)

    assert '"event": "failed"' in body
    assert "does not support host workspace selection" in body
    assert '"event": "provisioned"' not in body
    assert not hub_calls
    assert len(audit.events) == 1
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_selection_unsupported"


async def test_env_profile_test_creation_failure_audits_refusal(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "failing-workspace"
    folder.mkdir()
    folder.chmod(0o777)
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        added = await add_runner_workspace_folder(session, _ORG_ID, path=str(folder))
    profile = _env_profile({"workspace_folder_id": str(added.id)})
    hub, provider = _stub_hub("runner_docker", create_error=RuntimeError("provider exploded"))
    audit = _AuditRecorder()
    monkeypatch.setattr(env_profiles_routes, "_get_hub", lambda: hub)
    monkeypatch.setattr(env_profiles_routes, "_workspace_session_factory", lambda: maker)
    monkeypatch.setattr(env_profiles_routes, "emit_workspace_mount_audit", audit)

    body = await _collect_test_stream(profile)

    assert '"event": "failed"' in body
    provider.create_workspace.assert_awaited_once()
    assert len(audit.events) == 1
    assert audit.events[0]["event_type"] == "runner_workspace_mount_refused"
    assert audit.events[0]["payload"]["code"] == "workspace_provision_failed"
    assert audit.events[0]["payload"]["folder_id"] == str(added.id)
    assert str(folder.resolve()) not in str(audit.events[0]["payload"])


def test_env_profile_build_spec_uses_local_workspace_path_without_daemon_mapping() -> None:
    from farna.core.workspace_paths import SelectedWorkspaceFolder

    profile = _env_profile({}, provider_type="local")
    selected = SelectedWorkspaceFolder(
        id=uuid.uuid4(),
        name="Local folder",
        path="/srv/local-workspace",
        read_only=False,
    )
    spec = env_profiles_routes._build_workspace_spec(profile, workspace_folder=selected)
    assert spec.host_workspace_path == "/srv/local-workspace"
    assert spec.host_workspace_daemon_mapped is False
    assert spec.host_workspace_read_only is False


def test_profile_org_uuid_accepts_uuid_and_valid_string_and_rejects_others() -> None:
    profile_uuid = uuid.uuid4()
    assert env_profiles_routes._profile_org_uuid(SimpleNamespace(organisation_id=profile_uuid)) == profile_uuid
    assert env_profiles_routes._profile_org_uuid(SimpleNamespace(organisation_id=str(profile_uuid))) == profile_uuid
    assert env_profiles_routes._profile_org_uuid(SimpleNamespace(organisation_id="not-a-uuid")) is None
    assert env_profiles_routes._profile_org_uuid(SimpleNamespace(organisation_id=None)) is None


async def test_emit_test_workspace_audit_skips_without_organisation(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = _AuditRecorder()
    monkeypatch.setattr(env_profiles_routes, "emit_workspace_mount_audit", audit)
    profile = SimpleNamespace(id=uuid.uuid4(), organisation_id=None, provider_type="local")
    await env_profiles_routes._emit_test_workspace_audit(
        profile,
        event_type="runner_workspace_mount_refused",
        folder_id=None,
    )
    assert not audit.events
