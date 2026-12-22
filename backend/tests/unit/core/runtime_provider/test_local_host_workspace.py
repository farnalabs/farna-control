"""Local runner selected-host-workspace safety tests (FAR-3546)."""

from __future__ import annotations

import uuid
from pathlib import Path

import anyio
import pytest

from farna.core.runtime_provider import (
    ExecResult,
    ProviderCapabilityUnsupportedError,
    RuntimeProviderError,
    WorkspaceSpec,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider, LocalWorkspaceProvisioningError
from farna.core.workspace_paths import SelectedWorkspaceFolder
from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox


@pytest.fixture
def provider(tmp_path: Path) -> LocalRuntimeProvider:
    return LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))


def _spec(**overrides: object) -> WorkspaceSpec:
    fields: dict[str, object] = {
        "environment_profile_id": uuid.uuid4(),
        "organisation_id": uuid.uuid4(),
        "timeout_seconds": 30,
    }
    fields.update(overrides)
    return WorkspaceSpec(**fields)  # type: ignore[arg-type]


async def test_host_folder_is_used_as_workspace_and_never_deleted(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")

    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    assert provider._workspaces[ref] == str(folder.resolve())
    assert ref in provider._host_workspaces

    await provider.write_file(ref, "created-by-run.txt", b"live on host")
    assert (folder / "created-by-run.txt").read_bytes() == b"live on host"

    await provider.destroy_workspace(ref)
    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert (folder / "created-by-run.txt").read_bytes() == b"live on host"
    assert ref not in provider._workspaces
    assert ref not in provider._host_workspaces


async def test_ephemeral_workspace_is_still_deleted(provider: LocalRuntimeProvider) -> None:
    ref = await provider.create_workspace(_spec())
    workspace_dir = Path(provider._workspaces[ref])
    assert await anyio.Path(workspace_dir).is_dir()
    await provider.destroy_workspace(ref)
    assert not await anyio.Path(workspace_dir).exists()


async def test_failed_clone_never_deletes_selected_host_folder(provider: LocalRuntimeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")

    async def _failed_clone(*_args: object, **_kwargs: object) -> ExecResult:
        return ExecResult(exit_code=1, stdout="", stderr="clone refused", duration_ms=1)

    monkeypatch.setattr(provider, "_run_in_sandbox", _failed_clone)
    with pytest.raises(LocalWorkspaceProvisioningError):
        await provider.create_workspace(_spec(host_workspace_path=str(folder), repo_url="https://example.invalid/repo.git"))

    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert not provider._workspaces


async def test_read_only_selection_is_refused_on_local_tier(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    with pytest.raises(ProviderCapabilityUnsupportedError, match="read-only"):
        await provider.create_workspace(_spec(host_workspace_path=str(folder), host_workspace_read_only=True))


async def test_filesystem_root_selection_is_refused(provider: LocalRuntimeProvider) -> None:
    with pytest.raises(RuntimeProviderError, match="workspace_path_root_forbidden"):
        await provider.create_workspace(_spec(host_workspace_path="/"))


async def test_missing_host_folder_is_refused(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    with pytest.raises(RuntimeProviderError, match="workspace_path_not_found"):
        await provider.create_workspace(_spec(host_workspace_path=str(tmp_path / "missing")))


async def test_ephemeral_clone_failure_removes_temp_workspace(provider: LocalRuntimeProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[str] = []

    def _fake_mkdtemp(prefix: str = "") -> str:
        del prefix
        path = tmp_path / "ephemeral-workspace"
        path.mkdir()
        created.append(str(path))
        return str(path)

    async def _failed_clone(*_args: object, **_kwargs: object) -> ExecResult:
        return ExecResult(exit_code=1, stdout="", stderr="clone refused", duration_ms=1)

    monkeypatch.setattr("farna.core.runtime_provider.local.tempfile.mkdtemp", _fake_mkdtemp)
    monkeypatch.setattr(provider, "_run_in_sandbox", _failed_clone)
    with pytest.raises(LocalWorkspaceProvisioningError):
        await provider.create_workspace(_spec(repo_url="https://example.invalid/repo.git"))
    assert len(created) == 1
    assert not await anyio.Path(created[0]).exists()


async def test_destroy_unknown_workspace_clears_host_tracking(provider: LocalRuntimeProvider) -> None:
    provider._host_workspaces.add("stale-ref")
    await provider.destroy_workspace("stale-ref")
    assert "stale-ref" not in provider._host_workspaces


async def test_tempdir_failure_reports_structured_error(provider: LocalRuntimeProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args: object, **_kwargs: object) -> str:
        raise OSError("No space left on device")

    monkeypatch.setattr("farna.core.runtime_provider.local.tempfile.mkdtemp", _fail)
    with pytest.raises(RuntimeError, match="Failed to create workspace temp directory"):
        await provider.create_workspace(_spec())


async def test_route_attached_selection_is_consumed_by_create_workspace(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "selected-host-folder"
    folder.mkdir()
    selection = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(folder.resolve()), read_only=False)
    provider.selected_workspace_folder = selection

    ref = await provider.create_workspace(_spec())

    assert provider.selected_workspace_folder is None
    assert provider._workspaces[ref] == str(folder.resolve())
    assert ref in provider._host_workspaces
    await provider.destroy_workspace(ref)
    assert folder.is_dir()


async def test_route_attached_read_only_selection_is_refused(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "selected-readonly"
    folder.mkdir()
    provider.selected_workspace_folder = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(folder.resolve()), read_only=True)
    with pytest.raises(ProviderCapabilityUnsupportedError, match="read-only"):
        await provider.create_workspace(_spec())


async def test_route_attached_selection_refuses_retargeted_path(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    original = tmp_path / "selected-original"
    replacement = tmp_path / "selected-replacement"
    original.mkdir()
    replacement.mkdir()
    provider.selected_workspace_folder = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(original.resolve()), read_only=False)
    original.rmdir()
    try:
        original.symlink_to(replacement, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    with pytest.raises(RuntimeProviderError, match="no longer resolves to its selected path"):
        await provider.create_workspace(_spec())
