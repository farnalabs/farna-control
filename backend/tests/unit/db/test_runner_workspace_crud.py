"""Org allowlist CRUD tests for runner workspace folders (FAR-3546)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import anyio
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.workspace_allowlist import (
    RUNNER_WORKSPACE_FOLDERS_KEY,
    WorkspaceFolderAlreadyAllowedError,
    add_runner_workspace_folder,
    get_runner_workspace_folder,
    list_runner_workspace_folders,
    parse_workspace_folders,
    remove_runner_workspace_folder,
    revalidate_selected_folder,
)
from farna.core.workspace_paths import WorkspacePathValidationError
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.rls import set_rls_org
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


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
        session.add(Organisation(id=_ORG, name="Test Org", slug=f"test-{uuid.uuid4().hex[:8]}", settings_json={}))
    return factory


async def test_default_folder_is_seeded_on_first_list(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        folders = await list_runner_workspace_folders(session, _ORG)
    assert len(folders) == 1
    seeded = folders[0]
    assert seeded.is_default is True
    assert seeded.read_only is False
    assert seeded.path == str((tmp_path / "default-workspace").resolve())
    assert await anyio.Path(seeded.path).is_dir()


async def test_removing_default_persists_and_never_deletes_folder(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        folders = await list_runner_workspace_folders(session, _ORG)
        seeded = folders[0]
        marker = Path(seeded.path) / "user-file.txt"
        marker.write_text("keep me", encoding="utf-8")
        removed = await remove_runner_workspace_folder(session, _ORG, seeded.id)
    assert removed is not None
    assert removed.id == seeded.id
    assert marker.read_text(encoding="utf-8") == "keep me"

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        remaining = await list_runner_workspace_folders(session, _ORG)
    assert not remaining

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        assert RUNNER_WORKSPACE_FOLDERS_KEY in org.settings_json
        assert not org.settings_json[RUNNER_WORKSPACE_FOLDERS_KEY]


async def test_add_canonicalises_and_rejects_duplicate_and_remove_keeps_files(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.txt").write_text("do not delete", encoding="utf-8")
    raw_path = f"{folder}/./"
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        added = await add_runner_workspace_folder(session, _ORG, path=raw_path, name="Project", read_only=True)
    assert added.path == str(folder.resolve())
    assert added.name == "Project"
    assert added.read_only is True
    assert added.is_default is False

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(WorkspaceFolderAlreadyAllowedError) as excinfo:
            await add_runner_workspace_folder(session, _ORG, path=str(folder))
        assert excinfo.value.existing_id == added.id

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        fetched = await get_runner_workspace_folder(session, _ORG, added.id)
        assert fetched is not None
        assert fetched.path == added.path

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        removed = await remove_runner_workspace_folder(session, _ORG, added.id)
        assert removed is not None
        assert removed.id == added.id
    assert (folder / "notes.txt").read_text(encoding="utf-8") == "do not delete"

    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        assert await remove_runner_workspace_folder(session, _ORG, added.id) is None


async def test_add_refuses_filesystem_root_and_relative_path(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(WorkspacePathValidationError) as root_exc:
            await add_runner_workspace_folder(session, _ORG, path="/")
        assert root_exc.value.code == "workspace_path_root_forbidden"
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(WorkspacePathValidationError) as rel_exc:
            await add_runner_workspace_folder(session, _ORG, path="relative/folder")
        assert rel_exc.value.code == "workspace_path_not_absolute"


async def test_malformed_allowlist_block_is_present_but_empty_and_not_reseeded(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.settings_json = {RUNNER_WORKSPACE_FOLDERS_KEY: ["not-a-map"]}
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        folders = await list_runner_workspace_folders(session, _ORG)
    assert not folders


async def test_missing_organisation_raises_lookup_error(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(LookupError):
            await list_runner_workspace_folders(session, uuid.uuid4())


def test_parse_skips_malformed_entries_fail_closed() -> None:
    valid_id = uuid.uuid4()
    mapping_key = uuid.uuid4()
    present, folders = parse_workspace_folders(
        {
            RUNNER_WORKSPACE_FOLDERS_KEY: {
                "not-a-uuid": {"path": "/tmp/x"},
                str(uuid.uuid4()): {"path": ""},
                str(mapping_key): "not-a-mapping",
                str(valid_id): {"name": "ok", "path": "/tmp/ok", "read_only": True, "is_default": False},
            }
        }
    )
    assert present is True
    assert len(folders) == 1
    assert folders[0].id == valid_id
    assert folders[0].path == "/tmp/ok"
    assert folders[0].read_only is True


def test_parse_non_mapping_settings_is_absent() -> None:
    present, folders = parse_workspace_folders(None)
    assert present is False
    assert not folders


async def test_revalidate_selected_folder_refuses_missing_directory(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    folder = tmp_path / "gone-soon"
    folder.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        added = await add_runner_workspace_folder(session, _ORG, path=str(folder))
    folder.rmdir()
    with pytest.raises(WorkspacePathValidationError) as excinfo:
        revalidate_selected_folder(added)
    assert excinfo.value.code == "workspace_path_not_found"


async def test_revalidate_selected_folder_refuses_retargeted_symlink(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        added = await add_runner_workspace_folder(session, _ORG, path=str(original))
    original.rmdir()
    try:
        original.symlink_to(replacement, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    with pytest.raises(WorkspacePathValidationError) as excinfo:
        revalidate_selected_folder(added)
    assert excinfo.value.code == "workspace_path_changed"


async def test_remove_missing_organisation_raises_lookup_error(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(LookupError):
            await remove_runner_workspace_folder(session, uuid.uuid4(), uuid.uuid4())
