"""Unit tests for the OS-sandboxed LocalRuntimeProvider (FAR-3279).

Exec tests run through a fake MXC executor (``_fake_executor``) so they are
cross-platform and network-free. The provider never runs an unsandboxed host
process: a missing executor fails closed.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import uuid

import pytest
from anyio import Path

from farna.core.runtime_provider import (
    ExecResult,
    IsolationPolicy,
    ProviderCapabilityUnsupportedError,
    WorkspaceSpec,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider, create_local_provider_from_env
from farna.core.runtime_provider.process_sandbox import ProcessSandbox, SandboxExecutorUnavailableError
from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox


@pytest.fixture
def provider(tmp_path: Path) -> LocalRuntimeProvider:
    return LocalRuntimeProvider(max_concurrency=4, sandbox=make_fake_sandbox(tmp_path))


@pytest.fixture
def spec() -> WorkspaceSpec:
    return WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        image_ref="local",
        capabilities=["shell"],
        timeout_seconds=30,
        labels={"profile_name": "test"},
    )


class TestLifecycle:
    async def test_create_and_destroy_workspace(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        assert ref in provider._workspaces
        assert await Path(provider._workspaces[ref]).is_dir()

        await provider.destroy_workspace(ref)
        assert ref not in provider._workspaces

    async def test_get_workspace_status(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        assert await provider.get_workspace_status(ref) == "running"
        await provider.destroy_workspace(ref)
        assert await provider.get_workspace_status(ref) == "terminated"

    async def test_destroy_unknown_workspace(self, provider: LocalRuntimeProvider) -> None:
        await provider.destroy_workspace("nonexistent")
        assert await provider.get_workspace_status("nonexistent") == "terminated"

    async def test_destroy_workspace_logs_cleanup_failure(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        ref = await provider.create_workspace(spec)

        def _rmtree_fails(path: str, ignore_errors: bool = False) -> None:
            raise OSError("cannot remove")

        monkeypatch.setattr("farna.core.runtime_provider.local.shutil.rmtree", _rmtree_fails)
        with caplog.at_level("ERROR", logger="farna.core.runtime_provider.local"):
            await provider.destroy_workspace(ref)
        assert "Failed to remove workspace" in caplog.text
        assert ref not in provider._workspaces

    async def test_destroy_workspace_cancellation_propagates(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        ref = await provider.create_workspace(spec)

        async def _cancelled(*args: object, **kwargs: object) -> object:
            raise asyncio.CancelledError

        monkeypatch.setattr(asyncio, "to_thread", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await provider.destroy_workspace(ref)
        assert ref not in provider._workspaces

    async def test_create_workspace_tempdir_failure_raises_structured_error(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        def _mkdtemp_fails(*args: object, **kwargs: object) -> str:
            raise OSError("No space left on device")

        monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp_fails)
        with pytest.raises(RuntimeError, match="Failed to create workspace temp directory"):
            await provider.create_workspace(spec)
        assert not provider._workspaces


class TestExec:
    async def test_exec_echo(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        result = await provider.exec_command(ref, [sys.executable, "-c", "print('hello world')"])
        assert "hello world" in result.stdout
        assert result.exit_code == 0
        await provider.destroy_workspace(ref)

    async def test_exec_failure(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        result = await provider.exec_command(ref, [sys.executable, "-c", "import sys; sys.exit(42)"])
        assert result.exit_code == 42
        await provider.destroy_workspace(ref)

    async def test_exec_unknown_workspace(self, provider: LocalRuntimeProvider) -> None:
        with pytest.raises(ValueError, match="Unknown workspace"):
            await provider.exec_command("nonexistent", ["echo", "hi"])

    async def test_exec_fails_closed_without_executor(self, tmp_path: Path, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        monkeypatch.setenv("PATH", "")
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=ProcessSandbox(install_root=str(tmp_path / "nowhere")))
        ref = await provider.create_workspace(spec)
        with pytest.raises(SandboxExecutorUnavailableError):
            await provider.exec_command(ref, ["echo", "hi"])
        await provider.destroy_workspace(ref)

    async def test_env_scrubbing_drops_seeded_secret(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        ref = await provider.create_workspace(spec)
        result = await provider.exec_command(ref, [sys.executable, "-c", "import os; print('FERNET_KEY' in os.environ, 'DATABASE_URL' in os.environ)"])
        # The child env is the explicit allowlist: neither seeded secret crosses.
        assert "False False" in result.stdout
        await provider.destroy_workspace(ref)

    async def test_concurrency_semaphore_blocks(self, spec: WorkspaceSpec) -> None:
        class _BlockingSandbox:
            def __init__(self) -> None:
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.calls = 0

            async def discover(self) -> object:
                return None

            async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
                self.calls += 1
                self.started.set()
                await self.release.wait()
                return ExecResult(exit_code=0, stdout="done", stderr="")

        blocking = _BlockingSandbox()
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=blocking)  # type: ignore[arg-type]
        ref = await provider.create_workspace(spec)

        first = asyncio.create_task(provider.exec_command(ref, ["first"]))
        await blocking.started.wait()
        second = asyncio.create_task(provider.exec_command(ref, ["second"]))
        await asyncio.sleep(0.05)
        assert not second.done()
        assert blocking.calls == 1

        blocking.release.set()
        await asyncio.gather(first, second)
        assert blocking.calls == 2
        await provider.destroy_workspace(ref)

    async def test_exec_command_stream_buffers_output(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        process = await provider.exec_command_stream(ref, [sys.executable, "-c", "print('streamed')"])
        chunks = [chunk async for chunk in process.chunks]
        assert process.exit_code == 0
        assert any("streamed" in chunk.data for chunk in chunks)
        await provider.destroy_workspace(ref)


class TestFileIo:
    async def test_write_read_maps_home_onto_workspace(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        await provider.write_file(ref, "/home/user/prompt.md", b"hello prompt")
        host = Path(provider._workspaces[ref]) / "prompt.md"
        assert await host.read_bytes() == b"hello prompt"
        assert await provider.read_file(ref, "/home/user/prompt.md") == b"hello prompt"
        await provider.destroy_workspace(ref)

    async def test_list_and_info(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        await provider.write_file(ref, "/home/user/a.txt", b"abc")
        listed = await provider.list_files(ref, "/home/user")
        assert "/home/user/a.txt" in listed
        info = await provider.get_info(ref, "/home/user/a.txt")
        assert info.size == 3
        assert info.is_dir is False
        await provider.destroy_workspace(ref)


class TestIsolation:
    async def test_apply_isolation_accepts_supported_policy(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        assert await provider.apply_isolation(ref, spec, IsolationPolicy(egress_policy="none")) is None
        await provider.destroy_workspace(ref)

    async def test_apply_isolation_refuses_read_only(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        with pytest.raises(ProviderCapabilityUnsupportedError, match="read-only"):
            await provider.apply_isolation(ref, spec, IsolationPolicy(read_only=True))
        await provider.destroy_workspace(ref)

    async def test_apply_isolation_refuses_allowlist(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        with pytest.raises(ProviderCapabilityUnsupportedError, match="egress allowlist"):
            await provider.apply_isolation(ref, spec, IsolationPolicy(egress_allowlist=[{"host": "x"}]))
        await provider.destroy_workspace(ref)

    async def test_apply_isolation_refuses_git_credentials(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        with pytest.raises(ProviderCapabilityUnsupportedError, match="git credential"):
            await provider.apply_isolation(ref, spec, IsolationPolicy(git_credentials="scoped"))
        await provider.destroy_workspace(ref)


class TestCreateClone:
    async def test_create_workspace_clones_repo(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        spec.repo_url = "https://github.com/acme/app"
        clone_calls: list[tuple[list[str], str]] = []

        async def _fake_run(workspace_dir: str, command: list[str], *, config: object, cmd_timeout: int | None = None) -> ExecResult:
            clone_calls.append((command, workspace_dir))
            return ExecResult(exit_code=0, stdout="", stderr="")

        monkeypatch.setattr(provider, "_run_in_sandbox", _fake_run)
        ref = await provider.create_workspace(spec)
        assert ref in provider._workspaces
        assert clone_calls == [(["git", "clone", "https://github.com/acme/app", "."], provider._workspaces[ref])]
        await provider.destroy_workspace(ref)

    async def test_create_workspace_clone_failure_cleans_up(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        spec.repo_url = "https://github.com/acme/app"
        rmtree = pytest.importorskip("unittest.mock").MagicMock()
        monkeypatch.setattr("farna.core.runtime_provider.local.shutil.rmtree", rmtree)

        async def _fake_run(workspace_dir: str, command: list[str], *, config: object, cmd_timeout: int | None = None) -> ExecResult:
            raise RuntimeError("clone failed")

        monkeypatch.setattr(provider, "_run_in_sandbox", _fake_run)
        with pytest.raises(RuntimeError, match="clone failed"):
            await provider.create_workspace(spec)
        assert not provider._workspaces
        rmtree.assert_called_once()

    async def test_create_workspace_labels_never_trigger_clone(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        spec.labels = {"repo_url": "https://github.com/acme/app"}
        clone_calls: list[list[str]] = []

        async def _spy_run(workspace_dir: str, command: list[str], *, config: object, cmd_timeout: int | None = None) -> ExecResult:
            clone_calls.append(command)
            return ExecResult(exit_code=0, stdout="", stderr="")

        monkeypatch.setattr(provider, "_run_in_sandbox", _spy_run)
        ref = await provider.create_workspace(spec)
        assert not clone_calls
        await provider.destroy_workspace(ref)


class TestSupportsAndEnv:
    def test_supports_local_hint(self, provider: LocalRuntimeProvider) -> None:
        class FakeProfile:
            provider_hint = "local"

        assert provider.supports(FakeProfile()) is True

    def test_supports_e2b_hint(self, provider: LocalRuntimeProvider) -> None:
        class FakeProfile:
            provider_hint = "e2b"
            image_ref = ""

        assert provider.supports(FakeProfile()) is False

    def test_create_local_provider_from_env_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
        p = create_local_provider_from_env()
        assert p._max_concurrency == 2

    def test_create_local_provider_from_env_invalid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "not-a-number")
        p = create_local_provider_from_env()
        assert p._max_concurrency == 2
