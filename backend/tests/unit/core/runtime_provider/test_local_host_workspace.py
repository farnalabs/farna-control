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
from farna.core.workspace_errors import PendingWorkspaceSelection, WorkspaceFolderRefusedError
from farna.core.workspace_labels import NODE_ID, RUN_ID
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
    return WorkspaceSpec(**fields)  # type: ignore[arg-type]  # loose override bundle in test helper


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


async def test_successful_clone_into_host_folder_keeps_folder_and_reads_existing_file(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "host-clone"
    folder.mkdir()
    calls: list[tuple[str, list[str]]] = []

    async def _ok_clone(workspace_dir: str, command: list[str], **_kwargs: object) -> ExecResult:
        calls.append((workspace_dir, command))
        return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1)

    monkeypatch.setattr(provider, "_run_in_sandbox", _ok_clone)
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder), repo_url="https://example.invalid/repo.git"))

    assert calls[0][1] == ["git", "clone", "https://example.invalid/repo.git", "."]
    await provider.write_file(ref, "/home/user/readme.txt", b"hello")
    assert await provider.read_file(ref, "/home/user/readme.txt") == b"hello"
    await provider.destroy_workspace(ref)
    assert (folder / "readme.txt").read_bytes() == b"hello"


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


async def test_route_attached_selection_is_consumed_by_create_workspace(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "selected-host-folder"
    folder.mkdir()
    selection = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(folder.resolve()), read_only=False)
    calls: list[tuple[str, dict[str, object]]] = []

    async def _resolve(**kwargs: object) -> SelectedWorkspaceFolder:
        calls.append(("resolve", kwargs))
        return selection

    async def _audit(**kwargs: object) -> None:
        calls.append(("audit", kwargs))

    provider.pending_workspace_selections[str(selection.id)] = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(selection.id)},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )

    spec = _spec(
        environment_profile_id=selection.id,
        workspace_metadata={RUN_ID: "run-7", NODE_ID: "node-7"},
    )
    ref = await provider.create_workspace(spec)

    assert not provider.pending_workspace_selections
    assert provider._workspaces[ref] == str(folder.resolve())
    assert ref in provider._host_workspaces
    assert calls[0][0] == "resolve"
    assert calls[0][1]["run_id"] == "run-7"
    assert calls[0][1]["node_id"] == "node-7"
    assert calls[1][0] == "audit"
    assert calls[1][1]["event_type"] == "runner_workspace_mounted"
    assert calls[1][1]["folder"] is selection
    assert calls[1][1]["run_id"] == "run-7"
    assert calls[1][1]["node_id"] == "node-7"
    assert "code" not in calls[1][1]
    await provider.destroy_workspace(ref)
    assert folder.is_dir()


async def test_route_attached_read_only_selection_is_refused_before_creation(
    provider: LocalRuntimeProvider,
) -> None:
    audits: list[dict[str, object]] = []

    async def _resolve(**_kwargs: object) -> SelectedWorkspaceFolder:
        raise WorkspaceFolderRefusedError("workspace_read_only_unsupported", "Read-only is Docker-only.")

    async def _audit(**kwargs: object) -> None:
        audits.append(kwargs)

    profile_id = uuid.uuid4()
    provider.pending_workspace_selections[str(profile_id)] = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(uuid.uuid4())},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await provider.create_workspace(_spec(environment_profile_id=profile_id))
    assert excinfo.value.code == "workspace_read_only_unsupported"
    assert not audits
    assert not provider._workspaces


async def test_route_attached_selection_refuses_retargeted_path(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    original = tmp_path / "selected-original"
    replacement = tmp_path / "selected-replacement"
    original.mkdir()
    replacement.mkdir()
    selection = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(original.resolve()), read_only=False)

    async def _resolve(**_kwargs: object) -> SelectedWorkspaceFolder:
        return selection

    audits: list[dict[str, object]] = []

    async def _audit(**kwargs: object) -> None:
        audits.append(kwargs)

    original.rmdir()
    try:
        original.symlink_to(replacement, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    profile_id = uuid.uuid4()
    provider.pending_workspace_selections[str(profile_id)] = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(selection.id)},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )
    with pytest.raises(RuntimeProviderError, match="no longer resolves to its selected path"):
        await provider.create_workspace(_spec(environment_profile_id=profile_id))
    assert audits[0]["event_type"] == "runner_workspace_mount_refused"
    assert audits[0]["code"] == "workspace_provision_failed"


async def test_existing_file_symlink_escaping_workspace_is_refused(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE", encoding="utf-8")
    ref = await provider.create_workspace(_spec())
    workspace = Path(provider._workspaces[ref])
    link = workspace / "escape.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        await provider.destroy_workspace(ref)
        pytest.skip("symlinks unavailable on this host")
    try:
        with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
            await provider.read_file(ref, "/home/user/escape.txt")
        assert outside.read_text(encoding="utf-8") == "OUTSIDE"
    finally:
        link.unlink(missing_ok=True)
        await provider.destroy_workspace(ref)


async def test_pending_selection_resolving_none_creates_ephemeral_workspace(
    provider: LocalRuntimeProvider,
) -> None:
    audits: list[dict[str, object]] = []

    async def _resolve(**kwargs: object) -> None:
        assert kwargs["org_id"] == "org-id"

    async def _audit(**kwargs: object) -> None:
        audits.append(kwargs)

    profile_id = uuid.uuid4()
    provider.pending_workspace_selections[str(profile_id)] = PendingWorkspaceSelection(
        profile_config={},
        org_id="org-id",
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )

    ref = await provider.create_workspace(_spec(environment_profile_id=profile_id))

    assert ref in provider._workspaces
    assert ref not in provider._host_workspaces
    assert not audits
    await provider.destroy_workspace(ref)
    assert not provider._workspaces
