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
    MAX_RUNNER_WORKSPACE_FOLDERS,
    RUNNER_WORKSPACE_FOLDERS_KEY,
    WorkspaceFolderAlreadyAllowedError,
    WorkspaceFolderLimitError,
    add_runner_workspace_folder,
    default_workspace_folder_id,
    get_runner_workspace_folder,
    list_runner_workspace_folders,
    parse_workspace_folders,
    remove_runner_workspace_folder,
    revalidate_selected_folder,
)
from farna.core.workspace_paths import WorkspacePathValidationError
from farna.core.workspace_selection import WorkspaceSelectionRefusedError, resolve_selected_workspace
from farna.db.crud.organisation import get_organisation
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


async def test_list_normalises_legacy_default_folder_name_for_existing_entry(maker: async_sessionmaker[AsyncSession]) -> None:
    legacy_default_id = uuid.uuid4()
    custom_id = uuid.uuid4()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.settings_json = {
            RUNNER_WORKSPACE_FOLDERS_KEY: {
                str(legacy_default_id): {
                    "name": "Default workspace",
                    "path": "/srv/legacy-default",
                    "read_only": False,
                    "is_default": True,
                    "created_at": "2026-01-01T00:00:00+00:00",
                },
                str(custom_id): {
                    "name": "Default workspace",
                    "path": "/srv/custom",
                    "read_only": False,
                    "is_default": False,
                    "created_at": "2026-01-02T00:00:00+00:00",
                },
            }
        }
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        folders = await list_runner_workspace_folders(session, _ORG)
    by_id = {folder.id: folder for folder in folders}
    assert by_id[legacy_default_id].name == "Default run directory"
    assert by_id[legacy_default_id].is_default is True
    assert by_id[custom_id].name == "Default workspace"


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


async def test_allowlist_is_bounded_at_the_maximum(maker: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        seeded = await list_runner_workspace_folders(session, _ORG)
    assert len(seeded) == 1
    for index in range(MAX_RUNNER_WORKSPACE_FOLDERS - 1):
        folder = tmp_path / f"folder-{index}"
        folder.mkdir()
        async with maker() as session, session.begin():
            await set_rls_org(session, _ORG)
            await add_runner_workspace_folder(session, _ORG, path=str(folder))
    extra = tmp_path / "one-too-many"
    extra.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        with pytest.raises(WorkspaceFolderLimitError) as excinfo:
            await add_runner_workspace_folder(session, _ORG, path=str(extra))
        assert excinfo.value.limit == MAX_RUNNER_WORKSPACE_FOLDERS
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        folders = await list_runner_workspace_folders(session, _ORG)
    assert len(folders) == MAX_RUNNER_WORKSPACE_FOLDERS


async def _file_maker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """A file-backed SQLite engine so two real sessions can interleave commits."""
    monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(tmp_path / f"{name}-default"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / (name + '.db')}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Organisation.__table__]))
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=_ORG, name="Test Org", slug=f"test-{uuid.uuid4().hex[:8]}", settings_json={}))
    return engine, factory


async def test_list_does_not_reseed_when_a_concurrent_session_committed_a_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-locked read must see the committed block and never re-seed the default."""
    engine, factory = await _file_maker(tmp_path, monkeypatch, "seed")
    try:
        folder = tmp_path / "custom"
        folder.mkdir()
        async with factory() as session_a:
            # Session A loads the org (empty settings) into its identity map.
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                loaded = await get_organisation(session_a, _ORG)
                assert loaded is not None
            # Session B seeds the default, adds a custom folder, then removes
            # the default so the committed block is present with no default.
            async with factory() as session_b, session_b.begin():
                await set_rls_org(session_b, _ORG)
                seeded = await list_runner_workspace_folders(session_b, _ORG)
                default_id = seeded[0].id
                await add_runner_workspace_folder(session_b, _ORG, path=str(folder), name="Custom")
                removed = await remove_runner_workspace_folder(session_b, _ORG, default_id)
                assert removed is not None
            # Session A must observe B's block under the lock and NOT re-seed.
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                folders = await list_runner_workspace_folders(session_a, _ORG)
            assert default_id not in [item.id for item in folders]
            assert [item.name for item in folders] == ["Custom"]
    finally:
        await engine.dispose()


def test_parse_bounds_oversized_allowlist_and_keeps_default_first() -> None:
    default_id = uuid.uuid4()
    block = {
        str(default_id): {
            "name": "Default run directory",
            "path": "/srv/default",
            "read_only": False,
            "is_default": True,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    }
    for index in range(MAX_RUNNER_WORKSPACE_FOLDERS + 5):
        folder_id = uuid.uuid4()
        block[str(folder_id)] = {
            "name": f"Folder {index}",
            "path": f"/srv/folder-{index}",
            "read_only": False,
            "is_default": False,
            "created_at": f"2026-02-{(index % 27) + 1:02d}T00:00:{index:02d}+00:00",
        }
    present, folders = parse_workspace_folders({RUNNER_WORKSPACE_FOLDERS_KEY: block})
    assert present is True
    assert len(folders) == MAX_RUNNER_WORKSPACE_FOLDERS
    assert folders[0].id == default_id


async def test_add_sees_a_concurrently_committed_folder_on_the_fresh_locked_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Duplicate detection runs on the FRESH locked row, not the identity-mapped one."""
    engine, factory = await _file_maker(tmp_path, monkeypatch, "duplicate")
    try:
        folder = tmp_path / "locked"
        folder.mkdir()
        canonical = str(folder.resolve())
        async with factory() as session_a:
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                loaded = await get_organisation(session_a, _ORG)
                assert loaded is not None
            async with factory() as session_b, session_b.begin():
                await set_rls_org(session_b, _ORG)
                added = await add_runner_workspace_folder(session_b, _ORG, path=canonical)
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                with pytest.raises(WorkspaceFolderAlreadyAllowedError) as excinfo:
                    await add_runner_workspace_folder(session_a, _ORG, path=canonical)
                assert excinfo.value.existing_id == added.id
    finally:
        await engine.dispose()


async def test_add_enforces_the_limit_from_the_fresh_locked_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MAX-folder cap is evaluated on the fresh locked row, not a stale block."""
    engine, factory = await _file_maker(tmp_path, monkeypatch, "limit")
    try:
        async with factory() as session_b, session_b.begin():
            await set_rls_org(session_b, _ORG)
            await list_runner_workspace_folders(session_b, _ORG)
        async with factory() as session_a:
            # Session A loads the block while it holds only the default entry.
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                loaded = await get_organisation(session_a, _ORG)
                assert loaded is not None
            # Session B fills the allowlist to MAX in its own transactions.
            for index in range(MAX_RUNNER_WORKSPACE_FOLDERS - 1):
                folder = tmp_path / f"cap-{index}"
                folder.mkdir()
                async with factory() as session_b, session_b.begin():
                    await set_rls_org(session_b, _ORG)
                    await add_runner_workspace_folder(session_b, _ORG, path=str(folder))
            extra = tmp_path / "cap-extra"
            extra.mkdir()
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                with pytest.raises(WorkspaceFolderLimitError) as excinfo:
                    await add_runner_workspace_folder(session_a, _ORG, path=str(extra))
                assert excinfo.value.limit == MAX_RUNNER_WORKSPACE_FOLDERS
    finally:
        await engine.dispose()


async def test_remove_sees_a_concurrently_removed_folder_on_the_fresh_locked_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remove decides on the fresh locked row, not the identity-mapped block."""
    engine, factory = await _file_maker(tmp_path, monkeypatch, "remove")
    try:
        folder = tmp_path / "gone"
        folder.mkdir()
        async with factory() as session_b, session_b.begin():
            await set_rls_org(session_b, _ORG)
            added = await add_runner_workspace_folder(session_b, _ORG, path=str(folder))
        async with factory() as session_a:
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                loaded = await get_organisation(session_a, _ORG)
                assert loaded is not None
            async with factory() as session_b, session_b.begin():
                await set_rls_org(session_b, _ORG)
                removed = await remove_runner_workspace_folder(session_b, _ORG, added.id)
                assert removed is not None
            async with session_a.begin():
                await set_rls_org(session_a, _ORG)
                result = await remove_runner_workspace_folder(session_a, _ORG, added.id)
            assert result is None
    finally:
        await engine.dispose()


async def test_cross_org_folder_is_invisible_and_refused(
    maker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    folder = tmp_path / "org-a"
    folder.mkdir()
    async with maker() as session, session.begin():
        await set_rls_org(session, _ORG)
        added = await add_runner_workspace_folder(session, _ORG, path=str(folder), name="Org A folder")
    org_b = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
    async with maker() as session, session.begin():
        session.add(Organisation(id=org_b, name="Org B", slug="runner-workspaces-org-b", settings_json={}))
    async with maker() as session, session.begin():
        await set_rls_org(session, org_b)
        listed = await list_runner_workspace_folders(session, org_b)
        assert added.id not in [item.id for item in listed]
        assert await get_runner_workspace_folder(session, org_b, added.id) is None
        assert await remove_runner_workspace_folder(session, org_b, added.id) is None
    with pytest.raises(WorkspaceSelectionRefusedError) as excinfo:
        await resolve_selected_workspace(
            profile_config={"workspace_folder_id": str(added.id)},
            org_id=str(org_b),
            session_factory=maker,
            provider_type="local",
        )
    assert excinfo.value.code == "workspace_folder_not_allowlisted"


def test_default_folder_id_is_deterministic() -> None:
    org = uuid.uuid4()
    assert default_workspace_folder_id(org, "/srv/workspace") == default_workspace_folder_id(org, "/srv/workspace")
