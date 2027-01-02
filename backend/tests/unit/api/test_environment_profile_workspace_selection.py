"""Route tests for save-time workspace-folder validation on environment profiles."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_plan_context_any_credential
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.workspace_allowlist import (
    RunnerWorkspaceFolder,
    add_runner_workspace_folder,
    remove_runner_workspace_folder,
)
from farna.core.workspace_selection import (
    WorkspaceSelectionRefusedError,
    validate_profile_workspace_selection,
)
from farna.db.crud.environment_profile import create_environment_profile
from farna.db.models.base import Base
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.organisation import Organisation
from farna.db.models.workspace import Workspace
from farna.db.rls import set_rls_org
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV
from farna.settings import Settings, get_settings

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d2")
_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d3")
_URL = "/api/v1/environment-profiles"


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
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Organisation.__table__, Workspace.__table__, EnvironmentProfile.__table__],
            )
        )
    yield eng
    await eng.dispose()


@pytest.fixture
async def maker(engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker[AsyncSession]:
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(tmp_path / "default-workspace"))
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Workspace Test Org", slug="workspace-selection-org", settings_json={}))
        session.add(Workspace(id=_WORKSPACE_ID, organisation_id=_ORG_ID, name="Default", visibility="org", created_by=_ACCOUNT_ID))
    return factory


@pytest.fixture
async def client(maker: async_sessionmaker[AsyncSession]) -> AsyncGenerator[AsyncClient, None]:
    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    for dependency in (get_current_user, get_current_tenant_user, get_current_tenant_user_or_api_key):
        app.dependency_overrides[dependency] = lambda: TenantPrincipal(
            username="admin",
            organisation_id=_ORG_ID,
            account_id=_ACCOUNT_ID,
            org_role="admin",
        )
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username="admin",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    app.dependency_overrides[get_plan_context_any_credential] = lambda: mock_plan
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()


async def _add_folder(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    name: str,
    *,
    read_only: bool = False,
) -> tuple[RunnerWorkspaceFolder, Path]:
    folder = tmp_path / name
    folder.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        added = await add_runner_workspace_folder(session, _ORG_ID, path=str(folder), name=name, read_only=read_only)
    return added, folder


async def _remove_folder(maker: async_sessionmaker[AsyncSession], folder_id: uuid.UUID) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        removed = await remove_runner_workspace_folder(session, _ORG_ID, folder_id)
        assert removed is not None


async def _create_profile_row(
    maker: async_sessionmaker[AsyncSession],
    *,
    name: str = "Stored Profile",
    provider_type: str = "runner_docker",
    config_json: dict[str, object] | None = None,
) -> uuid.UUID:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG_ID)
        profile = await create_environment_profile(
            session,
            org_id=_ORG_ID,
            workspace_id=_WORKSPACE_ID,
            name=name,
            account_id=_ACCOUNT_ID,
            provider_type=provider_type,
            config_json=config_json or {},
        )
        return profile.id


class TestCreateProfileWorkspaceValidation:
    async def test_valid_allowlisted_folder_is_persisted(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, _folder_path = await _add_folder(maker, tmp_path, "valid-folder")
        resp = await client.post(
            _URL,
            json={
                "name": "docker-workspace",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_folder_id": str(folder.id)},
            },
        )
        assert resp.status_code == 201
        assert resp.json()["config_json"]["workspace_folder_id"] == str(folder.id)

    async def test_invalid_uuid_is_rejected_as_a_typed_422(
        self,
        client: AsyncClient,
    ) -> None:
        resp = await client.post(
            _URL,
            json={
                "name": "bad-uuid",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_folder_id": "not-a-uuid"},
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_folder_id_invalid"
        assert "UUID string" in body["detail"]

    async def test_non_string_workspace_folder_id_is_rejected(
        self,
        client: AsyncClient,
    ) -> None:
        resp = await client.post(
            _URL,
            json={
                "name": "non-string",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_folder_id": 123},
            },
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "workspace_folder_id_invalid"

    async def test_raw_workspace_path_is_refused_without_echoing_the_path(
        self,
        client: AsyncClient,
    ) -> None:
        resp = await client.post(
            _URL,
            json={
                "name": "raw-path",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_path": "/secret/host/path"},
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_path_not_allowed"
        assert "/secret/host/path" not in resp.text

    async def test_unsupported_provider_selection_is_rejected(
        self,
        client: AsyncClient,
        tmp_path: Path,
    ) -> None:
        resp = await client.post(
            _URL,
            json={
                "name": "e2b-with-folder",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "e2b",
                "config_json": {"workspace_folder_id": str(uuid.uuid4())},
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_selection_unsupported"
        assert "does not support host run directory selection" in body["detail"]
        assert str(tmp_path) not in resp.text

    async def test_read_only_folder_is_rejected_for_local_runner(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, _folder_path = await _add_folder(maker, tmp_path, "local-ro", read_only=True)
        resp = await client.post(
            _URL,
            json={
                "name": "local-read-only",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "local",
                "config_json": {
                    "sandbox": {"engine": "mxc"},
                    "workspace_folder_id": str(folder.id),
                },
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_read_only_unsupported"
        assert "cannot enforce a read-only host run directory" in body["detail"]

    async def test_removed_folder_is_rejected(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, folder_path = await _add_folder(maker, tmp_path, "removed-folder")
        await _remove_folder(maker, folder.id)
        resp = await client.post(
            _URL,
            json={
                "name": "stale-selection",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_folder_id": str(folder.id)},
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_folder_not_allowlisted"
        assert str(folder.id) in body["detail"]
        assert str(folder_path) not in resp.text

    async def test_missing_folder_on_disk_error_is_path_free(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, folder_path = await _add_folder(maker, tmp_path, "missing-on-disk")
        shutil.rmtree(folder_path)
        resp = await client.post(
            _URL,
            json={
                "name": "missing-folder",
                "workspace_id": str(_WORKSPACE_ID),
                "provider_type": "runner_docker",
                "config_json": {"workspace_folder_id": str(folder.id)},
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_folder_unavailable"
        assert "missing-on-disk" in body["detail"]
        assert str(folder_path) not in resp.text
        assert str(tmp_path) not in resp.text


class TestUpdateProfileWorkspaceValidation:
    async def test_update_sets_and_clears_workspace_folder_id(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, _folder_path = await _add_folder(maker, tmp_path, "update-folder")
        profile_id = await _create_profile_row(maker, config_json={"timeout_seconds": 120})

        updated = await client.put(
            f"{_URL}/{profile_id}",
            json={"config_json": {"workspace_folder_id": str(folder.id), "timeout_seconds": 120}},
        )
        assert updated.status_code == 200
        assert updated.json()["config_json"] == {
            "workspace_folder_id": str(folder.id),
            "timeout_seconds": 120,
        }

        cleared = await client.put(
            f"{_URL}/{profile_id}",
            json={"config_json": {"timeout_seconds": 120}},
        )
        assert cleared.status_code == 200
        assert "workspace_folder_id" not in cleared.json()["config_json"]
        assert cleared.json()["config_json"]["timeout_seconds"] == 120

    async def test_update_rejects_a_removed_folder(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, folder_path = await _add_folder(maker, tmp_path, "removed-update-folder")
        profile_id = await _create_profile_row(maker, config_json={"workspace_folder_id": str(folder.id)})
        await _remove_folder(maker, folder.id)

        resp = await client.put(
            f"{_URL}/{profile_id}",
            json={"config_json": {"workspace_folder_id": str(folder.id)}},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_folder_not_allowlisted"
        assert str(folder_path) not in resp.text

    async def test_update_transition_to_unsupported_provider_rejects_stored_selection(
        self,
        client: AsyncClient,
        maker: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        folder, _folder_path = await _add_folder(maker, tmp_path, "transition-folder")
        profile_id = await _create_profile_row(maker, config_json={"workspace_folder_id": str(folder.id)})

        resp = await client.put(
            f"{_URL}/{profile_id}",
            json={"provider_type": "e2b"},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "workspace_selection_unsupported"


class TestValidateProfileWorkspaceSelectionHelper:
    async def test_missing_organisation_context_is_a_typed_refusal(self) -> None:
        with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
            await validate_profile_workspace_selection(
                object(),
                org_id="not-a-uuid",
                profile_config={"workspace_folder_id": str(uuid.uuid4())},
                provider_type="runner_docker",
            )
        assert excinfo.value.code == "workspace_allowlist_unavailable"
