"""ProcessSandbox adapter tests: policy construction, fail-closed, and real proofs.

Pure/contract tests run everywhere (the fake executor in ``_fake_executor`` is the
CI path). The ``TestRealMxcExecutor`` class runs against the pinned v1.0.0
``wxc-exec.exe`` when it is present on this host and skips otherwise — it is
local evidence, never a network-dependent CI test.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from farna.core.runtime_provider import RuntimeProviderError, WorkspaceSpec
from farna.core.runtime_provider import process_sandbox as _ps_module
from farna.core.runtime_provider.local import LocalRuntimeProvider
from farna.core.runtime_provider.process_sandbox import (
    LOCAL_SANDBOX_ENGINE,
    LocalSandboxConfigError,
    ProcessSandbox,
    SandboxExecutorInfo,
    SandboxExecutorUnavailableError,
    SandboxPolicy,
    build_sandbox_request,
    discover_executor,
    local_unsupported_controls,
    require_local_sandbox_setting,
    resolve_mxc_executor,
)
from tests.unit.core.runtime_provider._fake_executor import make_fake_sandbox


def _clear_cache() -> None:
    """Clear the process-wide discovery cache between tests (module-private)."""
    _ps_module._DISCOVERY_CACHE.clear()


#: The real executor is resolved from the environment (never hardcoded); the
#: real-executor proofs skip when it is not supplied so CI is not host-bound.
REAL_EXECUTOR = os.environ.get("FARNA_CONTROL_MXC_EXECUTOR", "").strip()
_REAL_PRESENT = bool(REAL_EXECUTOR) and Path(REAL_EXECUTOR).exists()


def _pid_alive(pid: int) -> bool:
    """Cross-platform: True when a process with *pid* currently exists."""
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


def _env_keys(request: dict[str, object]) -> set[str]:
    process = request["process"]
    assert isinstance(process, dict)
    entries = process["env"]
    assert isinstance(entries, list)
    return {entry.split("=", 1)[0] for entry in entries}


class TestRequestConstruction:
    def test_network_denied_by_default_via_empty_capabilities(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hi"], container_id="t")
        assert request["version"] == "1.0.0"
        if sys.platform == "win32":
            assert not request["processContainer"]["capabilities"]
            assert request["containment"] == "processcontainer"
        else:
            assert request["network"]["egress"]["default"] == "deny"

    def test_allow_network_adds_internet_capability(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path), allow_network=True), ["cmd", "/c", "echo hi"], container_id="t")
        if sys.platform == "win32":
            assert request["processContainer"]["capabilities"] == ["internetClient"]
        else:
            assert request["network"]["egress"]["default"] == "allow"

    def test_filesystem_grants_workspace_and_readonly_paths(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        tools = tmp_path / "tools"
        tools.mkdir()
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(ws), readonly_paths=(str(tools),)), ["cmd", "/c", "echo hi"], container_id="t")
        filesystem = request["filesystem"]
        assert str(ws.resolve()) in filesystem["readwritePaths"]
        assert str(tools.resolve()) in filesystem["readonlyPaths"]

    def test_env_excludes_seeded_secrets(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FERNET_KEY", "SEEDED_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hi"], container_id="t")
        keys = _env_keys(request)
        assert "FERNET_KEY" not in keys
        assert "DATABASE_URL" not in keys

    def test_env_includes_windows_presence_requirements(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hi"], container_id="t")
        if sys.platform == "win32":
            keys = _env_keys(request)
            assert "SYSTEMROOT" in keys
            assert "LOCALAPPDATA" in keys

    def test_env_includes_explicit_extra_env(self, tmp_path: Path) -> None:
        policy = SandboxPolicy(workspace_dir=str(tmp_path), extra_env=(("OPENCODE_API_KEY", "abc"),))
        request = build_sandbox_request(policy, ["cmd", "/c", "echo hi"], container_id="t")
        assert "OPENCODE_API_KEY" in _env_keys(request)

    def test_empty_command_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="non-empty command"):
            build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), [], container_id="t")


class TestLocalSandboxConfig:
    def test_missing_setting_rejected(self) -> None:
        with pytest.raises(LocalSandboxConfigError, match="must declare an OS sandbox"):
            require_local_sandbox_setting({})

    def test_wrong_engine_rejected(self) -> None:
        with pytest.raises(LocalSandboxConfigError, match="Unsupported local sandbox engine"):
            require_local_sandbox_setting({"sandbox": {"engine": "docker"}})

    def test_mxc_engine_accepted(self) -> None:
        assert require_local_sandbox_setting({"sandbox": {"engine": "mxc"}}) == LOCAL_SANDBOX_ENGINE

    def test_bare_string_engine_accepted(self) -> None:
        assert require_local_sandbox_setting({"sandbox": "mxc"}) == LOCAL_SANDBOX_ENGINE

    def test_unsupported_controls_flagged(self) -> None:
        assert local_unsupported_controls({"sandbox": {"egress_allowlist": ["x"]}}, None) is not None
        assert local_unsupported_controls({"sandbox": {"read_only": True}}, None) is not None
        assert local_unsupported_controls({"sandbox": {"git_credentials": "scoped"}}, None) is not None
        assert local_unsupported_controls({}, "selected") is not None
        assert local_unsupported_controls({"sandbox": {"engine": "mxc"}}, "outbound") is None
        assert local_unsupported_controls({"sandbox": {"engine": "mxc"}}, "none") is None


class TestExecutorResolution:
    def test_explicit_env_path_returned(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_text("x", encoding="utf-8")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        assert resolve_mxc_executor() == str(fake)

    def test_missing_executor_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        monkeypatch.setenv("PATH", "")
        assert resolve_mxc_executor(install_root=str(tmp_path / "nowhere")) is None

    async def test_discover_fails_closed_when_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        monkeypatch.setenv("PATH", "")
        _clear_cache()
        with pytest.raises(SandboxExecutorUnavailableError, match="No OS-sandbox executor"):
            await discover_executor(install_root=str(tmp_path / "nowhere"))

    async def test_discover_fails_closed_when_unusable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bogus = tmp_path / "not-executable.bin"
        bogus.write_text("not a program", encoding="utf-8")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(bogus))
        _clear_cache()
        with pytest.raises(SandboxExecutorUnavailableError):
            await discover_executor()


class TestFakeExecutorContract:
    """Cross-platform contract: what the adapter SENDS, without a real sandbox."""

    async def test_discovery_reports_the_fake_tier(self, tmp_path: Path) -> None:
        sandbox = make_fake_sandbox(tmp_path)
        info = await sandbox.discover()
        assert info.tier == "fake"

    async def test_run_executes_command_and_returns_output(self, tmp_path: Path) -> None:
        sandbox = make_fake_sandbox(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        result = await sandbox.run(SandboxPolicy(workspace_dir=str(ws)), [sys.executable, "-c", "print('fake-ok')"], container_id="c")
        assert result.exit_code == 0
        assert "fake-ok" in result.stdout

    async def test_child_gets_only_the_allowlist_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        sandbox = make_fake_sandbox(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        result = await sandbox.run(
            SandboxPolicy(workspace_dir=str(ws)),
            [sys.executable, "-c", "import os; print('FERNET_KEY' in os.environ)"],
            container_id="c",
        )
        assert "False" in result.stdout


class TestStatusAndEdges:
    async def test_local_runner_status_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _ok(**kwargs: object) -> object:
            return _ps_module.SandboxExecutorInfo(path="wxc-exec.exe", tier="appcontainer-dacl", needs_dacl_augmentation=True)

        monkeypatch.setattr(_ps_module, "discover_executor", _ok)
        status = await _ps_module.local_runner_status()
        assert status.state == "available"
        assert status.tier == "appcontainer-dacl"

    async def test_local_runner_status_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _missing(**kwargs: object) -> object:
            raise SandboxExecutorUnavailableError("No OS-sandbox executor found on this host", reason="missing")

        monkeypatch.setattr(_ps_module, "discover_executor", _missing)
        status = await _ps_module.local_runner_status()
        assert status.state == "executor_missing"

    async def test_local_runner_status_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _unusable(**kwargs: object) -> object:
            raise SandboxExecutorUnavailableError("probe exited 1: broken", reason="unusable")

        monkeypatch.setattr(_ps_module, "discover_executor", _unusable)
        status = await _ps_module.local_runner_status()
        assert status.state == "executor_unusable"

    def test_peek_discovery_cache_reports_current_executor_entry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"executor-bytes")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        key, _ = _ps_module._cache_key_for(str(fake))
        assert len(key) == 3
        info = SandboxExecutorInfo(path=str(fake), tier="t", needs_dacl_augmentation=False)
        _ps_module._DISCOVERY_CACHE[key] = _ps_module._DiscoveryCacheEntry(info=info, stored_at=time.monotonic())
        try:
            assert _ps_module.peek_discovery_cache() is info
        finally:
            _clear_cache()

    def test_peek_discovery_cache_expired_entry_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"executor-bytes")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        key, _ = _ps_module._cache_key_for(str(fake))
        info = SandboxExecutorInfo(path=str(fake), tier="t", needs_dacl_augmentation=False)
        stale_at = time.monotonic() - _ps_module._DISCOVERY_CACHE_TTL_SECONDS - 1.0
        _ps_module._DISCOVERY_CACHE[key] = _ps_module._DiscoveryCacheEntry(info=info, stored_at=stale_at)
        try:
            assert _ps_module.peek_discovery_cache() is None
        finally:
            _clear_cache()

    def test_peek_discovery_cache_ignores_another_executors_entry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = tmp_path / "first.exe"
        second = tmp_path / "second.exe"
        first.write_bytes(b"one")
        second.write_bytes(b"two-different-size")
        _clear_cache()
        key, _ = _ps_module._cache_key_for(str(first))
        info = SandboxExecutorInfo(path=str(first), tier="t", needs_dacl_augmentation=False)
        _ps_module._DISCOVERY_CACHE[key] = _ps_module._DiscoveryCacheEntry(info=info, stored_at=time.monotonic())
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(second))
        try:
            assert _ps_module.peek_discovery_cache() is None
        finally:
            _clear_cache()

    async def test_discovery_cache_key_includes_size_and_reprobes_after_ttl(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"one")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        calls: list[str] = []

        async def _probe(executor: str) -> dict[str, object]:
            calls.append(executor)
            return {"tier": "fake", "needsDaclAugmentation": False, "warnings": [], "probes": {}}

        monkeypatch.setattr(_ps_module, "_run_probe", _probe)
        first = await discover_executor()
        second = await discover_executor()
        assert len(calls) == 1
        assert first is second
        # Size change invalidates the cache key.
        fake.write_bytes(b"one-plus-more-bytes")
        third = await discover_executor()
        assert len(calls) == 2
        assert third is not first
        # Expiry invalidates even an unchanged entry.
        monkeypatch.setattr(_ps_module, "_DISCOVERY_CACHE_TTL_SECONDS", -1.0)
        await discover_executor()
        assert len(calls) == 3
        _clear_cache()

    def test_peek_discovery_cache_empty_is_none(self) -> None:
        _clear_cache()
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", "")
        monkeypatch.delenv(_ps_module.MXC_INSTALL_ROOT_ENV, raising=False)
        monkeypatch.setenv("PATH", "")
        try:
            assert _ps_module.peek_discovery_cache() is None
        finally:
            monkeypatch.undo()

    def test_peek_discovery_cache_missing_explicit_executor_is_none(self, tmp_path: Path) -> None:
        assert _ps_module.peek_discovery_cache(str(tmp_path / "missing-executor.bin")) is None

    async def test_discover_without_cache_always_probes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"one")
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        calls: list[str] = []

        async def _probe(executor: str) -> dict[str, object]:
            calls.append(executor)
            return {"tier": "fake"}

        monkeypatch.setattr(_ps_module, "_run_probe", _probe)
        await discover_executor(use_cache=False)
        await discover_executor(use_cache=False)
        assert len(calls) == 2
        _clear_cache()

    def test_summary_reports_dacl_augmentation(self) -> None:
        info = SandboxExecutorInfo(path="wxc-exec.exe", tier=None, needs_dacl_augmentation=True)
        summary = info.summary()
        assert "tier=unknown" in summary
        assert "DACL" in summary
        plain = SandboxExecutorInfo(path="wxc-exec.exe", tier="t", needs_dacl_augmentation=False).summary()
        assert "DACL" not in plain

    def test_unsupported_platform_containment_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_ps_module.sys, "platform", "sunos")
        with pytest.raises(SandboxExecutorUnavailableError, match="not supported on platform") as excinfo:
            _ps_module._platform_containment()
        assert excinfo.value.reason == "unusable"

    def test_resolve_returns_none_without_platform_executor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_ps_module.MXC_EXECUTOR_ENV, raising=False)
        monkeypatch.setattr(_ps_module, "platform_executor_name", lambda: None)
        assert resolve_mxc_executor() is None

    def test_build_environment_non_windows_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        env = _ps_module._build_environment(SandboxPolicy(workspace_dir=str(tmp_path)))
        assert isinstance(env, list)

    def test_stat_executor_oserror_raises_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        class _StatDeniedPath:
            def __init__(self, path: object) -> None:
                self._path = path

            def exists(self) -> bool:
                return True

            def stat(self) -> object:
                raise OSError("denied")

            def resolve(self) -> Path:
                return Path(str(self._path))

        monkeypatch.setattr(_ps_module, "Path", _StatDeniedPath)
        with pytest.raises(SandboxExecutorUnavailableError, match="cannot be stat'd") as excinfo:
            _ps_module._stat_executor(str(tmp_path / "exec.bin"))
        assert excinfo.value.reason == "unusable"

    def test_stat_executor_missing_raises_typed(self, tmp_path: Path) -> None:
        with pytest.raises(SandboxExecutorUnavailableError, match="does not exist") as excinfo:
            _ps_module._stat_executor(str(tmp_path / "nope.bin"))
        assert excinfo.value.reason == "missing"

    async def test_run_start_failure_raises_typed(self, tmp_path: Path) -> None:
        sandbox = ProcessSandbox(executor_argv=[str(tmp_path / "no-such-executor.exe")])
        with pytest.raises(SandboxExecutorUnavailableError):
            await sandbox.run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hi"], container_id="c")

    def test_command_line_quotes_tokens_with_spaces(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hello world"], container_id="c")
        assert request["process"]["commandLine"] == _ps_module._join_command(["cmd", "/c", "echo hello world"])

    def test_single_token_command_line_is_verbatim(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["solo-command"], container_id="c")
        assert request["process"]["commandLine"] == "solo-command"

    def test_windows_quoting_handles_spaces_quotes_trailing_backslashes(self) -> None:
        assert _ps_module._quote_windows_arg("plain") == "plain"
        assert _ps_module._quote_windows_arg("hello world") == '"hello world"'
        assert _ps_module._quote_windows_arg(r"a\"b") == r'"a\\\"b"'
        assert _ps_module._quote_windows_arg("C:\\dir with space\\") == r'"C:\dir with space\\"'
        assert _ps_module._quote_windows_arg("trail\\") == "trail\\"
        assert _ps_module._join_command_windows(["exe", "a b", 'q"uote', "trail dir\\"]) == r'exe "a b" "q\"uote" "trail dir\\"'

    def test_posix_quoting_handles_metacharacters_and_quotes(self) -> None:
        tokens = ["echo", "a b", "it's", "x; rm -rf /", "$HOME", 'a"b', "C:\\dir\\", "safe/word-1"]
        joined = _ps_module._join_command_posix(tokens)
        assert joined == "echo 'a b' 'it'\\''s' 'x; rm -rf /' '$HOME' 'a\"b' 'C:\\dir\\' safe/word-1"
        # POSIX join is chosen for non-Windows platforms.
        assert _ps_module._join_command(tokens, platform="linux") == joined

    def test_unknown_egress_never_maps_to_allow(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path), allow_network=False), ["cmd", "/c", "echo hi"], container_id="c")
        if sys.platform == "win32":
            assert not request["processContainer"]["capabilities"]
        else:
            assert request["network"]["egress"]["default"] == "deny"


class TestProbeAndRunEdgeCases:
    class _FakeProc:
        def __init__(self, *, returncode: int | None, stdout: bytes = b"", stderr: bytes = b"") -> None:
            self.returncode = returncode
            self.pid: int | None = None
            self._stdout = stdout
            self._stderr = stderr

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._stdout, self._stderr

        def kill(self) -> None:
            return None

        async def wait(self) -> int:
            return self.returncode

    async def test_probe_start_failure_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _boom(*args: object, **kwargs: object) -> object:
            raise OSError("cannot spawn")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _boom)
        with pytest.raises(SandboxExecutorUnavailableError, match="could not be started") as excinfo:
            await _ps_module._run_probe("missing-exec")
        assert excinfo.value.reason == "unusable"

    async def test_probe_nonzero_exit_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=1, stderr=b"boom")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="exited 1"):
            await _ps_module._run_probe("broken-exec")

    async def test_probe_invalid_json_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"not-json")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="valid JSON"):
            await _ps_module._run_probe("bad-json-exec")

    async def test_probe_non_object_json_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"[1, 2]")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="unexpected probe shape"):
            await _ps_module._run_probe("array-json-exec")

    async def test_probe_passes_scrubbed_executor_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        async def _proc(*args: object, **kwargs: object) -> object:
            captured.update(kwargs)
            return self._FakeProc(returncode=0, stdout=b'{"tier":"fake"}')

        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        await _ps_module._run_probe("fake-exec")
        env = captured.get("env")
        assert isinstance(env, dict)
        assert "FERNET_KEY" not in env
        assert "DATABASE_URL" not in env
        assert "SEEDED_FERNET_SECRET_ZZZ" not in str(env)
        assert "SEEDED_DB_ZZZ" not in str(env)

    async def test_probe_uses_new_session_on_posix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        async def _proc(*args: object, **kwargs: object) -> object:
            captured.update(kwargs)
            return self._FakeProc(returncode=0, stdout=b'{"tier":"fake"}')

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        await _ps_module._run_probe("fake-exec")
        assert captured.get("start_new_session") is True

    async def test_probe_timeout_terminates_and_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _HangingProc(self._FakeProc):
            async def communicate(self) -> tuple[bytes, bytes]:
                raise TimeoutError

        async def _proc(*args: object, **kwargs: object) -> object:
            return _HangingProc(returncode=None)

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="did not answer") as excinfo:
            await _ps_module._run_probe("hanging-exec")
        assert excinfo.value.reason == "unusable"

    async def test_run_timeout_terminates_child_tree_and_waits(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_ps_module, "_COMMAND_TIMEOUT_GRACE_SECONDS", 0.0)
        sandbox = make_fake_sandbox(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        code = "import os,pathlib,time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
        result = await sandbox.run(
            SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=5),
            [sys.executable, "-c", code],
            container_id="timeout-tree",
        )
        assert result.exit_code == -1
        assert "timed out" in result.stderr
        pid_file = ws / "child.pid"
        assert pid_file.exists()
        child_pid = int(pid_file.read_text().strip())
        assert not _pid_alive(child_pid), f"child process {child_pid} survived the timeout kill"

    async def test_abort_event_terminates_child_tree_and_waits(self, tmp_path: Path) -> None:
        sandbox = make_fake_sandbox(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        code = "import os,pathlib,time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
        abort = asyncio.Event()

        async def _abort_when_started() -> None:
            pid_file = ws / "child.pid"
            for _ in range(200):
                if pid_file.exists():
                    break
                await asyncio.sleep(0.05)
            abort.set()

        aborter = asyncio.create_task(_abort_when_started())
        try:
            result = await sandbox.run(
                SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=60),
                [sys.executable, "-c", code],
                container_id="abort-tree",
                abort_event=abort,
            )
        finally:
            aborter.cancel()
            await asyncio.gather(aborter, return_exceptions=True)
        assert result.exit_code == -1
        assert "cancelled" in result.stderr
        child_pid = int((ws / "child.pid").read_text().strip())
        assert not _pid_alive(child_pid), f"child process {child_pid} survived the abort kill"

    def test_resolve_uses_install_root_layout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        binary = _ps_module.platform_executor_name()
        assert binary is not None
        (tmp_path / "mxc").mkdir()
        candidate = tmp_path / "mxc" / binary
        candidate.write_text("x", encoding="utf-8")
        assert resolve_mxc_executor(install_root=str(tmp_path)) == str(candidate)


@pytest.mark.skipif(not _REAL_PRESENT, reason="FARNA_CONTROL_MXC_EXECUTOR not set to an existing executor")
class TestRealMxcExecutor:
    """Real-executor proofs, runnable wherever an executor is supplied via env."""

    @pytest.fixture(autouse=True)
    def _executor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", REAL_EXECUTOR)
        _clear_cache()

    def _prompt_read_command(self, prompt: Path) -> list[str]:
        if sys.platform == "win32":
            return ["cmd", "/c", "type", str(prompt)]
        return ["cat", str(prompt)]

    def _write_command(self, target: Path, content: str) -> list[str]:
        if sys.platform == "win32":
            return ["cmd", "/c", "echo", f"{content}>", str(target)]
        return ["sh", "-c", f"echo {content} > '{target}'"]

    async def test_preseeded_prompt_file_is_readable(self, tmp_path: Path) -> None:
        _clear_cache()
        prompt = tmp_path / "prompt.md"
        prompt.write_text("PRESEEDED_PROMPT_CONTENT_12345", encoding="utf-8")
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), self._prompt_read_command(prompt), container_id="real-preseed")
        assert result.exit_code == 0
        assert "PRESEEDED_PROMPT_CONTENT_12345" in result.stdout

    async def test_allowed_write_inside_workspace(self, tmp_path: Path) -> None:
        target = tmp_path / "allowed.txt"
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), self._write_command(target, "ALLOWED_OK"), container_id="real-allowed")
        assert result.exit_code == 0
        assert target.exists()

    async def test_denied_write_outside_workspace(self, tmp_path: Path) -> None:
        outside = Path(tempfile.gettempdir()) / f"far3279-real-denied-{uuid.uuid4().hex}.txt"
        if outside.exists():
            outside.unlink()
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), self._write_command(outside, "DENY"), container_id="real-denied")
        assert result.exit_code != 0
        assert not outside.exists()

    async def test_denied_read_outside_workspace(self, tmp_path: Path) -> None:
        outside = Path(tempfile.gettempdir()) / f"far3279-real-secret-{uuid.uuid4().hex}.txt"
        outside.write_text("OUTSIDE_SECRET_VALUE", encoding="utf-8")
        try:
            if sys.platform == "win32":
                command = ["cmd", "/c", "type", str(outside)]
            else:
                command = ["cat", str(outside)]
            result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), command, container_id="real-read-denied")
            assert result.exit_code != 0
            assert "OUTSIDE_SECRET_VALUE" not in result.stdout
        finally:
            outside.unlink(missing_ok=True)

    async def test_seeded_secret_absent_from_child(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        command = ["cmd", "/c", "set"] if sys.platform == "win32" else ["sh", "-c", "env"]
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), command, container_id="real-env")
        assert result.exit_code == 0
        assert "FERNET_KEY" not in result.stdout
        assert "SEEDED_FERNET_SECRET_ZZZ" not in result.stdout
        assert "DATABASE_URL" not in result.stdout
        assert "SEEDED_DB_ZZZ" not in result.stdout

    async def test_egress_denied_while_host_succeeds(self, tmp_path: Path) -> None:
        curl = "curl.exe" if sys.platform == "win32" else "curl"
        host = await asyncio.create_subprocess_exec(curl, "-sS", "-m", "6", "https://1.1.1.1/", "-o", os.devnull, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(host.communicate(), timeout=12)
            host_ok = host.returncode == 0
        except TimeoutError:
            host.kill()
            host_ok = False
        target = tmp_path / "egress.tmp"
        if sys.platform == "win32":
            command = ["cmd", "/c", curl, "-sS", "-m", "6", "https://1.1.1.1/", "-o", str(target)]
        else:
            command = [curl, "-sS", "-m", "6", "https://1.1.1.1/", "-o", str(target)]
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=20), command, container_id="real-egress")
        assert host_ok
        assert result.exit_code != 0

    async def test_node_shaped_command_prompt_env_and_log(self) -> None:
        """Real sandbox_agent node seam: provider + node_runner command/env wrapping."""
        from farna.core.pipeline_engine.node_runner import (
            _SANDBOX_LOG_PATH,
            _sandbox_command_argv_for_provider,
            _sandbox_map_exec_environment,
        )

        provider = LocalRuntimeProvider(sandbox=ProcessSandbox())
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            image_ref="local",
            capabilities=["shell"],
            timeout_seconds=30,
            egress_policy="none",
        )
        ref = await provider.create_workspace(spec)
        try:
            await provider.write_file(ref, "/home/user/prompt.md", b"PRESEEDED_NODE_PROMPT")
            mapped_env = _sandbox_map_exec_environment(provider, ref, {"FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas"})
            workspace = provider._workspaces[ref]
            assert mapped_env["FARNA_CONTROL_SCHEMA_DIR"] == str(Path(workspace) / "schemas")
            if sys.platform == "win32":
                raw_command = "type prompt.md > output.json && echo %FARNA_CONTROL_SCHEMA_DIR%>env.txt && echo NODE_OK"
            else:
                raw_command = "cat prompt.md > output.json && printf '%s' \"$FARNA_CONTROL_SCHEMA_DIR\" > env.txt && echo NODE_OK"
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
            assert await provider.read_file(ref, "/home/user/output.json") == b"PRESEEDED_NODE_PROMPT"
            env_written = (await provider.read_file(ref, "/home/user/env.txt")).decode("utf-8", errors="replace").strip()
            assert env_written == mapped_env["FARNA_CONTROL_SCHEMA_DIR"]
            log_text = (await provider.read_file(ref, "/home/user/agent.log")).decode("utf-8", errors="replace")
            assert "NODE_OK" in log_text
        finally:
            await provider.destroy_workspace(ref)

    async def test_abort_kill_leaves_no_child_process(self, tmp_path: Path) -> None:
        marker = f"FAR3279_MXC_KILL_MARKER_{uuid.uuid4().hex}"
        ws = tmp_path / "ws"
        ws.mkdir()
        abort = asyncio.Event()
        if sys.platform == "win32":
            stall_script = ws / f".stall-{marker}.cmd"
            stall_script.write_text("@echo off\r\n:loop\r\nfor /l %%i in (1,1,1000000) do @rem\r\ngoto loop\r\n", encoding="utf-8", newline="")
            command = ["cmd.exe", "/d", "/c", stall_script.name]
        else:
            command = ["sh", "-c", "sleep 60 & echo $! > child.pid; wait", marker]
        sandbox = ProcessSandbox()

        async def _abort_when_running() -> None:
            if sys.platform == "win32":
                probe_cmd = [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'cmd.exe' -and $_.CommandLine -like '*{marker}*' }} | Measure-Object).Count",
                ]
                for _ in range(150):
                    probe = await asyncio.to_thread(subprocess.run, probe_cmd, capture_output=True, text=True, check=False, timeout=15)
                    if probe.stdout.strip() not in ("", "0"):
                        break
                    await asyncio.sleep(0.1)
            else:
                for _ in range(300):
                    if (ws / "child.pid").exists():
                        break
                    await asyncio.sleep(0.05)
            abort.set()

        aborter = asyncio.create_task(_abort_when_running())
        try:
            result = await sandbox.run(
                SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=60),
                command,
                container_id="real-abort-kill",
                abort_event=abort,
            )
        finally:
            aborter.cancel()
            await asyncio.gather(aborter, return_exceptions=True)
        assert result.exit_code == -1
        assert "cancelled" in result.stderr
        if sys.platform == "win32":
            probe = await asyncio.to_thread(
                subprocess.run,
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'cmd.exe' -and $_.CommandLine -like '*{marker}*' }} | Measure-Object).Count",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            assert probe.stdout.strip() == "0", f"leftover processes: {probe.stdout!r}"
        else:
            child_pid = int((ws / "child.pid").read_text().strip())
            assert not _pid_alive(child_pid), f"child process {child_pid} survived the abort kill"

    async def test_path_escape_refusals(self, tmp_path: Path) -> None:
        provider = LocalRuntimeProvider(sandbox=ProcessSandbox())
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            image_ref="local",
            capabilities=["shell"],
            timeout_seconds=30,
        )
        outside = tmp_path / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        ref = await provider.create_workspace(spec)
        try:
            for path in ("/home/user/../../escape.txt", str(outside), "/etc/passwd"):
                with pytest.raises(RuntimeProviderError, match=r"workspace|outside"):
                    await provider.read_file(ref, path)
            with pytest.raises(RuntimeProviderError):
                await provider.write_file(ref, "/home/user/../escape.txt", b"x")
            with pytest.raises(RuntimeProviderError):
                await provider.list_files(ref, "/")
        finally:
            await provider.destroy_workspace(ref)
