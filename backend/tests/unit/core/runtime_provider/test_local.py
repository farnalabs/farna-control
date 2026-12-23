"""Unit tests for the OS-sandboxed LocalRuntimeProvider (FAR-3279).

Exec tests run through a fake MXC executor (``_fake_executor``) so they are
cross-platform and network-free. The provider never runs an unsandboxed host
process: a missing executor fails closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path as FsPath
from typing import Any

import pytest
from anyio import Path

from farna.core.runtime_provider import (
    ExecResult,
    IsolationPolicy,
    ProviderCapabilityUnsupportedError,
    RuntimeProviderError,
    WorkspaceSpec,
)
from farna.core.runtime_provider.local import (
    LocalRuntimeProvider,
    LocalWorkspaceProvisioningError,
    _map_logical_paths_in_text,
    _resolve_workspace_path,
    create_local_provider_from_env,
    effective_local_concurrency,
)
from farna.core.runtime_provider.process_sandbox import ProcessSandbox, SandboxExecutorUnavailableError, local_unsupported_controls
from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False, timeout=10)  # noqa: S603, S607 - fixed system tasklist argv
        return str(pid) in result.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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


class _FirstCallBlockingSandbox:
    def __init__(self) -> None:
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.calls: list[list[str]] = []

    async def discover(self) -> object:
        return None

    async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
        self.calls.append(list(command))
        if len(self.calls) == 1:
            self.first_started.set()
            await self.release_first.wait()
            return ExecResult(exit_code=0, stdout="first", stderr="")
        return ExecResult(exit_code=0, stdout="later", stderr="")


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

    async def test_timeout(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.runtime_provider.process_sandbox as ps_mod

        monkeypatch.setattr(ps_mod, "_COMMAND_TIMEOUT_GRACE_SECONDS", 0.0)
        ref = await provider.create_workspace(spec)
        try:
            result = await provider.exec_command(
                ref,
                [sys.executable, "-c", "import time; time.sleep(10)"],
                cmd_timeout=1,
            )
            assert result.exit_code == -1
            assert "timed out" in result.stderr
        finally:
            await provider.destroy_workspace(ref)

    async def test_exec_spawn_failure_reports_error(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _no_such_binary(*args: object, **kwargs: object) -> object:
            raise FileNotFoundError("no such binary")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_such_binary)
        ref = await provider.create_workspace(spec)
        try:
            # The OS-sandboxed contract fails CLOSED with a typed error (never
            # an unsandboxed fallback or a fabricated ExecResult).
            with pytest.raises(SandboxExecutorUnavailableError, match="could not be started"):
                await provider.exec_command(ref, ["definitely-not-a-binary"])
        finally:
            await provider.destroy_workspace(ref)

    async def test_exec_timeout_kills_process(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A timed-out command's process tree is torn down before the result returns.

        The child writes a readiness marker as its FIRST action, then sleeps far
        longer than the command timeout. The timing budget is deliberately wide
        (``cmd_timeout=5`` against a marker write that takes well under a second)
        so the two Python interpreter starts involved - the fake executor and
        the sandboxed child - can never consume the whole window on a loaded
        machine. A 1s budget made this test jitter-dependent: when the starts
        overran it the marker was never written and the child-survival assertion
        failed for a reason unrelated to the kill under test.
        """
        import farna.core.runtime_provider.process_sandbox as ps_mod

        monkeypatch.setattr(ps_mod, "_COMMAND_TIMEOUT_GRACE_SECONDS", 0.0)
        ref = await provider.create_workspace(spec)
        workspace = Path(provider._workspaces[ref])
        code = "import os,pathlib,time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(30)"
        try:
            result = await provider.exec_command(ref, [sys.executable, "-c", code], cmd_timeout=5)
            assert result.exit_code == -1
            assert "timed out" in result.stderr
            pid_file = workspace / "child.pid"
            assert await pid_file.exists(), "the sandboxed child never started inside the command-timeout window"
            child_pid = int((await pid_file.read_text(encoding="utf-8")).strip())
            assert not _pid_alive(child_pid), f"child process {child_pid} survived timeout kill"
        finally:
            await provider.destroy_workspace(ref)

    async def test_exec_generic_failure_kills_and_reports(self, spec: WorkspaceSpec) -> None:
        class _ExplodingSandbox:
            async def discover(self) -> object:
                return None

            async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
                raise RuntimeError("sandbox broke")

        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=_ExplodingSandbox())  # type: ignore[arg-type]
        ref = await provider.create_workspace(spec)
        try:
            result = await provider.exec_command(ref, [sys.executable, "-c", "print('x')"])
            assert result.exit_code == -1
            assert "Command execution failed" in result.stderr
            assert "sandbox broke" in result.stderr
        finally:
            await provider.destroy_workspace(ref)

    async def test_exec_cancellation_propagates(self, spec: WorkspaceSpec) -> None:
        class _CancellingSandbox:
            async def discover(self) -> object:
                return None

            async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
                raise asyncio.CancelledError

        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=_CancellingSandbox())  # type: ignore[arg-type]
        ref = await provider.create_workspace(spec)
        try:
            with pytest.raises(asyncio.CancelledError):
                await provider.exec_command(ref, [sys.executable, "-c", "import time; time.sleep(1)"])
        finally:
            await provider.destroy_workspace(ref)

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
        blocking = _BlockingSandbox()
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=blocking)  # type: ignore[arg-type]  # test double implements the sandbox protocol partially
        ref = await provider.create_workspace(spec)

        first = asyncio.create_task(provider.exec_command(ref, ["first"]))
        await blocking.started.wait()
        second = asyncio.create_task(provider.exec_command(ref, ["second"]))
        for _ in range(20):
            await asyncio.sleep(0)
        assert blocking.calls == 1
        assert not second.done()

        blocking.release.set()
        await asyncio.gather(first, second)
        assert blocking.calls == 2
        await provider.destroy_workspace(ref)

    async def test_concurrency_semaphore_is_process_wide_across_provider_instances(self, spec: WorkspaceSpec) -> None:
        """The bound is shared by every provider instance on this event loop.

        Each dispatch resolves its own LocalRuntimeProvider (a fresh hub, per
        provision disposal), so a per-instance semaphore would let N dispatches
        each run ``max_concurrency`` commands. Two independent instances with a
        limit of one must still run at most one command at a time.
        """

        blocking = _BlockingSandbox()
        first_provider = LocalRuntimeProvider(max_concurrency=1, sandbox=blocking)  # type: ignore[arg-type]  # test double implements the sandbox protocol partially
        second_provider = LocalRuntimeProvider(max_concurrency=1, sandbox=blocking)  # type: ignore[arg-type]  # test double implements the sandbox protocol partially
        first_ref = await first_provider.create_workspace(spec)
        second_ref = await second_provider.create_workspace(spec)
        first = asyncio.create_task(first_provider.exec_command(first_ref, ["first"]))
        second: asyncio.Task[ExecResult] | None = None
        try:
            await blocking.started.wait()
            second_started = asyncio.Event()

            async def _run_second() -> ExecResult:
                second_started.set()
                return await second_provider.exec_command(second_ref, ["second"])

            second = asyncio.create_task(_run_second())
            await asyncio.wait_for(second_started.wait(), timeout=5.0)
            for _ in range(20):
                await asyncio.sleep(0)
            assert blocking.calls == 1
            assert not second.done()
            blocking.release.set()
            await asyncio.gather(first, second)
            assert blocking.calls == 2
        finally:
            blocking.release.set()
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            await first_provider.destroy_workspace(first_ref)
            await second_provider.destroy_workspace(second_ref)

    async def test_queued_exec_abort_returns_promptly_without_running_or_holding_a_slot(self, spec: WorkspaceSpec) -> None:
        """A command queued behind the process-wide bound is abort-aware.

        With the limit at one and the slot held by a first command, a second
        streaming command waits for a slot. Killing it must end the wait
        promptly without running command two, and the slot must not leak: once
        the first finishes, a third command acquires the freed slot.
        """
        import farna.core.runtime_provider.local as local_mod

        sandbox = _FirstCallBlockingSandbox()
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=sandbox)  # type: ignore[arg-type]  # test double implements the sandbox protocol partially
        ref = await provider.create_workspace(spec)
        first_process = None
        queued_process = None
        third_process = None
        try:
            first_process = await provider.exec_command_stream(ref, ["first"], cmd_timeout=30)
            await sandbox.first_started.wait()
            queued_process = await provider.exec_command_stream(ref, ["second"], cmd_timeout=30)
            semaphore = local_mod._process_concurrency_semaphore(1)
            for _ in range(100):
                await asyncio.sleep(0)
                if semaphore._waiters:
                    break
            assert semaphore._waiters, "the second command never queued on the shared per-limit bound"
            assert sandbox.calls == [["first"]], f"the queued command ran while the slot was held: {sandbox.calls}"

            await asyncio.wait_for(queued_process.kill(), timeout=5.0)
            assert queued_process.done.is_set(), "killing a queued command did not resolve its handle promptly"
            assert queued_process.exit_code == -1
            assert sandbox.calls == [["first"]], f"the aborted queued command ran anyway: {sandbox.calls}"

            sandbox.release_first.set()
            first_chunks = [chunk async for chunk in first_process.chunks]
            assert first_process.exit_code == 0, f"the first command failed: {first_process.error}"
            _ = first_chunks
            third_process = await provider.exec_command_stream(ref, ["third"], cmd_timeout=30)
            third_chunks = [chunk async for chunk in third_process.chunks]
            assert third_process.exit_code == 0, f"the slot leaked after the aborted wait: {third_process.error}"
            assert sandbox.calls == [["first"], ["third"]]
            _ = third_chunks
        finally:
            sandbox.release_first.set()
            for process in (first_process, queued_process, third_process):
                if process is not None and not process.done.is_set():
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(process.kill(), timeout=5.0)
            await provider.destroy_workspace(ref)

    async def test_acquire_semaphore_or_abort_contracts(self) -> None:
        import farna.core.runtime_provider.local as local_mod

        semaphore = asyncio.Semaphore(1)
        assert await local_mod._acquire_semaphore_or_abort(semaphore, None) is True
        semaphore.release()

        pending_abort = asyncio.Event()
        assert await local_mod._acquire_semaphore_or_abort(semaphore, pending_abort) is True
        assert semaphore.locked()
        semaphore.release()

        pre_set_abort = asyncio.Event()
        pre_set_abort.set()
        assert await local_mod._acquire_semaphore_or_abort(semaphore, pre_set_abort) is False
        assert await local_mod._acquire_semaphore_or_abort(semaphore, None) is True
        semaphore.release()

    async def test_acquire_semaphore_or_abort_releases_slot_when_abort_races_acquire(self) -> None:
        import farna.core.runtime_provider.local as local_mod

        abort = asyncio.Event()

        class _AbortRacingSemaphore(asyncio.Semaphore):
            async def acquire(self) -> bool:
                result = await super().acquire()
                abort.set()
                return result

        racing = _AbortRacingSemaphore(1)
        assert await local_mod._acquire_semaphore_or_abort(racing, abort) is False
        assert not racing.locked(), "an acquire that completed with the abort set leaked its slot"

    async def test_acquire_semaphore_or_abort_releases_slot_when_cancelled_during_cleanup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.runtime_provider.local as local_mod

        semaphore = asyncio.Semaphore(1)
        abort = asyncio.Event()
        entered_gather = asyncio.Event()

        async def _blocking_gather(*_args: Any, **_kwargs: Any) -> Any:
            entered_gather.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(local_mod.asyncio, "gather", _blocking_gather)
        task = asyncio.create_task(local_mod._acquire_semaphore_or_abort(semaphore, abort))
        await asyncio.wait_for(entered_gather.wait(), timeout=5.0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert not semaphore.locked(), "cancellation during cleanup leaked the acquired slot"

    async def test_acquire_semaphore_or_abort_cancelled_while_queued_consumes_no_slot(self) -> None:
        import farna.core.runtime_provider.local as local_mod

        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        abort = asyncio.Event()
        waiter = asyncio.create_task(local_mod._acquire_semaphore_or_abort(semaphore, abort))
        try:
            for _ in range(20):
                await asyncio.sleep(0)
                if semaphore._waiters:
                    break
            assert semaphore._waiters, "the helper never queued on the held semaphore"
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
            assert semaphore.locked(), "cancellation released a slot it did not hold"
        finally:
            if not waiter.done():
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter
            semaphore.release()
        assert not semaphore.locked()

    async def test_exec_command_stream_buffers_output(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        process = await provider.exec_command_stream(ref, [sys.executable, "-c", "print('streamed')"], cmd_timeout=20)
        chunks = [chunk async for chunk in process.chunks]
        assert process.exit_code == 0
        assert any("streamed" in chunk.data for chunk in chunks)
        await provider.destroy_workspace(ref)

    async def test_exec_command_stream_kill_terminates_process_tree_and_waits(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        workspace = Path(provider._workspaces[ref])
        code = "import os,pathlib,time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
        try:
            process = await provider.exec_command_stream(ref, [sys.executable, "-c", code], cmd_timeout=60)
            pid_file = workspace / "child.pid"
            for _ in range(200):
                if await pid_file.exists():
                    break
                await asyncio.sleep(0.05)
            assert await pid_file.exists()
            child_pid = int((await pid_file.read_text(encoding="utf-8")).strip())
            assert _pid_alive(child_pid)
            await asyncio.wait_for(process.kill(), timeout=15.0)
            assert process.done.is_set()
            assert not _pid_alive(child_pid), f"child process {child_pid} survived ExecProcess.kill()"
        finally:
            await provider.destroy_workspace(ref)

    async def test_destroy_workspace_stops_a_live_streaming_writer(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        workspace_dir = provider._workspaces[ref]
        workspace = Path(workspace_dir)
        code = "import os,pathlib,time; pathlib.Path('writer.pid').write_text(str(os.getpid())); time.sleep(60)"
        process = await provider.exec_command_stream(ref, [sys.executable, "-c", code], cmd_timeout=60)
        pid_file = workspace / "writer.pid"
        for _ in range(200):
            if await pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert await pid_file.exists()
        child_pid = int((await pid_file.read_text(encoding="utf-8")).strip())
        await asyncio.wait_for(provider.destroy_workspace(ref), timeout=20.0)
        assert not _pid_alive(child_pid), f"live writer {child_pid} survived destroy_workspace"
        assert process.done.is_set()
        assert not await Path(workspace_dir).exists()


class TestSandboxShellSeam:
    async def test_node_shaped_command_works_with_space_and_non_ascii_workspace(
        self,
        tmp_path: Path,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.runtime_provider.local as local_mod
        from farna.core.pipeline_engine.node_runner import (
            _SANDBOX_LOG_PATH,
            _sandbox_command_argv_for_provider,
            _sandbox_map_exec_environment,
        )

        spaced_ws = tmp_path / "ws space \u00e9"
        spaced_ws.mkdir()

        def _fake_mkdtemp(*args: object, **kwargs: object) -> str:
            return str(spaced_ws)

        monkeypatch.setattr(local_mod.tempfile, "mkdtemp", _fake_mkdtemp)
        provider = LocalRuntimeProvider(max_concurrency=2, sandbox=make_fake_sandbox(tmp_path))
        ref = await provider.create_workspace(spec)
        workspace = FsPath(provider._workspaces[ref])
        try:
            await provider.write_file(ref, "/home/user/prompt.md", b"PRESEEDED_SPACE_PATH_PROMPT")
            (workspace / "schemas").mkdir()
            mapped_env = _sandbox_map_exec_environment(provider, ref, {"FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas"})
            if sys.platform == "win32":
                raw_command = 'type /home/user/prompt.md > output.json && if exist "%FARNA_CONTROL_SCHEMA_DIR%" (echo SCHEMA_OK>schema.txt) && echo NODE_OK'
            else:
                raw_command = 'cat /home/user/prompt.md > output.json && [ -d "$FARNA_CONTROL_SCHEMA_DIR" ] && echo SCHEMA_OK > schema.txt && echo NODE_OK'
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
            assert await provider.read_file(ref, "/home/user/output.json") == b"PRESEEDED_SPACE_PATH_PROMPT"
            schema_written = (await provider.read_file(ref, "/home/user/schema.txt")).decode("utf-8", errors="replace").strip()
            assert schema_written == "SCHEMA_OK"
            log_text = (await provider.read_file(ref, "/home/user/agent.log")).decode("utf-8", errors="replace")
            assert "NODE_OK" in log_text
        finally:
            await provider.destroy_workspace(ref)

    async def test_concurrent_commands_on_one_workspace_do_not_collide(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
    ) -> None:
        ref = await provider.create_workspace(spec)
        try:

            async def _run(name: str) -> int:
                raw = f"echo {name} > {name}.txt && echo {name}_DONE"
                argv = provider.sandbox_shell_argv(ref, raw, log_path=f"/home/user/{name}.log")
                process = await provider.exec_command_stream(ref, argv, cmd_timeout=20)
                _chunks = [chunk async for chunk in process.chunks]
                return process.exit_code if process.exit_code is not None else -1

            codes = await asyncio.gather(_run("alpha"), _run("beta"), _run("gamma"))
            assert codes == [0, 0, 0]
            for name in ("alpha", "beta", "gamma"):
                written = (await provider.read_file(ref, f"/home/user/{name}.txt")).decode("utf-8", errors="replace").strip()
                assert written == name
                log_text = (await provider.read_file(ref, f"/home/user/{name}.log")).decode("utf-8", errors="replace")
                assert f"{name}_DONE" in log_text
            assert not (FsPath(provider._workspaces[ref]) / ".farna-sandbox.cmd").exists()
        finally:
            await provider.destroy_workspace(ref)

    async def test_pre_existing_reparse_point_at_old_wrapper_name_is_ignored(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        tmp_path: Path,
    ) -> None:
        ref = await provider.create_workspace(spec)
        workspace = FsPath(provider._workspaces[ref])
        old_name = workspace / ".farna-sandbox.cmd"
        outside_dir = tmp_path / "outside-reparse-target"
        outside_dir.mkdir()
        sentinel = outside_dir / "sentinel.txt"
        sentinel.write_text("SENTINEL_UNCHANGED", encoding="utf-8")
        created_reparse = False
        try:
            if sys.platform == "win32":
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["cmd.exe", "/d", "/c", "mklink", "/J", str(old_name), str(outside_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=15,
                )
                created_reparse = result.returncode == 0 and old_name.exists()
            else:
                old_name.symlink_to(outside_dir, target_is_directory=True)
                created_reparse = old_name.exists() or old_name.is_symlink()
            assert created_reparse, "failed to create a reparse point at the old wrapper name"
            raw = "echo REPARSE_OK > reparse.txt && echo REPARSE_DONE"
            argv = provider.sandbox_shell_argv(ref, raw, log_path="/home/user/reparse.log")
            process = await provider.exec_command_stream(ref, argv, cmd_timeout=20)
            _chunks = [chunk async for chunk in process.chunks]
            assert process.exit_code == 0
            written = (await provider.read_file(ref, "/home/user/reparse.txt")).decode("utf-8", errors="replace").strip()
            assert written == "REPARSE_OK"
            assert sentinel.read_text(encoding="utf-8") == "SENTINEL_UNCHANGED"
            assert sorted(p.name for p in outside_dir.iterdir()) == ["sentinel.txt"]
        finally:
            if created_reparse:
                if sys.platform == "win32":
                    await asyncio.to_thread(
                        subprocess.run,
                        ["cmd.exe", "/d", "/c", "rmdir", str(old_name)],
                        capture_output=True,
                        check=False,
                        timeout=15,
                    )
                elif old_name.is_symlink() or old_name.exists():
                    old_name.unlink()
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

    async def test_parent_traversal_escape_is_rejected(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        try:
            for path in ("/home/user/../escape.txt", "/home/user/../../escape.txt", "../escape.txt"):
                with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
                    await provider.write_file(ref, path, b"nope")
                with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
                    await provider.read_file(ref, path)
            assert not await (Path(tempfile.gettempdir()) / "escape.txt").exists()
        finally:
            await provider.destroy_workspace(ref)

    async def test_existing_absolute_host_path_is_rejected(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        outside = Path(tempfile.gettempdir()) / f"far3279-outside-{uuid.uuid4().hex}.txt"
        await outside.write_text("OUTSIDE", encoding="utf-8")
        ref = await provider.create_workspace(spec)
        try:
            for path in (str(outside), "/etc/passwd"):
                with pytest.raises(RuntimeProviderError, match="outside the sandbox workspace"):
                    await provider.read_file(ref, path)
            with pytest.raises(RuntimeProviderError, match="outside the sandbox workspace"):
                await provider.write_file(ref, str(outside), b"WRITE")
            assert await outside.read_text(encoding="utf-8") == "OUTSIDE"
        finally:
            if await outside.exists():
                await outside.unlink()
            await provider.destroy_workspace(ref)

    async def test_symlink_target_outside_workspace_is_rejected(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, tmp_path: Path) -> None:
        ref = await provider.create_workspace(spec)
        workspace = Path(provider._workspaces[ref])
        outside = tmp_path / "symlink-outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        link = workspace / "link.txt"
        try:
            await link.symlink_to(str(outside))
        except (OSError, NotImplementedError) as exc:
            await provider.destroy_workspace(ref)
            pytest.skip(f"symlink creation not permitted on this host: {exc}")
        try:
            with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
                await provider.read_file(ref, "/home/user/link.txt")
            with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
                await provider.write_file(ref, "/home/user/link.txt", b"WRITE")
            with pytest.raises(RuntimeProviderError, match="escapes the sandbox workspace"):
                await provider.get_info(ref, "/home/user/link.txt")
            assert outside.read_text(encoding="utf-8") == "OUTSIDE"
        finally:
            if await link.exists() or await link.is_symlink():
                await link.unlink()
            await provider.destroy_workspace(ref)

    async def test_map_sandbox_env_maps_logical_paths_only(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        workspace = await Path(provider._workspaces[ref]).resolve()
        try:
            mapped = provider.map_sandbox_env(ref, {"FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas", "PLAIN": "/home/userish/x"})
            assert mapped["FARNA_CONTROL_SCHEMA_DIR"] == str(workspace / "schemas")
            assert mapped["PLAIN"] == "/home/userish/x"
        finally:
            await provider.destroy_workspace(ref)

    def test_resolve_workspace_path_rejects_nul_and_non_string(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeProviderError, match="Invalid workspace path"):
            _resolve_workspace_path(str(tmp_path), "/home/user/bad\x00name")
        with pytest.raises(RuntimeProviderError, match="Invalid workspace path"):
            _resolve_workspace_path(str(tmp_path), 123)  # type: ignore[arg-type]

    def test_resolve_workspace_path_maps_oserror_to_typed_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.runtime_provider.local as local_mod

        real_resolve = local_mod.Path.resolve
        calls = {"n": 0}

        def _resolve(self: Path, *args: object, **kwargs: object) -> Path:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("resolve failed")
            return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(local_mod.Path, "resolve", _resolve)
        with pytest.raises(RuntimeProviderError, match="could not be resolved"):
            _resolve_workspace_path(str(tmp_path), "file.txt")

    def test_map_logical_paths_in_text_handles_absent_and_present_home(self, tmp_path: Path) -> None:
        assert _map_logical_paths_in_text(str(tmp_path), "echo hi") == "echo hi"
        mapped = _map_logical_paths_in_text(str(tmp_path), "cat /home/user/prompt.md > out")
        assert "/home/user" not in mapped
        assert "prompt.md" in mapped
        # Unquoted references map to a quoted host path; already-quoted
        # references stay inside their existing quotes (no double quoting).
        spaced = tmp_path / "ws space"
        spaced.mkdir()
        win = _map_logical_paths_in_text(str(spaced), "type /home/user/prompt.md", platform="win32")
        assert win == f'type "{spaced.resolve()}\\prompt.md"'
        posix = _map_logical_paths_in_text(str(spaced), "cat /home/user/prompt.md", platform="linux")
        assert posix == f"cat '{spaced.resolve()}/prompt.md'"
        in_quotes_win = _map_logical_paths_in_text(str(spaced), 'type "/home/user/prompt.md"', platform="win32")
        assert in_quotes_win == f'type "{spaced.resolve()}\\prompt.md"'
        in_quotes_posix = _map_logical_paths_in_text(str(spaced), 'cat "/home/user/prompt.md"', platform="linux")
        escaped_posix_path = str(spaced.resolve()).replace("\\", "\\\\")
        assert in_quotes_posix == f'cat "{escaped_posix_path}/prompt.md"'
        single_quoted = _map_logical_paths_in_text(str(spaced), "cat '/home/user/prompt.md'", platform="linux")
        assert single_quoted == f"cat '{spaced.resolve()}/prompt.md'"
        # A lookalike path is not a reference; a quoted path containing a
        # single quote is escaped safely on POSIX.
        assert _map_logical_paths_in_text(str(tmp_path), "cat /home/userish/x", platform="linux") == "cat /home/userish/x"
        quote_dir = tmp_path / "it's"
        quote_dir.mkdir()
        escaped = _map_logical_paths_in_text(str(quote_dir), "cat /home/user/prompt.md", platform="linux")
        assert "it'\"'\"'s" in escaped


class TestCoverageEdgePaths:
    async def test_discover_delegates_to_sandbox(self, provider: LocalRuntimeProvider) -> None:
        info = await provider.discover()
        assert info.tier == "fake"

    def test_supports_image_ref_fallback(self, provider: LocalRuntimeProvider) -> None:
        class FakeProfile:
            image_ref = "python:3.12-slim"

        class E2bImageProfile:
            image_ref = "e2b-template"

        assert provider.supports(FakeProfile()) is True
        assert provider.supports(E2bImageProfile()) is False

    async def test_exec_command_stream_unknown_workspace(self, provider: LocalRuntimeProvider) -> None:
        with pytest.raises(ValueError, match="Unknown workspace"):
            await provider.exec_command_stream("nonexistent", ["echo", "hi"])

    async def test_exec_command_stream_records_executor_error(self, tmp_path: Path, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        monkeypatch.setenv("PATH", "")
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=ProcessSandbox(install_root=str(tmp_path / "nowhere")))
        ref = await provider.create_workspace(spec)
        try:
            process = await provider.exec_command_stream(ref, ["echo", "hi"])
            chunks = [chunk async for chunk in process.chunks]
            assert not chunks
            assert process.error is not None
            assert "No OS-sandbox executor" in process.error
            assert process.exit_code is None
        finally:
            await provider.destroy_workspace(ref)

    async def test_exec_command_stream_reports_unexpected_exception(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unexpectable exception surfaces as ``process.error``, never a hang.

        ``exec_command_stream`` runs the command on a background task and reports
        failures through the ``ExecProcess`` handle. A typed executor/provider
        error is its own branch; anything else (a bug in the sandbox seam, an
        unexpected ``OSError``) must still resolve the handle - mark it done,
        record the error, and leave ``exit_code`` at ``None`` - so a consumer
        waiting on ``done`` can never block forever. Driven through the provider's
        own ``_run_in_sandbox`` seam so the real handler runs.
        """

        async def _boom(*args: object, **kwargs: object) -> ExecResult:
            raise RuntimeError("stream boom")

        ref = await provider.create_workspace(spec)
        monkeypatch.setattr(provider, "_run_in_sandbox", _boom)
        try:
            process = await provider.exec_command_stream(ref, ["echo", "hi"])
            chunks = [chunk async for chunk in process.chunks]
            assert not chunks
            assert process.done.is_set()
            assert process.exit_code is None
            assert process.error == "RuntimeError: stream boom"
            # The active-run registry is released on every path, so a later
            # teardown cannot refuse to delete the workspace.
            assert not provider._active_runs.get(ref)
        finally:
            await provider.destroy_workspace(ref)

    async def test_destroy_workspace_refuses_when_active_command_never_terminates(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.runtime_provider.local as local_mod

        monkeypatch.setattr(local_mod, "_DESTROY_WAIT_TIMEOUT", 0.2)
        ref = await provider.create_workspace(spec)
        workspace_dir = provider._workspaces[ref]
        config = provider._configs[ref]
        abort = asyncio.Event()
        finished = asyncio.Event()
        provider._active_runs.setdefault(ref, set()).add((abort, finished))
        try:
            with pytest.raises(RuntimeProviderError, match="Refusing to delete workspace"):
                await provider.destroy_workspace(ref)
            assert abort.is_set()
            assert await Path(workspace_dir).exists()
            assert provider._workspaces.get(ref) == workspace_dir
            assert provider._configs.get(ref) == config
            assert (abort, finished) in provider._active_runs.get(ref, set())
            finished.set()
            await provider.destroy_workspace(ref)
            assert ref not in provider._workspaces
            assert ref not in provider._configs
            assert ref not in provider._active_runs
            assert not await Path(workspace_dir).exists()
        finally:
            finished.set()
            shutil.rmtree(workspace_dir, ignore_errors=True)

    async def test_close_destroys_open_workspaces(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        workspace_dir = provider._workspaces[ref]
        await provider.close()
        assert ref not in provider._workspaces
        assert not await Path(workspace_dir).exists()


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

    async def test_unsupported_control_rule_is_shared_with_profile_guard(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        try:
            # The profile-guard wrapper and apply_isolation call ONE owner;
            # git_credentials has a pre-check counterpart in both paths.
            assert local_unsupported_controls({"sandbox": {"git_credentials": "scoped"}}, "none") is not None
            with pytest.raises(ProviderCapabilityUnsupportedError, match="git credential"):
                await provider.apply_isolation(ref, spec, IsolationPolicy(git_credentials="scoped"))
        finally:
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

    async def test_create_workspace_clone_nonzero_exit_raises_and_cleans_up(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec, monkeypatch: pytest.MonkeyPatch) -> None:
        """A real non-zero git-clone result (exit 128) must fail closed, not yield an empty workspace."""
        spec.repo_url = "https://github.com/acme/missing-repo"
        rmtree = pytest.importorskip("unittest.mock").MagicMock()
        monkeypatch.setattr("farna.core.runtime_provider.local.shutil.rmtree", rmtree)

        async def _fake_run(workspace_dir: str, command: list[str], *, config: object, cmd_timeout: int | None = None) -> ExecResult:
            return ExecResult(exit_code=128, stdout="", stderr="fatal: repository not found")

        monkeypatch.setattr(provider, "_run_in_sandbox", _fake_run)
        with pytest.raises(LocalWorkspaceProvisioningError, match="exit 128") as excinfo:
            await provider.create_workspace(spec)
        assert "repository not found" in str(excinfo.value)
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


class TestNetworkPostureMapping:
    def test_only_explicit_outbound_allows_network(self, spec: WorkspaceSpec) -> None:
        from farna.core.runtime_provider.local import _config_from_spec

        spec.egress_policy = "outbound"
        assert _config_from_spec(spec).allow_network is True
        for deny_value in (None, "none", "deny_all", "deny", "bogus", "selected"):
            spec.egress_policy = deny_value
            assert _config_from_spec(spec).allow_network is False, f"{deny_value!r} must not allow network"
        # There is no metadata override that could diverge from the resolved
        # egress action — only the resolved spec policy decides.
        spec.egress_policy = "none"
        spec.workspace_metadata = {"farna.sandbox.allow_network": "true"}
        assert _config_from_spec(spec).allow_network is False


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

    def test_supports_no_hint(self, provider: LocalRuntimeProvider) -> None:
        class FakeProfile:
            provider_hint = ""
            image_ref = ""

        assert provider.supports(FakeProfile()) is True

    def test_create_local_provider_from_env_custom(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "10")
        p = create_local_provider_from_env()
        assert p._max_concurrency == 10

    def test_create_local_provider_from_env_invalid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "not-a-number")
        p = create_local_provider_from_env()
        assert p._max_concurrency == 2

    def test_resolve_max_local_concurrency_cases(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.local import resolve_max_local_concurrency

        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        try:
            monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
            assert resolve_max_local_concurrency() == 2
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "5")
            assert resolve_max_local_concurrency() == 5
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "0")
            assert resolve_max_local_concurrency() == 2
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "nope")
            assert resolve_max_local_concurrency() == 2
            monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)

            def _settings_unavailable() -> object:
                raise RuntimeError("settings unavailable")

            monkeypatch.setattr("farna.settings.get_settings", _settings_unavailable)
            assert resolve_max_local_concurrency() == 2
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")

    def test_resolve_precedence_override_env_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.local import resolve_max_local_concurrency

        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=7))
        try:
            assert resolve_max_local_concurrency() == 7
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "6")
            assert resolve_max_local_concurrency() == 6
            store.set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "5")
            assert resolve_max_local_concurrency() == 5
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")

    def test_resolve_invalid_override_falls_through_to_next_rung(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging
        from types import SimpleNamespace

        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.local import resolve_max_local_concurrency

        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=7))
        try:
            store.set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "lots")
            with caplog.at_level(logging.WARNING, logger="farna.core.runtime_provider.local"):
                assert resolve_max_local_concurrency() == 7
            assert any("runtime override" in record.getMessage() for record in caplog.records)
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "6")
            assert resolve_max_local_concurrency() == 6
            store.set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "0")
            assert resolve_max_local_concurrency() == 6
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")

    def test_resolve_invalid_env_falls_through_to_settings_or_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider.local import resolve_max_local_concurrency

        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        try:
            monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "nope")
            monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=7))
            assert resolve_max_local_concurrency() == 7

            monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=0))
            assert resolve_max_local_concurrency() == 2

            def _settings_down() -> object:
                raise RuntimeError("settings unavailable")

            monkeypatch.setattr("farna.settings.get_settings", _settings_down)
            assert resolve_max_local_concurrency() == 2
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")

    async def test_production_builders_follow_the_resolver_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace
        from typing import cast

        import farna.core.runtime_provider.local as local_mod
        from farna.api.routes.environment_profiles import _get_hub
        from farna.core.bundled_runner.runner_dispatch import _build_dispatch_hub_provider
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider import build_hub
        from farna.core.runtime_provider.hub import RuntimeProviderHub

        for env_name in (
            "FARNA_CONTROL_E2B_API_KEY",
            "FARNA_CONTROL_DOCKER_HOST",
            "DOCKER_HOST",
            "FARNA_CONTROL_KUBERNETES_ENABLED",
        ):
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=2))
        monkeypatch.setattr(local_mod, "resolve_max_local_concurrency", lambda: 9)
        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        hubs: list[RuntimeProviderHub] = []
        try:
            hub = build_hub()
            hubs.append(hub)
            route_hub = _get_hub()
            hubs.append(route_hub)
            dispatch_hub, dispatch_provider = await _build_dispatch_hub_provider(SimpleNamespace(provider_type="local"))
            hubs.append(dispatch_hub)
            providers = [
                cast(LocalRuntimeProvider, hub.get("local")),
                cast(LocalRuntimeProvider, route_hub.get("local")),
                cast(LocalRuntimeProvider, dispatch_provider),
                create_local_provider_from_env(),
            ]
            assert [provider._max_concurrency for provider in providers] == [9, 9, 9, 9]
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
            for created_hub in hubs:
                await created_hub.aclose()

    async def test_production_builders_share_the_resolved_limit_and_semaphore(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace
        from typing import cast

        from farna.api.routes.environment_profiles import _get_hub
        from farna.core.bundled_runner.runner_dispatch import _build_dispatch_hub_provider
        from farna.core.runtime_config.store import get_runtime_config_store
        from farna.core.runtime_provider import build_hub
        from farna.core.runtime_provider.hub import RuntimeProviderHub
        from farna.core.runtime_provider.local import _process_concurrency_semaphore, resolve_max_local_concurrency

        for env_name in (
            "FARNA_CONTROL_E2B_API_KEY",
            "FARNA_CONTROL_DOCKER_HOST",
            "DOCKER_HOST",
            "FARNA_CONTROL_KUBERNETES_ENABLED",
        ):
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
        monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(max_local_concurrency=7))
        store = get_runtime_config_store()
        store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
        store.set_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "not-a-number")
        hubs: list[RuntimeProviderHub] = []
        try:
            assert resolve_max_local_concurrency() == 7
            hub = build_hub()
            hubs.append(hub)
            route_hub = _get_hub()
            hubs.append(route_hub)
            dispatch_hub, dispatch_provider = await _build_dispatch_hub_provider(SimpleNamespace(provider_type="local"))
            hubs.append(dispatch_hub)
            providers = [
                cast(LocalRuntimeProvider, hub.get("local")),
                cast(LocalRuntimeProvider, route_hub.get("local")),
                cast(LocalRuntimeProvider, dispatch_provider),
                create_local_provider_from_env(),
            ]
            assert [provider._max_concurrency for provider in providers] == [7, 7, 7, 7]
            semaphores = {id(_process_concurrency_semaphore(provider._max_concurrency)) for provider in providers}
            assert len(semaphores) == 1
            assert _process_concurrency_semaphore(7) is not _process_concurrency_semaphore(8)
        finally:
            store.clear_override("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY")
            for created_hub in hubs:
                await created_hub.aclose()


class TestEffectiveLocalConcurrency:
    def test_no_worker_env_returns_total_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
        monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)
        assert effective_local_concurrency(5) == 5

    def test_count_env_without_index_uses_floor_share(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
        monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)
        assert effective_local_concurrency(2) == 1
        assert effective_local_concurrency(3) == 1
        assert effective_local_concurrency(4) == 2

    def test_explicit_worker_count_without_index_uses_floor_share(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)
        assert effective_local_concurrency(2, worker_count=2) == 1
        assert effective_local_concurrency(3, worker_count=2) == 1
        assert effective_local_concurrency(4, worker_count=2) == 2

    def test_blank_index_env_uses_floor_share(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
        monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "   ")
        assert effective_local_concurrency(3) == 1

    def test_settings_saq_runs_worker_count_bounds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pydantic import ValidationError

        from farna.settings import Settings

        monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
        base = {
            "database_url": "postgresql+asyncpg://localhost/test",
            "secret_key": "a" * 32,
            "fernet_key": "x" * 32,
        }
        assert Settings(**{**base, "SAQ_RUNS_WORKER_COUNT": "1"}).saq_runs_worker_count == 1
        assert Settings(**{**base, "SAQ_RUNS_WORKER_COUNT": "4"}).saq_runs_worker_count == 4
        with pytest.raises(ValidationError):
            Settings(**{**base, "SAQ_RUNS_WORKER_COUNT": "0"})
        with pytest.raises(ValidationError):
            Settings(**{**base, "SAQ_RUNS_WORKER_COUNT": "5"})

    def test_total_two_split_across_two_workers(self) -> None:
        assert effective_local_concurrency(2, worker_count=2, worker_index=0) == 1
        assert effective_local_concurrency(2, worker_count=2, worker_index=1) == 1

    def test_total_four_split_across_two_workers(self) -> None:
        assert effective_local_concurrency(4, worker_count=2, worker_index=0) == 2
        assert effective_local_concurrency(4, worker_count=2, worker_index=1) == 2

    def test_total_three_split_across_two_workers_remainder_to_first(self) -> None:
        assert effective_local_concurrency(3, worker_count=2, worker_index=0) == 2
        assert effective_local_concurrency(3, worker_count=2, worker_index=1) == 1

    def test_total_below_worker_count_clamps_to_one_per_worker(self) -> None:
        assert effective_local_concurrency(1, worker_count=4, worker_index=0) == 1
        assert effective_local_concurrency(1, worker_count=4, worker_index=1) == 1
        assert effective_local_concurrency(1, worker_count=4, worker_index=2) == 1
        assert effective_local_concurrency(1, worker_count=4, worker_index=3) == 1
        assert effective_local_concurrency(2, worker_count=3, worker_index=2) == 1

    def test_invalid_env_values_fall_back_safely(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "not-a-number")
        monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "bad")
        assert effective_local_concurrency(5) == 5

        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
        monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "bad")
        assert effective_local_concurrency(3) == 2

        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "-2")
        assert effective_local_concurrency(4) == 4

    def test_out_of_range_index_falls_back_to_first_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
        monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "9")
        assert effective_local_concurrency(3) == 2

    def test_create_local_provider_splits_env_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "2")
        monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
        monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "1")
        p = create_local_provider_from_env()
        assert p._max_concurrency == 1

    def test_create_local_provider_default_env_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
        monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)
        monkeypatch.setenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "4")
        p = create_local_provider_from_env()
        assert p._max_concurrency == 4


class TestPathRewriteEdges:
    def test_boundary_and_bare_home_reference(self, tmp_path: Path) -> None:
        import shlex

        ws = tmp_path / "ws"
        ws.mkdir()
        resolved = str(ws.resolve())
        # A /home/user preceded by a path character is not a standalone reference.
        assert _map_logical_paths_in_text(resolved, "cat /x/home/user/y", platform="linux") == "cat /x/home/user/y"
        assert _map_logical_paths_in_text(resolved, "cat //home/user/y", platform="linux") == "cat //home/user/y"
        # A bare /home/user reference maps to the workspace itself (empty suffix).
        assert _map_logical_paths_in_text(resolved, "cd /home/user", platform="linux") == f"cd {shlex.quote(resolved)}"
        assert _map_logical_paths_in_text(resolved, "cd /home/user", platform="win32") == f'cd "{resolved}"'

    def test_posix_double_quoted_backslash_and_unterminated_quote(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        resolved = str(ws.resolve())
        # Inside double quotes a backslash escapes the next character (stay quoted).
        mapped = _map_logical_paths_in_text(resolved, 'echo "a\\"b /home/user/x"', platform="linux")
        assert "/home/user" not in mapped
        assert mapped.startswith('echo "a\\"b ')
        # A trailing backslash in an unterminated double quote is emitted verbatim.
        unterminated = _map_logical_paths_in_text(resolved, 'echo "abc\\', platform="linux")
        assert unterminated == 'echo "abc\\'


class TestFileIoErrorBranches:
    async def test_read_file_oserror_becomes_typed(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.runtime_provider.local as local_mod

        ref = await provider.create_workspace(spec)
        try:

            def _boom(path: str) -> bytes:
                raise OSError("read denied")

            monkeypatch.setattr(local_mod, "_read_bytes", _boom)
            with pytest.raises(RuntimeProviderError, match="read_file failed"):
                await provider.read_file(ref, "/home/user/x")
        finally:
            await provider.destroy_workspace(ref)

    async def test_write_file_oserror_becomes_typed(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.runtime_provider.local as local_mod

        ref = await provider.create_workspace(spec)
        try:

            def _boom(path: str, data: bytes) -> None:
                raise OSError("write denied")

            monkeypatch.setattr(local_mod, "_write_bytes", _boom)
            with pytest.raises(RuntimeProviderError, match="write_file failed"):
                await provider.write_file(ref, "/home/user/x", b"data")
        finally:
            await provider.destroy_workspace(ref)

    async def test_list_files_missing_directory_becomes_typed(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
    ) -> None:
        ref = await provider.create_workspace(spec)
        try:
            with pytest.raises(RuntimeProviderError, match="list_files failed"):
                await provider.list_files(ref, "/home/user/no-such-dir")
        finally:
            await provider.destroy_workspace(ref)

    async def test_get_info_missing_path_becomes_typed(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
    ) -> None:
        ref = await provider.create_workspace(spec)
        try:
            with pytest.raises(RuntimeProviderError, match="get_info failed"):
                await provider.get_info(ref, "/home/user/no-such-file")
        finally:
            await provider.destroy_workspace(ref)


class TestReadLogTail:
    async def test_missing_log_returns_empty(self, provider: LocalRuntimeProvider, spec: WorkspaceSpec) -> None:
        ref = await provider.create_workspace(spec)
        try:
            assert not await provider.read_log_tail(ref, max_bytes=100)
        finally:
            await provider.destroy_workspace(ref)

    async def test_returns_newest_max_bytes_and_non_positive_is_empty(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
    ) -> None:
        ref = await provider.create_workspace(spec)
        try:
            await provider.write_file(ref, "/home/user/agent.log", b"0123456789")
            assert await provider.read_log_tail(ref, max_bytes=4) == b"6789"
            assert not await provider.read_log_tail(ref, max_bytes=0)
            assert not await provider.read_log_tail(ref, max_bytes=-1)
        finally:
            await provider.destroy_workspace(ref)

    async def test_oserror_becomes_typed(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.runtime_provider.local as local_mod

        ref = await provider.create_workspace(spec)
        try:

            def _boom(path: str) -> bytes:
                raise PermissionError("read denied")

            monkeypatch.setattr(local_mod, "_read_bytes", _boom)
            with pytest.raises(RuntimeProviderError, match="read_log_tail failed"):
                await provider.read_log_tail(ref, max_bytes=10)
        finally:
            await provider.destroy_workspace(ref)

    async def test_unknown_workspace_raises(self, provider: LocalRuntimeProvider) -> None:
        with pytest.raises(ValueError, match="Unknown workspace"):
            await provider.read_log_tail("nonexistent", max_bytes=10)


class TestCloseAndExecErrorPropagation:
    async def test_close_logs_destroy_failure(
        self,
        provider: LocalRuntimeProvider,
        spec: WorkspaceSpec,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        ref = await provider.create_workspace(spec)
        workspace_dir = provider._workspaces[ref]

        async def _failing_destroy(provider_ref: str) -> None:
            raise RuntimeError("cannot destroy")

        try:
            monkeypatch.setattr(provider, "destroy_workspace", _failing_destroy)
            with caplog.at_level("ERROR", logger="farna.core.runtime_provider.local"):
                await provider.close()
            assert "Failed to remove workspace" in caplog.text
            assert "during close()" in caplog.text
        finally:
            shutil.rmtree(workspace_dir, ignore_errors=True)

    async def test_exec_propagates_runtime_provider_error_unwrapped(self, spec: WorkspaceSpec) -> None:
        class _FailingSandbox:
            async def discover(self) -> object:
                return None

            async def run(self, policy: object, command: list[str], *, container_id: str) -> ExecResult:
                raise RuntimeProviderError("sandbox refused")

        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=_FailingSandbox())  # type: ignore[arg-type]
        ref = await provider.create_workspace(spec)
        try:
            with pytest.raises(RuntimeProviderError, match="sandbox refused"):
                await provider.exec_command(ref, ["echo", "hi"])
        finally:
            await provider.destroy_workspace(ref)


class TestSandboxShellPlatformMatrix:
    @pytest.mark.parametrize("platform", ["win32", "linux"])
    async def test_shell_argv_follows_injected_platform(
        self,
        tmp_path: Path,
        spec: WorkspaceSpec,
        platform: str,
    ) -> None:
        provider = LocalRuntimeProvider(max_concurrency=1, sandbox=make_fake_sandbox(tmp_path), platform=platform)
        ref = await provider.create_workspace(spec)
        try:
            argv = provider.sandbox_shell_argv(ref, "echo /home/user/prompt.md", log_path="/home/user/agent.log")
            joined = " ".join(argv)
            assert "/home/user" not in joined
            assert "2>&1" in joined
            if platform == "win32":
                assert argv[0] == "cmd.exe"
                assert argv[1:4] == ["/d", "/s", "/c"]
                assert "prompt.md" in argv[4]
            else:
                assert argv[0] in {shutil.which("bash"), "/bin/bash", "/bin/sh"}
                assert argv[1] == "-c"
                assert "agent.log" in argv[2]
            # No log path means no output redirect in the script.
            plain = provider.sandbox_shell_argv(ref, "echo hi", log_path=None)
            plain_script = plain[4] if platform == "win32" else plain[2]
            assert "2>&1" not in plain_script
        finally:
            await provider.destroy_workspace(ref)

    def test_posix_shell_selection_branches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.runtime_provider.local as local_mod

        class _FakePath:
            def __init__(self, exists: bool) -> None:
                self._exists = exists

            def exists(self) -> bool:
                return self._exists

        monkeypatch.setattr(local_mod.shutil, "which", lambda name: "/usr/bin/bash")
        assert local_mod._build_posix_shell_argv("echo hi", None)[0] == "/usr/bin/bash"

        monkeypatch.setattr(local_mod.shutil, "which", lambda name: None)
        monkeypatch.setattr(local_mod, "Path", lambda value: _FakePath(exists=True))
        bash = local_mod._build_posix_shell_argv("echo hi", None)
        assert bash == ["/bin/bash", "-c", "echo hi"]

        monkeypatch.setattr(local_mod, "Path", lambda value: _FakePath(exists=False))
        sh = local_mod._build_posix_shell_argv("echo hi", "/home/user/agent.log")
        assert sh[0] == "/bin/sh"
        assert sh[1] == "-c"
        assert "/home/user/agent.log" in sh[2]
        assert "2>&1" in sh[2]
