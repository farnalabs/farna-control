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

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes import runners as runners_routes
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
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
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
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
    # The capability payload is non-sensitive: never an absolute host path.
    assert "default_workspace_path" not in capability
    assert str(tmp_path) not in str(capability)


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


async def test_operator_can_read_capability_but_not_the_admin_folder_list_or_mutate(
    operator_client: AsyncClient,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    capability_resp = await operator_client.get("/api/v1/runners/workspaces/capability")
    assert capability_resp.status_code == 200
    read_resp = await operator_client.get("/api/v1/runners/workspaces")
    assert read_resp.status_code == 403
    write_resp = await operator_client.post("/api/v1/runners/workspaces", json={"path": str(folder)})
    assert write_resp.status_code == 403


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
