"""Local runner selected-host-workspace safety tests (FAR-3546)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import cast

import anyio
import pytest

from farna.core.runtime_provider import (
    ExecResult,
    ProviderCapabilityUnsupportedError,
    RuntimeProviderError,
    WorkspaceSpec,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider, LocalWorkspaceProvisioningError
from farna.core.runtime_provider.process_sandbox import SandboxPolicy
from farna.core.runtime_provider.workspace_layout import (
    BRIDGE_CMD_FILENAME,
    BRIDGE_CONFIG_FILENAME,
    BRIDGE_SCRIPT_FILENAME,
    CONTROL_HOME,
)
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
    await provider.write_file(ref, "/workspace/readme.txt", b"hello")
    assert await provider.read_file(ref, "/workspace/readme.txt") == b"hello"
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

    pending = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(selection.id)},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )

    spec = _spec(
        environment_profile_id=selection.id,
        pending_workspace_selection=pending,
        workspace_metadata={RUN_ID: "run-7", NODE_ID: "node-7"},
    )
    ref = await provider.create_workspace(spec)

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
    pending = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(uuid.uuid4())},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )
    with pytest.raises(WorkspaceFolderRefusedError) as excinfo:
        await provider.create_workspace(_spec(environment_profile_id=profile_id, pending_workspace_selection=pending))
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
    pending = PendingWorkspaceSelection(
        profile_config={"workspace_folder_id": str(selection.id)},
        org_id=str(uuid.uuid4()),
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )
    with pytest.raises(RuntimeProviderError, match="no longer resolves to its selected path"):
        await provider.create_workspace(_spec(environment_profile_id=profile_id, pending_workspace_selection=pending))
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
        with pytest.raises(RuntimeProviderError, match="escapes the sandbox run directory"):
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
    pending = PendingWorkspaceSelection(
        profile_config={},
        org_id="org-id",
        session_factory=None,
        resolve=_resolve,
        audit=_audit,
    )

    ref = await provider.create_workspace(_spec(environment_profile_id=profile_id, pending_workspace_selection=pending))

    assert ref in provider._workspaces
    assert ref not in provider._host_workspaces
    assert not audits
    await provider.destroy_workspace(ref)
    assert not provider._workspaces


class TestHostBackedControlIsolation:
    async def test_control_artefacts_stay_private_and_workspace_stays_clean(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        import stat
        import sys

        folder = tmp_path / "host-workspace"
        folder.mkdir()
        marker = folder / "keep.txt"
        marker.write_text("host data", encoding="utf-8")

        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        try:
            control_dir = Path(provider._control_dirs[ref])
            assert await anyio.Path(control_dir).is_dir()
            resolved_control = await anyio.Path(control_dir).resolve()
            assert str(resolved_control) == str(control_dir)
            assert control_dir != folder.resolve()
            assert folder.resolve() not in control_dir.parents
            if sys.platform != "win32":
                control_stat = await anyio.Path(control_dir).stat()
                assert stat.S_IMODE(control_stat.st_mode) == 0o700

            await provider.write_file(ref, "/home/user/prompt.md", b"PROMPT")
            await provider.write_file(ref, "/home/user/input.json", b"{}")
            await provider.write_file(ref, "/home/user/output.json", b'{"status":"ok"}')
            await provider.write_file(ref, "/home/user/schemas/node/input.active.json", b"{}")
            await provider.write_file(ref, f"{CONTROL_HOME}/{BRIDGE_SCRIPT_FILENAME}", b"# bridge")
            await provider.write_file(ref, "/home/user/agent.log", b"CONTROL_LOG")
            await provider.write_file(ref, "/home/user/context.md", b"CTX")

            await provider.write_file(ref, "/workspace/src/app.py", b"print('ok')")
            await provider.write_file(ref, "relative.txt", b"rel")

            assert (control_dir / "prompt.md").read_bytes() == b"PROMPT"
            assert (control_dir / "input.json").read_bytes() == b"{}"
            assert (control_dir / "output.json").read_bytes() == b'{"status":"ok"}'
            assert (control_dir / "schemas" / "node" / "input.active.json").read_bytes() == b"{}"
            assert (control_dir / BRIDGE_SCRIPT_FILENAME).read_bytes() == b"# bridge"
            assert (control_dir / "agent.log").read_bytes() == b"CONTROL_LOG"
            assert (control_dir / "context.md").read_bytes() == b"CTX"

            assert (folder / "src" / "app.py").read_bytes() == b"print('ok')"
            assert (folder / "relative.txt").read_bytes() == b"rel"
            assert sorted(p.name for p in folder.iterdir()) == ["keep.txt", "relative.txt", "src"]

            assert await provider.read_file(ref, "/home/user/output.json") == b'{"status":"ok"}'
            assert await provider.read_file(ref, "/workspace/relative.txt") == b"rel"
            listed_control = await provider.list_files(ref, "/home/user")
            assert "/home/user/prompt.md" in listed_control
            listed_workspace = await provider.list_files(ref, "/workspace")
            assert "/workspace/relative.txt" in listed_workspace
            info = await provider.get_info(ref, "/workspace/relative.txt")
            assert info.size == 3
            assert await provider.read_log_tail(ref, max_bytes=11) == b"CONTROL_LOG"

            mapped_env = provider.map_sandbox_env(
                ref,
                {
                    "FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas",
                    "WORKSPACE_REF": "/workspace/src",
                    "PLAIN": "/home/userish/x",
                },
            )
            assert mapped_env["FARNA_CONTROL_SCHEMA_DIR"] == str(control_dir / "schemas")
            assert mapped_env["WORKSPACE_REF"] == str(folder.resolve() / "src")
            assert mapped_env["PLAIN"] == "/home/userish/x"
            assert mapped_env["FARNA_CONTROL_WORKSPACE_DIR"] == str(folder.resolve())

            argv = provider.sandbox_shell_argv(
                ref,
                "cat /home/user/prompt.md /workspace/relative.txt",
                log_path="/home/user/agent.log",
            )
            joined = " ".join(argv)
            assert str(control_dir) in joined
            assert str(folder.resolve()) in joined
            assert "/home/user" not in joined
            assert "/workspace/" not in joined
        finally:
            await provider.destroy_workspace(ref)

        assert not await anyio.Path(control_dir).exists()
        assert folder.is_dir()
        assert marker.read_text(encoding="utf-8") == "host data"
        assert (folder / "src" / "app.py").read_bytes() == b"print('ok')"

    async def test_control_artefacts_never_enter_host_folder_on_ephemeral_distinction(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        try:
            await provider.write_file(ref, "/home/user/prompt.md", b"secret-prompt")
            assert not (folder / "prompt.md").exists()
            assert not (folder / "output.json").exists()
            assert not (folder / "agent.log").exists()
            assert not (folder / "schemas").exists()
        finally:
            await provider.destroy_workspace(ref)

    @pytest.mark.skipif(__import__("sys").platform == "win32", reason="symlink replacement semantics differ on Windows")
    async def test_destroy_removes_control_dir_and_never_follows_replaced_link(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        import shutil

        folder = tmp_path / "host-folder"
        folder.mkdir()
        marker = folder / "keep.txt"
        marker.write_text("host data", encoding="utf-8")
        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        control_dir = Path(provider._control_dirs[ref])
        shutil.rmtree(control_dir)
        await asyncio.to_thread(control_dir.symlink_to, folder, target_is_directory=True)
        await provider.destroy_workspace(ref)
        assert folder.is_dir()
        assert marker.read_text(encoding="utf-8") == "host data"
        assert not await anyio.Path(control_dir).exists()
        assert not await anyio.Path(control_dir).is_symlink()

    async def test_destroy_refuses_to_clean_a_control_path_overlapping_host_folder(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        marker = folder / "keep.txt"
        marker.write_text("host data", encoding="utf-8")
        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        control_dir = Path(provider._control_dirs[ref])
        provider._control_dirs[ref] = str(folder)
        await provider.destroy_workspace(ref)
        assert folder.is_dir()
        assert marker.read_text(encoding="utf-8") == "host data"
        assert await anyio.Path(control_dir).exists()

    async def test_control_path_containment_rejects_traversal_and_symlink_escape(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        outside = tmp_path / "outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        try:
            for path in ("/home/user/../escape.txt", "/workspace/../escape.txt"):
                with pytest.raises(RuntimeProviderError, match="escapes the"):
                    await provider.write_file(ref, path, b"nope")
            control_link = Path(provider._control_dirs[ref]) / "link.txt"
            try:
                control_link.symlink_to(outside)
            except (OSError, NotImplementedError):
                pytest.skip("symlinks unavailable on this host")
            with pytest.raises(RuntimeProviderError, match="escapes the control directory"):
                await provider.read_file(ref, "/home/user/link.txt")
            assert outside.read_text(encoding="utf-8") == "OUTSIDE"
        finally:
            await provider.destroy_workspace(ref)

    async def test_control_dir_inside_selected_host_folder_is_refused(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        marker = folder / "keep.txt"
        marker.write_text("host data", encoding="utf-8")
        nested = folder / "nested-control"
        nested.mkdir()
        nested_marker = nested / "inside.txt"
        nested_marker.write_text("nested host data", encoding="utf-8")

        def _inside(*args: object, **kwargs: object) -> str:
            return str(nested)

        monkeypatch.setattr("farna.core.runtime_provider.local.tempfile.mkdtemp", _inside)
        with pytest.raises(RuntimeProviderError, match="inside the selected host run directory"):
            await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        assert marker.read_text(encoding="utf-8") == "host data"
        assert nested_marker.read_text(encoding="utf-8") == "nested host data"
        assert not provider._workspaces

    async def test_control_dir_cleanup_removes_only_private_data(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        (folder / "repo.txt").write_text("repo", encoding="utf-8")
        ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
        control_dir = Path(provider._control_dirs[ref])
        await provider.write_file(ref, "/home/user/prompt.md", b"private")
        await provider.destroy_workspace(ref)
        assert not await anyio.Path(control_dir).exists()
        assert (folder / "repo.txt").read_text(encoding="utf-8") == "repo"

    async def test_host_backed_audit_payload_has_no_control_path(
        self,
        provider: LocalRuntimeProvider,
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "host-folder"
        folder.mkdir()
        selection = SelectedWorkspaceFolder(id=uuid.uuid4(), name="Selected", path=str(folder.resolve()), read_only=False)
        audits: list[dict[str, object]] = []

        async def _resolve(**_kwargs: object) -> SelectedWorkspaceFolder:
            return selection

        async def _audit(**kwargs: object) -> None:
            audits.append(kwargs)

        pending = PendingWorkspaceSelection(
            profile_config={"workspace_folder_id": str(selection.id)},
            org_id=str(uuid.uuid4()),
            session_factory=None,
            resolve=_resolve,
            audit=_audit,
        )
        ref = await provider.create_workspace(_spec(pending_workspace_selection=pending))
        control_dir = provider._control_dirs[ref]
        try:
            assert audits[0]["event_type"] == "runner_workspace_mounted"
            assert control_dir not in str(audits)
        finally:
            await provider.destroy_workspace(ref)


async def test_exec_grants_private_control_dir_but_keeps_workspace_as_cwd(tmp_path: Path) -> None:
    captured: list[SandboxPolicy] = []

    class _SpySandbox:
        supports_abort = False

        async def discover(self) -> object:
            return None

        async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
            del command, container_id
            assert isinstance(policy, SandboxPolicy)
            captured.append(policy)
            return ExecResult(exit_code=0, stdout="", stderr="")

    folder = tmp_path / "host-folder"
    folder.mkdir()
    provider = LocalRuntimeProvider(max_concurrency=1, sandbox=_SpySandbox())  # type: ignore[arg-type]  # spy executor test double
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        await provider.exec_command(ref, ["echo", "hi"])
        policy = captured[0]
        assert policy.workspace_dir == str(folder.resolve())
        assert policy.control_dir == provider._control_dirs[ref]
        assert provider._control_dirs[ref] != str(folder.resolve())
    finally:
        await provider.destroy_workspace(ref)


async def test_ephemeral_exec_keeps_no_separate_control_dir() -> None:
    captured: list[SandboxPolicy] = []

    class _SpySandbox:
        supports_abort = False

        async def discover(self) -> object:
            return None

        async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
            del command, container_id
            assert isinstance(policy, SandboxPolicy)
            captured.append(policy)
            return ExecResult(exit_code=0, stdout="", stderr="")

    provider = LocalRuntimeProvider(max_concurrency=1, sandbox=_SpySandbox())  # type: ignore[arg-type]  # spy executor test double
    ref = await provider.create_workspace(_spec())
    try:
        await provider.exec_command(ref, ["echo", "hi"])
        policy = captured[0]
        assert policy.control_dir is None
        assert ref not in provider._control_dirs
    finally:
        await provider.destroy_workspace(ref)


async def test_control_dir_mkdtemp_failure_is_typed(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "host-folder"
    folder.mkdir()

    def _fail(*_args: object, **_kwargs: object) -> str:
        raise OSError("No space left on device")

    monkeypatch.setattr("farna.core.runtime_provider.local.tempfile.mkdtemp", _fail)
    with pytest.raises(RuntimeError, match="Failed to create private control directory"):
        await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    assert folder.is_dir()
    assert not provider._workspaces
    assert not provider._control_dirs


async def test_control_dir_chmod_failure_cleans_created_dir(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import farna.core.runtime_provider.local as local_mod

    folder = tmp_path / "host-folder"
    folder.mkdir()
    created: list[Path] = []
    real_mkdtemp = local_mod.tempfile.mkdtemp

    def _record(*args: object, **kwargs: object) -> str:
        path = real_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    def _deny_chmod(self: Path, mode: int) -> None:
        del self, mode
        raise OSError("chmod denied")

    monkeypatch.setattr(local_mod.tempfile, "mkdtemp", _record)
    monkeypatch.setattr(local_mod.Path, "chmod", _deny_chmod)
    with pytest.raises(RuntimeError, match="Failed to secure private control directory"):
        await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    assert len(created) == 1
    assert not await anyio.Path(created[0]).exists()
    assert not provider._workspaces


async def test_control_dir_equal_to_host_workspace_is_refused_without_deletion(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "host-folder"
    folder.mkdir()
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")

    def _same_as_workspace(*_args: object, **_kwargs: object) -> str:
        return str(folder)

    monkeypatch.setattr("farna.core.runtime_provider.local.tempfile.mkdtemp", _same_as_workspace)
    with pytest.raises(RuntimeProviderError, match="inside the selected host run directory"):
        await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert not provider._workspaces


async def test_remove_private_control_dir_handles_absent_path_and_os_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import farna.core.runtime_provider.local as local_mod
    from farna.core.runtime_provider.local import _remove_private_control_dir

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _remove_private_control_dir(str(tmp_path / "absent-control"), str(workspace))

    control = tmp_path / "control"
    control.mkdir()

    def _deny_lstat(_path: object) -> object:
        raise OSError("lstat denied")

    monkeypatch.setattr(local_mod.os, "lstat", _deny_lstat)
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(control), str(workspace))
    assert "could not be inspected" in caplog.text
    monkeypatch.undo()

    def _deny_resolve(self: Path) -> Path:
        del self
        raise OSError("resolve denied")

    monkeypatch.setattr(local_mod.Path, "resolve", _deny_resolve)
    caplog.clear()
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(control), str(workspace))
    assert "could not be resolved" in caplog.text
    monkeypatch.undo()

    def _deny_rmtree(_path: object) -> None:
        raise OSError("rmtree denied")

    monkeypatch.setattr(local_mod.shutil, "rmtree", _deny_rmtree)
    caplog.clear()
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(control), str(workspace))
    assert "cleanup failed" in caplog.text
    assert await anyio.Path(control).is_dir()


async def test_remove_private_control_dir_handles_links_and_non_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import farna.core.runtime_provider.local as local_mod
    from farna.core.runtime_provider.local import _remove_private_control_dir

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    control_file = tmp_path / "control-file"
    control_file.write_text("orphan", encoding="utf-8")
    _remove_private_control_dir(str(control_file), str(workspace))
    assert not await anyio.Path(control_file).exists()

    control_file.write_text("orphan", encoding="utf-8")
    real_unlink = local_mod.Path.unlink

    def _deny_unlink(self: Path, *args: object, **kwargs: object) -> None:
        del self, args, kwargs
        raise OSError("unlink denied")

    monkeypatch.setattr(local_mod.Path, "unlink", _deny_unlink)
    caplog.clear()
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(control_file), str(workspace))
    assert "cleanup failed" in caplog.text
    assert await anyio.Path(control_file).exists()
    monkeypatch.setattr(local_mod.Path, "unlink", real_unlink)

    link = tmp_path / "control-link"
    await asyncio.to_thread(link.symlink_to, workspace, target_is_directory=True)
    monkeypatch.setattr(local_mod.Path, "unlink", _deny_unlink)
    caplog.clear()
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(link), str(workspace))
    assert "link cleanup failed" in caplog.text
    assert await anyio.Path(link).is_symlink()
    monkeypatch.setattr(local_mod.Path, "unlink", real_unlink)


async def test_destroy_unknown_workspace_removes_orphaned_control_dir(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    control = tmp_path / "orphan-control"
    control.mkdir()
    provider._control_dirs["stale-control-ref"] = str(control)
    await provider.destroy_workspace("stale-control-ref")
    assert not await anyio.Path(control).exists()
    assert "stale-control-ref" not in provider._control_dirs


async def test_destroy_host_backed_without_control_dir_preserves_host_folder(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "legacy-host-folder"
    folder.mkdir()
    marker = folder / "keep.txt"
    marker.write_text("host data", encoding="utf-8")
    provider._workspaces["legacy-ref"] = str(folder.resolve())
    provider._host_workspaces.add("legacy-ref")
    await provider.destroy_workspace("legacy-ref")
    assert folder.is_dir()
    assert marker.read_text(encoding="utf-8") == "host data"
    assert "legacy-ref" not in provider._workspaces
    assert "legacy-ref" not in provider._host_workspaces


async def test_replaced_control_root_link_is_refused_and_never_writes_host_folder(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    import shutil

    folder = tmp_path / "host-folder"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    control_dir = Path(provider._control_dirs[ref])
    shutil.rmtree(control_dir)
    await asyncio.to_thread(control_dir.symlink_to, folder, target_is_directory=True)
    try:
        with pytest.raises(RuntimeProviderError, match="not a real directory"):
            await provider.write_file(ref, "/home/user/probe.txt", b"x")
        assert not (folder / "probe.txt").exists()
        with pytest.raises(RuntimeProviderError, match="not a real directory"):
            provider.sandbox_shell_argv(ref, "echo /home/user/probe.txt")
        with pytest.raises(RuntimeProviderError, match="not a real directory"):
            await provider.read_log_tail(ref, max_bytes=10)
    finally:
        await provider.destroy_workspace(ref)
    assert folder.is_dir()
    assert not await anyio.Path(control_dir).exists()
    assert not await anyio.Path(control_dir).is_symlink()


async def test_control_root_lstat_failure_is_refused(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import farna.core.runtime_provider.local as local_mod

    folder = tmp_path / "host-folder"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:

        def _deny_lstat(_path: object) -> object:
            raise OSError("lstat denied")

        monkeypatch.setattr(local_mod.os, "lstat", _deny_lstat)
        with pytest.raises(RuntimeProviderError, match="Private control directory is unavailable"):
            await provider.read_file(ref, "/home/user/prompt.md")
    finally:
        monkeypatch.undo()
        await provider.destroy_workspace(ref)


async def test_remove_private_control_dir_handles_windows_junction_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import farna.core.runtime_provider.local as local_mod
    from farna.core.runtime_provider.local import _remove_private_control_dir

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    junction = tmp_path / "control-junction"
    junction.mkdir()
    monkeypatch.setattr(local_mod.Path, "is_junction", lambda _self: True)
    _remove_private_control_dir(str(junction), str(workspace))
    assert not await anyio.Path(junction).exists()

    junction.mkdir()

    def _deny_rmdir(self: Path) -> None:
        del self
        raise OSError("rmdir denied")

    monkeypatch.setattr(local_mod.Path, "rmdir", _deny_rmdir)
    caplog.clear()
    with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
        _remove_private_control_dir(str(junction), str(workspace))
    assert "junction cleanup failed" in caplog.text
    assert await anyio.Path(junction).is_dir()


async def test_cancelled_creation_removes_private_control_dir(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import farna.core.runtime_provider.local as local_mod

    folder = tmp_path / "host-folder"
    folder.mkdir()
    created: list[Path] = []
    real_mkdtemp = local_mod.tempfile.mkdtemp

    def _record(*args: object, **kwargs: object) -> str:
        path = real_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    async def _cancel_clone(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(local_mod.tempfile, "mkdtemp", _record)
    monkeypatch.setattr(provider, "_clone_repo_if_requested", _cancel_clone)
    with pytest.raises(asyncio.CancelledError):
        await provider.create_workspace(_spec(host_workspace_path=str(folder), repo_url="https://example.invalid/repo.git"))
    assert len(created) == 1
    assert not await anyio.Path(created[0]).exists()
    assert not provider._workspaces
    assert not provider._control_dirs


async def test_map_agent_text_and_path_translate_logical_roots(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        text = "write /home/user/output.json and /home/user/schemas/node/input.active.json; read /workspace/src/app.py; keep /home/userish/x /home/user-x"
        mapped = provider.map_agent_text(ref, text)
        assert str(control_dir / "output.json") in mapped
        assert str(control_dir / "schemas" / "node" / "input.active.json") in mapped
        assert str(folder.resolve() / "src" / "app.py") in mapped
        assert "/home/userish/x" in mapped
        assert "/home/user-x" in mapped
        assert provider.map_agent_path(ref, "/home/user/prompt.md") == str(control_dir / "prompt.md")
        assert provider.map_agent_path(ref, "/workspace/src/app.py") == str(folder.resolve() / "src" / "app.py")
        assert provider.map_workspace_input_dest(ref, "/home/user/repo") == "/workspace/repo"
        for unsafe in ("/home/user", "/home/user/", "/home/user/../escape", "/workspace/other"):
            with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
                provider.map_workspace_input_dest(ref, unsafe)
        from types import SimpleNamespace

        from farna.core.pipeline_engine.node_provider_seams import _register_workspace_input_dests_for_provider

        _register_workspace_input_dests_for_provider(None, ref, [SimpleNamespace(dest="/home/user/never")])
        _register_workspace_input_dests_for_provider(
            provider,
            ref,
            [SimpleNamespace(dest=None), SimpleNamespace(dest=""), SimpleNamespace(dest="/home/user/registered")],
        )
        assert provider.map_agent_text(ref, "read /home/user/registered/file.txt") == f"read {folder.resolve() / 'registered' / 'file.txt'}"
        argv = provider.sandbox_shell_argv(ref, "cat /home/user/registered/file.txt")
        joined = " ".join(argv)
        assert str(folder.resolve() / "registered" / "file.txt") in joined
        assert "/home/user" not in joined
        mapped_env = provider.map_sandbox_env(
            ref,
            {
                "INPUT_DIR": "/home/user/registered",
                "INPUT_FILE": "/home/user/registered/file.txt",
                "CONTROL": "/home/user/schemas",
                "WORKSPACE": "/workspace/registered",
                "SIMILAR_NAME": "/home/user/registered-other/file.txt",
            },
        )
        assert mapped_env["INPUT_DIR"] == str(folder.resolve() / "registered")
        assert mapped_env["INPUT_FILE"] == str(folder.resolve() / "registered" / "file.txt")
        assert mapped_env["CONTROL"] == str(control_dir / "schemas")
        assert mapped_env["WORKSPACE"] == str(folder.resolve() / "registered")
        assert mapped_env["SIMILAR_NAME"] == str(control_dir / "registered-other" / "file.txt")
    finally:
        await provider.destroy_workspace(ref)


async def test_map_agent_text_trims_trailing_sentence_punctuation(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        mapped = provider.map_agent_text(ref, "wrote /home/user/output.json. Then /home/user/schemas/x... and see /home/user.")
        assert f"{control_dir / 'output.json'}." in mapped
        assert f"{control_dir / 'schemas' / 'x'}..." in mapped
        assert f"{control_dir}." in mapped
        assert "/home/user/output.json." not in mapped
        assert "/home/user/schemas/x..." not in mapped
        dot_segment = provider.map_agent_text(ref, "path /home/user/.")
        assert "/home/user/." not in dot_segment
    finally:
        await provider.destroy_workspace(ref)


async def test_map_workspace_input_dest_canonicalises_validated_destinations(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        for dest in ("repo", "/home/user/repo/", "/home/user/./repo", " /home/user/repo ", "/home/user/a/../repo"):
            assert provider.map_workspace_input_dest(ref, dest) == "/workspace/repo"
        for empty in ("", "   "):
            with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
                provider.map_workspace_input_dest(ref, empty)
        assert provider.map_agent_text(ref, "read /home/user/repo/file.txt") == f"read {folder.resolve() / 'repo' / 'file.txt'}"
        assert provider.map_agent_text(ref, "read /home/user/repo.bak/file.txt") == f"read {control_dir / 'repo.bak' / 'file.txt'}"
        assert provider.map_agent_path(ref, "/home/user/repo/file.txt") == str(folder.resolve() / "repo" / "file.txt")
        assert provider.map_agent_path(ref, "/home/user/prompt.md") == str(control_dir / "prompt.md")
        argv = provider.sandbox_shell_argv(ref, "cat /home/user/repo/../other.txt")
        assert str(control_dir / "other.txt") in " ".join(argv)
        assert str(folder.resolve() / "repo" / "other.txt") not in " ".join(argv)
    finally:
        await provider.destroy_workspace(ref)


async def test_registered_input_root_dotdot_normalises_to_control_or_registered_root(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        assert provider.map_workspace_input_dest(ref, "repo") == "/workspace/repo"
        mapped_env = provider.map_sandbox_env(
            ref,
            {
                "ESCAPE": "/home/user/repo/../other.txt",
                "NESTED": "/home/user/repo/sub/../file.txt",
            },
        )
        assert mapped_env["ESCAPE"] == str(control_dir / "other.txt")
        assert mapped_env["NESTED"] == str(folder.resolve() / "repo" / "file.txt")
        text = provider.map_agent_text(ref, "read /home/user/repo/../other.txt and /home/user/repo/sub/../file.txt")
        assert str(control_dir / "other.txt") in text
        assert str(folder.resolve() / "repo" / "file.txt") in text
        argv = provider.sandbox_shell_argv(ref, "cat /home/user/repo/../other.txt")
        assert str(control_dir / "other.txt") in " ".join(argv)
        assert str(folder.resolve() / "repo" / "other.txt") not in " ".join(argv)
        assert "/home/user/../escape" in provider.map_agent_text(ref, "see /home/user/../escape")
        assert "/home/user/../escape" in " ".join(provider.sandbox_shell_argv(ref, "cat /home/user/../escape"))
    finally:
        await provider.destroy_workspace(ref)


@pytest.mark.parametrize(
    "dest",
    [
        "prompt.md",
        "/home/user/prompt.md",
        "schemas",
        ".farna",
        "/home/user/.farna/agent-bundle.json",
        "input.json",
        "output.json",
        "agent.log",
        "agent_command.sh",
        BRIDGE_SCRIPT_FILENAME,
        BRIDGE_CONFIG_FILENAME,
        BRIDGE_CMD_FILENAME,
        "agent-bundle.json",
        "bootstrap-error.json",
        "harness-command.sh",
        "runner-manifest.json",
    ],
    ids=lambda dest: dest.replace("/", "_"),
)
async def test_map_workspace_input_dest_rejects_reserved_control_names(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    dest: str,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
            provider.map_workspace_input_dest(ref, dest)
        assert ref not in provider._workspace_input_roots
    finally:
        await provider.destroy_workspace(ref)


async def test_control_mapping_precedes_registered_and_injected_input_roots(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        assert provider.map_workspace_input_dest(ref, "repo") == "/workspace/repo"
        provider._workspace_input_roots[ref]["/home/user/prompt.md"] = str(folder.resolve() / "shadowed-prompt.md")
        provider._workspace_input_roots[ref]["/home/user/schemas"] = str(folder.resolve() / "shadowed-schemas")
        provider._workspace_input_roots[ref]["/home/user/.farna"] = str(folder.resolve() / "shadowed-farna")
        for logical, relative in (
            ("/home/user/prompt.md", "prompt.md"),
            ("/home/user/schemas/node/input.active.json", "schemas/node/input.active.json"),
            ("/home/user/.farna/agent-bundle.json", ".farna/agent-bundle.json"),
        ):
            expected = str(control_dir / relative)
            assert provider.map_agent_path(ref, logical) == expected
            assert provider.map_sandbox_env(ref, {"VALUE": logical})["VALUE"] == expected
            assert expected in provider.map_agent_text(ref, f"read {logical}")
            assert expected in " ".join(provider.sandbox_shell_argv(ref, f"cat {logical}"))
        assert provider.map_agent_path(ref, "/home/user/repo/../prompt.md") == str(control_dir / "prompt.md")
        assert provider.map_sandbox_env(ref, {"VALUE": "/home/user/repo/../schemas/x"})["VALUE"] == str(control_dir / "schemas" / "x")
        assert str(control_dir / "prompt.md") in provider.map_agent_text(ref, "read /home/user/repo/../prompt.md")
        assert provider.map_agent_path(ref, "/home/user/repo/file.txt") == str(folder.resolve() / "repo" / "file.txt")
        assert provider.map_sandbox_env(ref, {"VALUE": "/home/user/repo/file.txt"})["VALUE"] == str(folder.resolve() / "repo" / "file.txt")
        assert str(folder.resolve() / "repo" / "file.txt") in provider.map_agent_text(ref, "read /home/user/repo/file.txt")
        assert str(folder.resolve() / "repo" / "file.txt") in " ".join(provider.sandbox_shell_argv(ref, "cat /home/user/repo/file.txt"))
    finally:
        await provider.destroy_workspace(ref)


def test_provider_seam_mapping_helpers_pass_through_without_a_mapper() -> None:
    from types import SimpleNamespace

    from farna.core.pipeline_engine.node_provider_seams import (
        _map_agent_command_for_provider,
        _map_agent_path_for_provider,
        _map_agent_text_for_provider,
        _ProviderMediatedHandle,
    )

    assert _map_agent_text_for_provider(None, "ref", "text") == "text"
    assert _map_agent_command_for_provider(None, "ref", "cmd") == "cmd"
    assert _map_agent_path_for_provider(None, "ref", "/home/user/prompt.md") == "/home/user/prompt.md"
    handle = _ProviderMediatedHandle(SimpleNamespace(), "ref")
    assert handle.map_workspace_input_dest("/home/user/repo") == "/home/user/repo"


async def test_register_workspace_input_dests_rejects_invalid_destination(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from farna.core.pipeline_engine.node_provider_seams import _register_workspace_input_dests_for_provider

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
            _register_workspace_input_dests_for_provider(provider, ref, [SimpleNamespace(dest="/home/user/../escape")])
        with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
            _register_workspace_input_dests_for_provider(provider, ref, [SimpleNamespace(dest="prompt.md")])
    finally:
        await provider.destroy_workspace(ref)


async def test_local_harvest_failure_preserves_command_result(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import farna.core.runtime_provider.local as local_mod

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:

        def _fail(*_args: object, **_kwargs: object) -> None:
            raise OSError("harvest failed")

        monkeypatch.setattr(local_mod, "_harvest_workspace_output", _fail)
        with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
            result = await provider.exec_command(ref, ["printf", "ok"])
        assert result.exit_code == 0
        assert result.stdout == "ok"
        assert "host_workspace_output_harvest_failed" in caplog.text
        caplog.clear()
        with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
            process = await provider.exec_command_stream(ref, ["printf", "stream-ok"])
            chunks = [chunk async for chunk in process.chunks]
        assert process.error is None
        assert process.exit_code == 0
        assert "".join(chunk.data for chunk in chunks) == "stream-ok"
        assert "host_workspace_output_harvest_failed" in caplog.text
        caplog.clear()
        monkeypatch.undo()

        def _fail_preexist(*_args: object, **_kwargs: object) -> bool:
            raise OSError("preexist failed")

        monkeypatch.setattr(local_mod, "_workspace_output_exists", _fail_preexist)
        with caplog.at_level("WARNING", logger="farna.core.runtime_provider.local"):
            pre_result = await provider.exec_command(ref, ["printf", "preexist-ok"])
        assert pre_result.exit_code == 0
        assert pre_result.stdout == "preexist-ok"
        assert "host_workspace_output_preexist_check_failed" in caplog.text
    finally:
        await provider.destroy_workspace(ref)


async def test_map_workspace_input_dest_rejects_drive_segments_and_escaping_links(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        for unsafe in ("/home/user/C:/escape", "/home/user/C:relative", "/home/user/nested/D:/other"):
            with pytest.raises(RuntimeProviderError, match="not a safe run directory subdirectory"):
                provider.map_workspace_input_dest(ref, unsafe)
        outside = tmp_path / "outside"
        outside.mkdir()
        link = folder / "link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this host")
        with pytest.raises(RuntimeProviderError, match="escapes the sandbox run directory"):
            provider.map_workspace_input_dest(ref, "/home/user/link")
    finally:
        await provider.destroy_workspace(ref)


async def test_map_agent_text_and_workspace_input_dest_on_ephemeral_workspace(provider: LocalRuntimeProvider) -> None:
    ref = await provider.create_workspace(_spec())
    try:
        workspace_dir = await asyncio.to_thread(lambda: Path(provider._workspaces[ref]).resolve())
        assert provider.map_agent_text(ref, "read /home/user/schemas/x and /workspace/other") == f"read {workspace_dir / 'schemas' / 'x'} and /workspace/other"
        assert provider.map_agent_path(ref, "/home/user/prompt.md") == str(workspace_dir / "prompt.md")
        assert provider.map_workspace_input_dest(ref, "/home/user/repo") == "/home/user/repo"
        assert provider.map_workspace_input_dest(ref, "repo") == "/home/user/repo"
        mapped_env = provider.map_sandbox_env(ref, {"PROMPT": "/home/user/prompt.md", "WORKSPACE": "/workspace/other", "PLAIN": "/home/userish/x"})
        assert mapped_env["PROMPT"] == str(workspace_dir / "prompt.md")
        assert mapped_env["WORKSPACE"] == "/workspace/other"
        assert mapped_env["PLAIN"] == "/home/userish/x"
        assert "FARNA_CONTROL_WORKSPACE_DIR" not in mapped_env
    finally:
        await provider.destroy_workspace(ref)


@pytest.mark.parametrize("host_backed", [False, True], ids=["ephemeral", "host-backed"])
async def test_map_sandbox_env_normalises_backslash_logical_paths(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    host_backed: bool,
) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    overrides: dict[str, object] = {"host_workspace_path": str(folder)} if host_backed else {}
    ref = await provider.create_workspace(_spec(**overrides))
    try:
        forward = provider.map_sandbox_env(
            ref,
            {"HOME": "/home/user/prompt.md", "WORKSPACE": "/workspace/src", "LOOKALIKE": "/home/userish/x"},
        )
        backslash = provider.map_sandbox_env(
            ref,
            {"HOME": "/home/user\\prompt.md", "WORKSPACE": "/workspace\\src", "LOOKALIKE": "/home/userish/x"},
        )
        assert backslash == forward
        assert forward["LOOKALIKE"] == "/home/userish/x"
        passthrough = provider.map_sandbox_env(ref, cast("dict[str, str]", {"COUNT": 2}))
        assert passthrough["COUNT"] == 2
        for escaped in ("/home/user/../escape", "/home/user\\..\\escape"):
            with pytest.raises(RuntimeProviderError, match="outside the sandbox run directory"):
                provider.map_sandbox_env(ref, {"VALUE": escaped})
        if host_backed:
            assert forward["HOME"] == str(Path(provider._control_dirs[ref]) / "prompt.md")
            assert forward["WORKSPACE"] == str(folder.resolve() / "src")
            for escaped in ("/workspace/../escape", "/workspace\\..\\escape"):
                with pytest.raises(RuntimeProviderError, match="outside the sandbox run directory"):
                    provider.map_sandbox_env(ref, {"VALUE": escaped})
        else:
            workspace_dir = await asyncio.to_thread(lambda: Path(provider._workspaces[ref]).resolve())
            assert forward["HOME"] == str(workspace_dir / "prompt.md")
            assert forward["WORKSPACE"] == "/workspace/src"
    finally:
        await provider.destroy_workspace(ref)


def test_harvest_workspace_output_moves_relative_output_to_control_dir(tmp_path: Path) -> None:
    from farna.core.runtime_provider.local import _harvest_workspace_output

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    (workspace / "output.json").write_text("payload", encoding="utf-8")
    _harvest_workspace_output(str(workspace), str(control), False)
    assert (control / "output.json").read_text(encoding="utf-8") == "payload"
    assert not (workspace / "output.json").exists()


def test_harvest_workspace_output_skips_preexisting_target_missing_and_nonfile(tmp_path: Path) -> None:
    from farna.core.runtime_provider.local import _harvest_workspace_output

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    (workspace / "output.json").write_text("new", encoding="utf-8")
    _harvest_workspace_output(str(workspace), str(control), True)
    assert (workspace / "output.json").read_text(encoding="utf-8") == "new"
    assert not (control / "output.json").exists()

    (control / "output.json").write_text("control", encoding="utf-8")
    _harvest_workspace_output(str(workspace), str(control), False)
    assert (workspace / "output.json").read_text(encoding="utf-8") == "new"
    assert (control / "output.json").read_text(encoding="utf-8") == "control"

    control_target = tmp_path / "control-two"
    control_target.mkdir()
    clean_workspace = tmp_path / "workspace-two"
    clean_workspace.mkdir()
    _harvest_workspace_output(str(clean_workspace), str(control_target), False)
    assert not (control_target / "output.json").exists()

    (clean_workspace / "output.json").mkdir()
    _harvest_workspace_output(str(clean_workspace), str(control_target), False)
    assert (clean_workspace / "output.json").is_dir()
    assert not (control_target / "output.json").exists()

    symlink_workspace = tmp_path / "workspace-three"
    symlink_workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = symlink_workspace / "output.json"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this host")
    _harvest_workspace_output(str(symlink_workspace), str(control_target), False)
    assert link.is_symlink()
    assert not (control_target / "output.json").exists()


async def test_provisioning_maps_agent_visible_prompt_paths(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_write_prompt_or_input

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        from types import SimpleNamespace

        control_dir = Path(provider._control_dirs[ref])
        input_json = await _sandbox_write_prompt_or_input(
            sandbox_mode="llm",
            sandbox_id=ref,
            dispatch_provider=provider,
            _resolved_provider="local",
            rendered_prompt="schema /home/user/schemas/n1/input.active.json workspace /workspace/src/app.py input /home/user/repo/file.txt",
            raw_input={"task": "x"},
            workspace_inputs=[SimpleNamespace(dest="/home/user/repo")],
        )
        assert input_json == '{"task": "x"}'
        written = (await provider.read_file(ref, "/home/user/prompt.md")).decode("utf-8")
        assert str(control_dir / "schemas" / "n1" / "input.active.json") in written
        assert str(folder.resolve() / "src" / "app.py") in written
        assert str(folder.resolve() / "repo" / "file.txt") in written
        assert "/home/user/schemas" not in written
        assert "/workspace/src" not in written
        assert "/home/user/repo" not in written
    finally:
        await provider.destroy_workspace(ref)


async def test_schema_contract_prompt_injection_is_mapped_for_host_backed_agent(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from farna.core.pipeline_engine.sandbox_agent.provisioning import _sandbox_write_prompt_or_input, _sandbox_write_schema_contract

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
        node_def = {"id": "node-1", "agent_id": str(uuid.uuid4())}
        config = SimpleNamespace(input_schema_json=schema, output_schema_json=schema)
        rendered_prompt, _profile = await _sandbox_write_schema_contract(
            node_id="node-1",
            node_def=node_def,
            config=config,  # type: ignore[arg-type]  # minimal node-config stand-in in test
            sandbox_mode="llm",
            sandbox_id=ref,
            dispatch_provider=provider,
            _resolved_provider="local",
            session_factory=None,
            rendered_prompt="BASE PROMPT",
        )
        await _sandbox_write_prompt_or_input(
            sandbox_mode="llm",
            sandbox_id=ref,
            dispatch_provider=provider,
            _resolved_provider="local",
            rendered_prompt=rendered_prompt,
            raw_input={},
        )
        written = (await provider.read_file(ref, "/home/user/prompt.md")).decode("utf-8")
        assert str(control_dir / "schemas" / "node-1" / "input.active.json") in written
        assert str(control_dir / "schemas" / "node-1" / "output.active.json") in written
        assert f"FARNA_CONTROL_SCHEMA_DIR={control_dir / 'schemas'}" in written
        assert "/home/user/schemas" not in written
    finally:
        await provider.destroy_workspace(ref)


async def test_fake_executor_host_backed_command_keeps_control_files_private(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    import sys

    from farna.core.pipeline_engine.node_runner import (
        _SANDBOX_LOG_PATH,
        _sandbox_command_argv_for_provider,
        _sandbox_map_exec_environment,
    )

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    keep = folder / "keep.txt"
    keep.write_text("host data", encoding="utf-8")
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        await provider.write_file(ref, "/home/user/schemas/node-1/input.active.json", b"{}")
        mapped_prompt = provider.map_agent_text(
            ref,
            "schema=/home/user/schemas/node-1/input.active.json output=/home/user/output.json",
        )
        await provider.write_file(ref, "/home/user/prompt.md", mapped_prompt.encode("utf-8"))
        mapped_env = _sandbox_map_exec_environment(provider, ref, {"FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas"})
        assert mapped_env["FARNA_CONTROL_SCHEMA_DIR"] == str(control_dir / "schemas")
        if sys.platform == "win32":
            raw_command = 'type /home/user/prompt.md > output.json && if exist "%FARNA_CONTROL_SCHEMA_DIR%" (echo SCHEMA_OK> /home/user/schema_env.txt) && echo HOST_OK > workspace_change.txt && echo LOG_LINE'
        else:
            raw_command = 'cat /home/user/prompt.md > output.json && [ -d "$FARNA_CONTROL_SCHEMA_DIR" ] && echo SCHEMA_OK > /home/user/schema_env.txt && echo HOST_OK > workspace_change.txt && echo LOG_LINE'
        argv = _sandbox_command_argv_for_provider(
            provider,
            ref,
            wrapped_command="ignored-by-local-provider",
            raw_command=raw_command,
            log_path=_SANDBOX_LOG_PATH,
        )
        assert not any("/home/user" in token for token in argv)
        process = await provider.exec_command_stream(ref, argv, environment=mapped_env, cmd_timeout=20)
        chunks = [chunk async for chunk in process.chunks]
        assert process.exit_code == 0, [c.data for c in chunks] + [str(process.error)]
        assert await provider.read_file(ref, "/home/user/output.json") == mapped_prompt.encode("utf-8")
        assert (control_dir / "output.json").read_bytes() == mapped_prompt.encode("utf-8")
        assert (control_dir / "schema_env.txt").read_text(encoding="utf-8").strip() == "SCHEMA_OK"
        log_text = (await provider.read_log_tail(ref, max_bytes=200)).decode("utf-8", errors="replace")
        assert "LOG_LINE" in log_text
        assert (control_dir / "agent.log").is_file()
        assert (folder / "workspace_change.txt").read_text(encoding="utf-8").strip() == "HOST_OK"
        assert sorted(path.name for path in folder.iterdir()) == ["keep.txt", "workspace_change.txt"]
        assert keep.read_text(encoding="utf-8") == "host data"
    finally:
        await provider.destroy_workspace(ref)
    assert folder.is_dir()
    assert (folder / "keep.txt").read_text(encoding="utf-8") == "host data"
    assert not await anyio.Path(control_dir).exists()


async def test_bridge_command_file_maps_logical_paths_for_host_backed_agent(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from farna.core.pipeline_engine.sandbox_agent import execution

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        server = SimpleNamespace(start=AsyncMock(return_value=47891), close=AsyncMock())
        monkeypatch.setattr(
            "farna.core.guardrails.loop_intercept.load_loop_intercept_guardrails",
            AsyncMock(return_value=[object()]),
        )
        monkeypatch.setattr(
            "farna.core.guardrails.loop_intercept.LoopInterceptCallbackServer",
            lambda **_kwargs: server,
        )
        config = SimpleNamespace(enabled=True, model_dump=lambda **_kwargs: {"enabled": True})
        state = SimpleNamespace(sandbox_id=ref, dispatch_provider=provider, bridge_server=None)
        envs: dict[str, str] = {}
        wrapped = await execution._sandbox_wrap_command_with_bridge(
            state,
            node_id="n1",
            run_id="r1",
            org_id="o1",
            session_factory=None,
            state={"_org_id": "o1", "_pipeline_id": "p1"},
            rendered_agent_command="opencode run --auto < /home/user/prompt.md && cat /workspace/app.py",
            loop_intercept_config=config,  # type: ignore[arg-type]  # minimal loop-intercept config stand-in in test
            sandbox_envs=envs,
            _resolved_provider="local",
        )
        assert wrapped == f"python3 {CONTROL_HOME}/{BRIDGE_SCRIPT_FILENAME} --wrap -- bash {CONTROL_HOME}/{BRIDGE_CMD_FILENAME}"
        content = (await provider.read_file(ref, f"{CONTROL_HOME}/{BRIDGE_CMD_FILENAME}")).decode("utf-8")
        assert str(control_dir / "prompt.md") in content
        assert str(folder.resolve() / "app.py") in content
        assert "/home/user/prompt.md" not in content
        assert "/workspace/app.py" not in content
        assert envs["FARNA_CONTROL_BRIDGE_CONFIG"] == f"{CONTROL_HOME}/{BRIDGE_CONFIG_FILENAME}"
        mapped_env = provider.map_sandbox_env(ref, envs)
        assert mapped_env["FARNA_CONTROL_BRIDGE_CONFIG"] == str(control_dir / BRIDGE_CONFIG_FILENAME)
        assert state.bridge_server is server
    finally:
        await provider.destroy_workspace(ref)


async def test_bundle_runner_command_file_maps_logical_paths_for_host_backed_agent(
    provider: LocalRuntimeProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from farna.core.bundled_runner.runner_wrapper import RUNNER_COMMAND_PATH
    from farna.core.pipeline_engine.sandbox_agent import execution

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        control_dir = Path(provider._control_dirs[ref])
        bootstrap = SimpleNamespace(
            grant=SimpleNamespace(
                agent_version_id=uuid.uuid4(),
                bundle_digest="a" * 64,
                agent_harness="opencodev1",
                agent_persona="builder",
                model_id="deepseek",
            )
        )
        monkeypatch.setattr(
            execution._provider_seams,
            "_exec_command_via_provider",
            AsyncMock(return_value=SimpleNamespace(exit_code=0)),
        )
        state = SimpleNamespace(agent_bundle_bootstrap=bootstrap, sandbox_id=ref, dispatch_provider=provider)
        wrapped = await execution._maybe_wrap_agent_bundle_command(
            state,
            "opencode run --auto < /home/user/prompt.md && cat /workspace/app.py",
            _resolved_provider="local",
        )
        assert wrapped.startswith("/usr/local/bin/farna-runner-wrapper --manifest ")
        content = (await provider.read_file(ref, RUNNER_COMMAND_PATH)).decode("utf-8")
        assert str(control_dir / "prompt.md") in content
        assert str(folder.resolve() / "app.py") in content
        assert "/home/user/prompt.md" not in content
        assert "/workspace/app.py" not in content
        manifest = (await provider.read_file(ref, "/home/user/.farna/runner-manifest.json")).decode("utf-8")
        assert str(control_dir / "prompt.md") in manifest
    finally:
        await provider.destroy_workspace(ref)


async def test_host_backed_command_absolute_control_output_is_read_back(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    try:
        argv = provider.sandbox_shell_argv(ref, "echo ABSOLUTE_CONTROL_OUTPUT > /home/user/output.json", log_path="/home/user/agent.log")
        process = await provider.exec_command_stream(ref, argv, cmd_timeout=20)
        _chunks = [chunk async for chunk in process.chunks]
        assert process.exit_code == 0
        assert (await provider.read_file(ref, "/home/user/output.json")).decode("utf-8").strip() == "ABSOLUTE_CONTROL_OUTPUT"
        assert not list(folder.iterdir())
    finally:
        await provider.destroy_workspace(ref)


async def test_host_backed_workspace_input_clones_into_selected_folder_and_survives_teardown(provider: LocalRuntimeProvider, tmp_path: Path) -> None:
    import os
    import subprocess

    from farna.core.pipeline_engine.node_provider_seams import _ProviderMediatedHandle
    from farna.core.pipeline_engine.workspace_input_orchestration import (
        ResolvedInput,
        detect_workspace_input_drift,
        provision_workspace_inputs_in_sandbox,
    )

    source = tmp_path / "source-repo"
    source.mkdir()
    git_env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "PATH": os.environ.get("PATH", ""),
    }

    def _git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=source, env=git_env, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603, S607 - fixed git argv against a local synthetic repository
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    _git("init", "-q")
    (source / "file.txt").write_text("managed", encoding="utf-8")
    _git("add", "file.txt")
    _git("commit", "-qm", "initial")
    sha = _git("rev-parse", "HEAD")

    folder = tmp_path / "host-workspace"
    folder.mkdir()
    ref = await provider.create_workspace(_spec(host_workspace_path=str(folder)))
    control_dir = Path(provider._control_dirs[ref])
    handle = _ProviderMediatedHandle(provider, ref)
    resolved = [ResolvedInput(url=str(source), dest="/home/user/managed", resolved_sha=sha)]
    try:
        await provision_workspace_inputs_in_sandbox(handle, resolved)
        assert (folder / "managed" / "file.txt").read_text(encoding="utf-8") == "managed"
        assert not (control_dir / "managed").exists()
        drift = await detect_workspace_input_drift(handle, resolved)
        assert drift[0].dest == "/home/user/managed"
        assert drift[0].final_sha == sha
        assert drift[0].drift_detected is False
        argv = provider.sandbox_shell_argv(ref, "cat /home/user/managed/file.txt")
        assert str(folder.resolve() / "managed" / "file.txt") in " ".join(argv)
        assert ref in provider._workspace_input_roots
    finally:
        await provider.destroy_workspace(ref)
    assert ref not in provider._workspace_input_roots
    assert (folder / "managed" / "file.txt").read_text(encoding="utf-8") == "managed"
    assert not await anyio.Path(control_dir).exists()


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows junction semantics")
async def test_remove_private_control_dir_unlinks_real_windows_junction_and_keeps_target(tmp_path: Path) -> None:
    import subprocess

    from farna.core.runtime_provider.local import _remove_private_control_dir

    sentinel_dir = tmp_path / "sentinel"
    sentinel_dir.mkdir()
    sentinel_file = sentinel_dir / "keep.txt"
    sentinel_file.write_text("SENTINEL", encoding="utf-8")
    junction = tmp_path / "control-junction"
    created = await asyncio.to_thread(
        subprocess.run,
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(sentinel_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert created.returncode == 0, created.stderr
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _remove_private_control_dir(str(junction), str(workspace))
    assert not junction.exists()
    assert sentinel_file.read_text(encoding="utf-8") == "SENTINEL"
