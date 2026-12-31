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


def _make_executable(path: Path) -> Path:
    """Mark a fake executor executable on POSIX so resolution accepts it."""
    if sys.platform != "win32":
        path.chmod(0o755)
    return path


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
        _make_executable(fake)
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
        _make_executable(fake)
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
        _make_executable(fake)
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
        _make_executable(first)
        _make_executable(second)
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
        _make_executable(fake)
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        calls: list[str] = []

        async def _probe(executor: str, **kwargs: object) -> dict[str, object]:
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

    def test_peek_discovery_cache_empty_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_cache()
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", "")
        monkeypatch.setattr(_ps_module, "_default_install_root", lambda: str(tmp_path / "nowhere"))
        monkeypatch.setenv("PATH", "")
        assert _ps_module.peek_discovery_cache() is None

    def test_peek_discovery_cache_missing_explicit_executor_is_none(self, tmp_path: Path) -> None:
        assert _ps_module.peek_discovery_cache(str(tmp_path / "missing-executor.bin")) is None

    async def test_discover_without_cache_always_probes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"one")
        _make_executable(fake)
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(fake))
        _clear_cache()
        calls: list[str] = []

        async def _probe(executor: str, **kwargs: object) -> dict[str, object]:
            calls.append(executor)
            return {"tier": "fake"}

        monkeypatch.setattr(_ps_module, "_run_probe", _probe)
        await discover_executor(use_cache=False)
        await discover_executor(use_cache=False)
        assert len(calls) == 2
        _clear_cache()

    async def test_discover_failed_probe_evicts_cached_entry_and_reraises(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = tmp_path / "wxc-exec.exe"
        fake.write_bytes(b"one")
        _make_executable(fake)
        monkeypatch.setenv(_ps_module.MXC_EXECUTOR_ENV, str(fake))
        _clear_cache()
        cache_key, _ = _ps_module._cache_key_for(str(fake))
        stale_info = SandboxExecutorInfo(path=str(fake), tier="stale", needs_dacl_augmentation=False)
        _ps_module._DISCOVERY_CACHE[cache_key] = _ps_module._DiscoveryCacheEntry(info=stale_info, stored_at=time.monotonic())

        async def _failing_probe(executor: str, **kwargs: object) -> dict[str, object]:
            raise SandboxExecutorUnavailableError("probe failed on this host", reason="unusable")

        monkeypatch.setattr(_ps_module, "_run_probe", _failing_probe)
        try:
            with pytest.raises(SandboxExecutorUnavailableError, match="probe failed on this host") as excinfo:
                await discover_executor(use_cache=False)
            assert excinfo.value.reason == "unusable"
            assert cache_key not in _ps_module._DISCOVERY_CACHE
            assert _ps_module.peek_discovery_cache(str(fake)) is None
        finally:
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
        monkeypatch.setattr(_ps_module, "platform_executor_name", lambda *args, **kwargs: None)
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

    def test_windows_join_preserves_cmd_shell_script_quoting(self) -> None:
        command = ["cmd.exe", "/d", "/s", "/c", 'echo "hi" > "out file.txt"']
        assert _ps_module._is_windows_cmd_shell_script(command) is True
        assert _ps_module._join_command_windows(command) == 'cmd.exe /d /s /c "echo "hi" > "out file.txt""'
        assert _ps_module._join_command(command, platform="win32") == 'cmd.exe /d /s /c "echo "hi" > "out file.txt""'
        assert _ps_module._is_windows_cmd_shell_script(["cmd.exe", "/d", "/c", "echo hi"]) is False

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
            await _ps_module._run_probe("broken-exec", platform="linux")

    async def test_probe_invalid_json_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"not-json")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="valid JSON"):
            await _ps_module._run_probe("bad-json-exec", platform="linux")

    async def test_probe_non_object_json_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"[1, 2]")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="unexpected probe shape"):
            await _ps_module._run_probe("array-json-exec", platform="win32")

    async def test_probe_passes_scrubbed_executor_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        async def _proc(*args: object, **kwargs: object) -> object:
            captured.update(kwargs)
            return self._FakeProc(returncode=0, stdout=b'{"tier":"fake"}')

        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        await _ps_module._run_probe("fake-exec", platform="win32")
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
            argv = list(args)
            if "--available-backends" in argv:
                return self._FakeProc(returncode=0, stdout=b'[{"backend":"bubblewrap"}]')
            return self._FakeProc(returncode=0, stdout=b"MXC_PROBE_OK")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        probe = await _ps_module._run_probe("fake-exec")
        assert captured.get("start_new_session") is True
        assert probe["tier"] == "bubblewrap"
        assert probe["probes"]["executionProbe"] == "ok"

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
        assert result.timed_out is True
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
        if sys.platform != "win32":
            candidate.chmod(0o755)
        assert resolve_mxc_executor(install_root=str(tmp_path)) == str(candidate)

    def test_resolve_uses_launcher_install_root_contract(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-3279: a native install's FARNA_CONTROL_INSTALL_ROOT is honoured."""
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        binary = _ps_module.platform_executor_name()
        assert binary is not None
        root = tmp_path / "install-root"
        (root / "mxc").mkdir(parents=True)
        candidate = root / "mxc" / binary
        candidate.write_text("x", encoding="utf-8")
        if sys.platform != "win32":
            candidate.chmod(0o755)
        monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(root))
        monkeypatch.setenv("PATH", "")
        assert resolve_mxc_executor() == str(candidate)

    def test_resolve_rejects_missing_explicit_executor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(tmp_path / "missing-executor"))
        with pytest.raises(SandboxExecutorUnavailableError, match="does not exist") as excinfo:
            resolve_mxc_executor()
        assert excinfo.value.reason == "missing"

    def test_resolve_rejects_non_executable_explicit_executor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        gate = tmp_path / "gate-executor"
        gate.write_text("x", encoding="utf-8")
        if sys.platform == "win32":
            # Windows has no POSIX execute bit; a directory is the non-file case.
            gate = tmp_path / "dir-executor"
            gate.mkdir()
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(gate))
        with pytest.raises(SandboxExecutorUnavailableError) as excinfo:
            resolve_mxc_executor()
        assert excinfo.value.reason == "unusable"

    def test_resolve_rejects_non_executable_install_layout_candidate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        binary = _ps_module.platform_executor_name()
        assert binary is not None
        candidate = tmp_path / "mxc" / binary
        candidate.parent.mkdir()
        candidate.write_text("x", encoding="utf-8")
        monkeypatch.setattr(_ps_module.os, "access", lambda path, mode: False)
        with pytest.raises(SandboxExecutorUnavailableError, match="not executable") as excinfo:
            resolve_mxc_executor(install_root=str(tmp_path))
        assert excinfo.value.reason == "unusable"

    def test_explicit_env_path_takes_precedence_over_install_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        explicit = tmp_path / "explicit.exe"
        explicit.write_text("x", encoding="utf-8")
        if sys.platform != "win32":
            explicit.chmod(0o755)
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", str(explicit))
        monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(tmp_path / "elsewhere"))
        assert resolve_mxc_executor() == str(explicit)


class TestPlatformDiscoveryProbes:
    """Per-platform discovery: each pinned executor's REAL CLI surface."""

    class _FakeProc:
        def __init__(self, *, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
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

    async def test_linux_uses_available_backends_and_execution_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        async def _proc(*args: object, **kwargs: object) -> object:
            argv = [str(a) for a in args]
            calls.append(argv)
            if "--available-backends" in argv:
                return self._FakeProc(returncode=0, stdout=b'[{"backend":"bubblewrap","tier":"bwrap-tier","warnings":["warn"]}]')
            return self._FakeProc(returncode=0, stdout=b"MXC_PROBE_OK")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        probe = await _ps_module._run_probe("lxc-exec")
        assert calls[0][1] == "--available-backends"
        assert "--probe" not in calls[0]
        assert "--config" in calls[1]
        assert probe["tier"] == "bwrap-tier"
        assert probe["warnings"] == ["warn"]
        assert probe["probes"]["executionProbe"] == "ok"

    async def test_linux_without_bubblewrap_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b'[{"backend":"lxc"}]')

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="no usable bubblewrap") as excinfo:
            await _ps_module._run_probe("lxc-exec")
        assert excinfo.value.reason == "unusable"

    async def test_linux_nonzero_available_backends_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=2, stderr=b"bad flag")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match=r"available-backends.*exited 2") as excinfo:
            await _ps_module._run_probe("lxc-exec")
        assert excinfo.value.reason == "unusable"

    async def test_linux_invalid_available_backends_json_and_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _bad_json(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"not-json")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _bad_json)
        with pytest.raises(SandboxExecutorUnavailableError, match="valid JSON"):
            await _ps_module._run_probe("lxc-exec")

        async def _bad_shape(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b'{"backend":"bubblewrap"}')

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _bad_shape)
        with pytest.raises(SandboxExecutorUnavailableError, match="not a JSON array"):
            await _ps_module._run_probe("lxc-exec")

    async def test_linux_execution_probe_failure_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            argv = [str(a) for a in args]
            if "--available-backends" in argv:
                return self._FakeProc(returncode=0, stdout=b'[{"backend":"bubblewrap"}]')
            return self._FakeProc(returncode=1, stderr=b"bwrap failed")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="execution probe failed") as excinfo:
            await _ps_module._run_probe("lxc-exec")
        assert "bwrap failed" in str(excinfo.value)

    async def test_macos_uses_execution_probe_not_a_rejected_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        async def _proc(*args: object, **kwargs: object) -> object:
            argv = [str(a) for a in args]
            calls.append(argv)
            return self._FakeProc(returncode=0, stdout=b"MXC_PROBE_OK")

        monkeypatch.setattr(_ps_module.sys, "platform", "darwin")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        probe = await _ps_module._run_probe("mxc-exec-mac")
        assert len(calls) == 1
        assert "--config" in calls[0]
        assert "--probe" not in calls[0]
        assert "--available-backends" not in calls[0]
        assert probe["tier"] == "seatbelt"
        assert probe["probes"]["executionProbe"] == "ok"

    async def test_macos_execution_probe_failure_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=1, stderr=b"seatbelt denied")

        monkeypatch.setattr(_ps_module.sys, "platform", "darwin")
        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="execution probe failed") as excinfo:
            await _ps_module._run_probe("mxc-exec-mac")
        assert "seatbelt denied" in str(excinfo.value)

    async def test_unsupported_platform_probe_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_ps_module.sys, "platform", "sunos")
        with pytest.raises(SandboxExecutorUnavailableError, match="not supported on platform") as excinfo:
            await _ps_module._run_probe("mxc-exec")
        assert excinfo.value.reason == "unusable"

    async def test_windows_probe_nonzero_with_stderr_includes_detail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=3, stderr=b"probe denied")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match=r"exited 3: probe denied") as excinfo:
            await _ps_module._run_probe("wxc-exec.exe", platform="win32")
        assert excinfo.value.reason == "unusable"

    async def test_windows_probe_nonzero_without_stderr_detail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=4)

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match=r"exited 4\. The executor is unusable") as excinfo:
            await _ps_module._run_probe("wxc-exec.exe", platform="win32")
        assert excinfo.value.reason == "unusable"

    async def test_windows_probe_invalid_json_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"not-json")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="did not emit valid JSON") as excinfo:
            await _ps_module._run_probe("wxc-exec.exe", platform="win32")
        assert excinfo.value.reason == "unusable"

    async def test_windows_probe_non_object_json_is_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _proc(*args: object, **kwargs: object) -> object:
            return self._FakeProc(returncode=0, stdout=b"[1, 2]")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        with pytest.raises(SandboxExecutorUnavailableError, match="not a JSON object") as excinfo:
            await _ps_module._run_probe("wxc-exec.exe", platform="win32")
        assert excinfo.value.reason == "unusable"


class TestCancellationAndTerminationConfirmation:
    async def test_cancelling_run_terminates_process_tree_and_leaves_no_children(self, tmp_path: Path) -> None:
        sandbox = make_fake_sandbox(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        code = "import os,pathlib,time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
        task = asyncio.create_task(
            sandbox.run(
                SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=60),
                [sys.executable, "-c", code],
                container_id="cancel-tree",
            )
        )
        pid_file = ws / "child.pid"
        for _ in range(200):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert pid_file.exists()
        child_pid = int(pid_file.read_text().strip())
        assert _pid_alive(child_pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not _pid_alive(child_pid), f"child process {child_pid} survived run cancellation"

    class _FakeProcess:
        def __init__(self, pid: int = 4242) -> None:
            self.pid = pid
            self.returncode: int | None = 0
            self.waited = False

        def kill(self) -> None:
            return None

        async def wait(self) -> int:
            self.waited = True
            return 0

    async def test_windows_taskkill_failure_reports_typed_when_tree_alive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _issue(pid: int) -> str:
            return "taskkill exited 1: Access is denied"

        def _snapshot(pid: int) -> list[tuple[int, float]]:
            return [(4242, 1.0), (9999, 1.0)]

        monkeypatch.setattr(_ps_module.sys, "platform", "win32")
        monkeypatch.setattr(_ps_module, "_run_taskkill", _issue)
        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", _snapshot)
        monkeypatch.setattr(_ps_module, "_alive_tracked_pids", lambda tracked: [9999])
        monkeypatch.setattr(_ps_module, "_GRACE_KILL_TIMEOUT", 0.01)
        with pytest.raises(RuntimeProviderError, match=r"still alive.*Access is denied"):
            await _ps_module._terminate_process_tree(self._FakeProcess())  # type: ignore[arg-type]

    async def test_windows_taskkill_success_confirms_tree_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _ok(pid: int) -> None:
            return None

        def _snapshot(pid: int) -> list[tuple[int, float]]:
            return [(4242, 1.0)]

        proc = self._FakeProcess()
        monkeypatch.setattr(_ps_module.sys, "platform", "win32")
        monkeypatch.setattr(_ps_module, "_run_taskkill", _ok)
        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", _snapshot)
        monkeypatch.setattr(_ps_module, "_alive_tracked_pids", lambda tracked: [])
        await _ps_module._terminate_process_tree(proc)  # type: ignore[arg-type]
        assert proc.waited is True

    async def test_posix_killpg_error_is_typed_not_suppressed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _snapshot(pid: int) -> list[tuple[int, float]]:
            return []

        def _pgid(pid: int) -> int:
            return 4242

        def _killpg(pgid: int, sig: int) -> None:
            raise PermissionError("operation not permitted")

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.signal, "SIGKILL", 9, raising=False)
        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", _snapshot)
        monkeypatch.setattr(_ps_module.os, "getpgid", _pgid, raising=False)
        monkeypatch.setattr(_ps_module.os, "killpg", _killpg, raising=False)
        with pytest.raises(RuntimeProviderError, match="Failed to kill the process group 4242"):
            await _ps_module._terminate_process_tree(self._FakeProcess())  # type: ignore[arg-type]

    async def test_posix_group_still_alive_fails_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _snapshot(pid: int) -> list[tuple[int, float]]:
            return []

        monkeypatch.setattr(_ps_module.sys, "platform", "linux")
        monkeypatch.setattr(_ps_module.signal, "SIGKILL", 9, raising=False)
        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", _snapshot)
        monkeypatch.setattr(_ps_module, "_alive_tracked_pids", lambda tracked: [])
        monkeypatch.setattr(_ps_module, "_GRACE_KILL_TIMEOUT", 0.01)
        monkeypatch.setattr(_ps_module.os, "getpgid", lambda pid: 4242, raising=False)
        monkeypatch.setattr(_ps_module.os, "killpg", lambda pgid, sig: None, raising=False)
        monkeypatch.setattr(_ps_module, "_probe_posix_group_alive", lambda pgid, **kwargs: True)
        with pytest.raises(RuntimeProviderError, match=r"process group 4242.*still alive"):
            await _ps_module._terminate_process_tree(self._FakeProcess())  # type: ignore[arg-type]

    async def test_taskkill_issue_strings_report_returncode_stderr_spawn_and_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Killer:
            def __init__(self, *, returncode: int, stdout: bytes = b"", stderr: bytes = b"", hang: bool = False) -> None:
                self.returncode = returncode
                self._stdout = stdout
                self._stderr = stderr
                self._hang = hang

            async def communicate(self) -> tuple[bytes, bytes]:
                if self._hang:
                    raise TimeoutError
                return self._stdout, self._stderr

            def kill(self) -> None:
                return None

            async def wait(self) -> int:
                return self.returncode

        async def _spawn_fail(*args: object, **kwargs: object) -> object:
            raise OSError("spawn blocked")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _spawn_fail)
        assert "could not be started" in (await _ps_module._run_taskkill(1) or "")

        async def _nonzero(*args: object, **kwargs: object) -> object:
            return _Killer(returncode=1, stderr=b"Access is denied")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _nonzero)
        issue = await _ps_module._run_taskkill(1)
        assert issue is not None
        assert "exited 1" in issue
        assert "Access is denied" in issue

        async def _hang(*args: object, **kwargs: object) -> object:
            return _Killer(returncode=None, hang=True)  # type: ignore[arg-type]

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _hang)
        assert "timed out" in (await _ps_module._run_taskkill(1) or "")

    async def test_taskkill_nonzero_detail_falls_back_to_stdout_and_omits_empty_detail(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _Killer:
            def __init__(self, *, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
                self.returncode = returncode
                self._stdout = stdout
                self._stderr = stderr

            async def communicate(self) -> tuple[bytes, bytes]:
                return self._stdout, self._stderr

            def kill(self) -> None:
                return None

            async def wait(self) -> int:
                return self.returncode

        async def _stdout_detail(*args: object, **kwargs: object) -> object:
            return _Killer(returncode=2, stdout=b"stdout detail")

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _stdout_detail)
        stdout_issue = await _ps_module._run_taskkill(1)
        assert stdout_issue == "taskkill exited 2: stdout detail"

        async def _empty_detail(*args: object, **kwargs: object) -> object:
            return _Killer(returncode=5)

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _empty_detail)
        empty_issue = await _ps_module._run_taskkill(1)
        assert empty_issue == "taskkill exited 5"

    async def test_taskkill_zero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Killer:
            returncode = 0

            async def communicate(self) -> tuple[bytes, bytes]:
                return b"", b""

            def kill(self) -> None:
                return None

            async def wait(self) -> int:
                return 0

        async def _ok(*args: object, **kwargs: object) -> object:
            return _Killer()

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _ok)
        assert await _ps_module._run_taskkill(1) is None


class TestPlatformMatrix:
    """The injected platform seam: every platform branch runs on either host."""

    @pytest.mark.parametrize(
        ("platform", "containment", "capability_key"),
        [
            pytest.param("win32", "processcontainer", "processContainer", id="windows"),
            pytest.param("linux", "bubblewrap", "network", id="linux"),
            pytest.param("darwin", "seatbelt", "network", id="macos"),
        ],
    )
    def test_request_shape_follows_injected_platform(
        self,
        tmp_path: Path,
        platform: str,
        containment: str,
        capability_key: str,
    ) -> None:
        request = build_sandbox_request(
            SandboxPolicy(workspace_dir=str(tmp_path)),
            ["echo", "a b"],
            container_id="t",
            platform=platform,
        )
        assert request["containment"] == containment
        assert capability_key in request
        other_key = "network" if capability_key == "processContainer" else "processContainer"
        assert other_key not in request
        assert request["process"]["commandLine"] == _ps_module._join_command(["echo", "a b"], platform=platform)

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_posix_request_network_allow_opt_in(self, tmp_path: Path, platform: str) -> None:
        request = build_sandbox_request(
            SandboxPolicy(workspace_dir=str(tmp_path), allow_network=True),
            ["echo", "hi"],
            container_id="t",
            platform=platform,
        )
        assert request["network"]["egress"]["default"] == "allow"

    def test_windows_request_carries_capability_allow_opt_in(self, tmp_path: Path) -> None:
        request = build_sandbox_request(
            SandboxPolicy(workspace_dir=str(tmp_path), allow_network=True),
            ["echo", "hi"],
            container_id="t",
            platform="win32",
        )
        assert request["processContainer"] == {"capabilities": ["internetClient"]}

    def test_windows_environment_presence_defaults_on_any_host(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("SYSTEMROOT", raising=False)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        entries = _ps_module._build_environment(SandboxPolicy(workspace_dir=str(tmp_path)), platform="win32")
        keys = {entry.split("=", 1)[0] for entry in entries}
        assert "SYSTEMROOT" in keys
        assert "LOCALAPPDATA" in keys

    def test_distinct_temp_dir_is_appended_to_readwrite_paths(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        request = build_sandbox_request(
            SandboxPolicy(workspace_dir=str(workspace), temp_dir=str(scratch)),
            ["echo", "hi"],
            container_id="t",
            platform="linux",
        )
        readwrite = request["filesystem"]["readwritePaths"]
        assert str(workspace.resolve()) in readwrite
        assert str(scratch.resolve()) in readwrite

    def test_unsupported_platform_request_raises_typed(self, tmp_path: Path) -> None:
        with pytest.raises(SandboxExecutorUnavailableError, match="not supported on platform 'sunos'"):
            build_sandbox_request(
                SandboxPolicy(workspace_dir=str(tmp_path)),
                ["echo", "hi"],
                container_id="t",
                platform="sunos",
            )

    async def test_spawn_executor_sets_new_session_only_on_posix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[dict[str, object]] = []

        async def _proc(*args: object, **kwargs: object) -> object:
            captured.append(kwargs)
            return object()

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _proc)
        await _ps_module._spawn_executor(["exe"], "cfg.json", "cfg.log", platform="linux")
        await _ps_module._spawn_executor(["exe"], "cfg.json", "cfg.log", platform="win32")
        assert captured[0].get("start_new_session") is True
        assert "start_new_session" not in captured[1]


class TestExecutorResolutionEdges:
    def test_resolve_rejects_directory_explicit_executor_as_not_regular_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        directory = tmp_path / "executor-dir"
        directory.mkdir()
        monkeypatch.setenv(_ps_module.MXC_EXECUTOR_ENV, str(directory))
        with pytest.raises(SandboxExecutorUnavailableError, match="not a regular file") as excinfo:
            resolve_mxc_executor()
        assert excinfo.value.reason == "unusable"

    def test_validate_executor_path_is_file_oserror_raises_typed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _DeniedPath:
            def __init__(self, path: object) -> None:
                self._path = path

            def exists(self) -> bool:
                return True

            def is_file(self) -> bool:
                raise OSError("denied")

            def __str__(self) -> str:
                return str(self._path)

        monkeypatch.setattr(_ps_module, "Path", _DeniedPath)
        with pytest.raises(SandboxExecutorUnavailableError, match="cannot be inspected") as excinfo:
            _ps_module._validate_executor_path(str(tmp_path / "exec"), source="test")
        assert excinfo.value.reason == "unusable"

    def test_resolve_uses_which_path_candidate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_ps_module.MXC_EXECUTOR_ENV, raising=False)
        monkeypatch.setattr(_ps_module, "platform_executor_name", lambda platform=None: "lxc-exec")
        on_path = tmp_path / "on-path-executor"
        on_path.write_text("x", encoding="utf-8")
        if sys.platform != "win32":
            on_path.chmod(0o755)
        monkeypatch.setattr(_ps_module.shutil, "which", lambda name: str(on_path) if name == "lxc-exec" else None)
        assert resolve_mxc_executor(install_root=str(tmp_path / "nowhere")) == str(on_path)

    def test_peek_discovery_cache_resolution_error_is_none(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(_ps_module.MXC_EXECUTOR_ENV, str(tmp_path / "missing-executor"))
        assert _ps_module.peek_discovery_cache() is None

    def test_process_sandbox_executor_argv_without_override_uses_discovered_path(self) -> None:
        sandbox = ProcessSandbox(install_root="/opt/mxc")
        info = SandboxExecutorInfo(path="/opt/mxc/lxc-exec", tier="bubblewrap", needs_dacl_augmentation=False)
        assert sandbox._executor_argv(info) == ["/opt/mxc/lxc-exec"]


class TestProcessTreeBranches:
    def test_snapshot_missing_process_is_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        def _no_such(pid: int) -> object:
            raise psutil.NoSuchProcess(pid)

        monkeypatch.setattr(psutil, "Process", _no_such)
        assert not _ps_module._snapshot_process_tree(999999)

    def test_snapshot_inspection_error_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        def _error(pid: int) -> object:
            raise psutil.Error("denied")

        monkeypatch.setattr(psutil, "Process", _error)
        with pytest.raises(RuntimeProviderError, match="Cannot inspect the process tree"):
            _ps_module._snapshot_process_tree(123)

    def test_snapshot_children_missing_returns_parent_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        class _Parent:
            pid = 123

            def create_time(self) -> float:
                return 1.0

            def children(self, recursive: bool = True) -> list[object]:
                raise psutil.NoSuchProcess(123)

        monkeypatch.setattr(psutil, "Process", lambda pid: _Parent())
        assert _ps_module._snapshot_process_tree(123) == [(123, 1.0)]

    def test_snapshot_children_error_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        class _Parent:
            pid = 123

            def create_time(self) -> float:
                return 1.0

            def children(self, recursive: bool = True) -> list[object]:
                raise psutil.Error("cannot enumerate")

        monkeypatch.setattr(psutil, "Process", lambda pid: _Parent())
        with pytest.raises(RuntimeProviderError, match="Cannot enumerate the descendant tree"):
            _ps_module._snapshot_process_tree(123)

    def test_alive_tracked_pids_filters_recycled_zombie_missing_and_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import psutil

        class _Proc:
            def __init__(self, create_time_value: float = 1.0, status_value: str = "running") -> None:
                self._create_time = create_time_value
                self._status = status_value

            def create_time(self) -> float:
                return self._create_time

            def status(self) -> str:
                return self._status

        procs = {
            1: _Proc(create_time_value=99.0),
            2: _Proc(status_value=psutil.STATUS_ZOMBIE),
            3: _Proc(),
        }

        def _process(pid: int) -> object:
            if pid == 4:
                raise psutil.NoSuchProcess(pid)
            if pid == 5:
                raise psutil.Error("access denied")
            return procs[pid]

        monkeypatch.setattr(psutil, "Process", _process)
        tracked = [(1, 1.0), (2, 1.0), (3, 1.0), (4, 1.0), (5, 1.0)]
        assert _ps_module._alive_tracked_pids(tracked) == [3, 5]


class TestPosixGroupProbe:
    def test_windows_platform_is_always_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[tuple[int, int]] = []
        monkeypatch.setattr(_ps_module.os, "killpg", lambda pgid, sig: called.append((pgid, sig)), raising=False)
        assert _ps_module._probe_posix_group_alive(123, platform="win32") is False
        assert not called

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            pytest.param(ProcessLookupError("gone"), False, id="gone"),
            pytest.param(PermissionError("denied"), True, id="permission"),
            pytest.param(OSError("other"), True, id="oserror"),
            pytest.param(None, True, id="alive"),
        ],
    )
    def test_posix_outcomes(self, monkeypatch: pytest.MonkeyPatch, exc: BaseException | None, expected: bool) -> None:
        def _killpg(pgid: int, sig: int) -> None:
            if exc is not None:
                raise exc

        monkeypatch.setattr(_ps_module.os, "killpg", _killpg, raising=False)
        assert _ps_module._probe_posix_group_alive(123, platform="linux") is expected


class TestTerminationEscalation:
    class _Proc:
        def __init__(self, *, pid: int = 4242, returncode: int | None = 0) -> None:
            self.pid = pid
            self.returncode = returncode
            self.killed = False

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            return 0

    class _TimeoutProc(_Proc):
        def __init__(self, *, returncode: int | None, settle: bool) -> None:
            super().__init__(returncode=returncode)
            self._settle = settle
            self.wait_calls = 0

        async def wait(self) -> int:
            self.wait_calls += 1
            if self.wait_calls == 1 or not self._settle:
                raise TimeoutError
            return 0

    async def test_posix_getpgid_missing_process_skips_group_kill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _getpgid(pid: int) -> int:
            raise ProcessLookupError

        def _killpg(pgid: int, sig: int) -> None:
            pytest.fail("killpg must not be called when the process group is already gone")

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module.os, "getpgid", _getpgid, raising=False)
        monkeypatch.setattr(_ps_module.os, "killpg", _killpg, raising=False)
        await _ps_module._terminate_process_tree(self._Proc(), platform="linux")

    async def test_posix_getpgid_error_raises_typed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _getpgid(pid: int) -> int:
            raise OSError("inspect failed")

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module.os, "getpgid", _getpgid, raising=False)
        with pytest.raises(RuntimeProviderError, match="Cannot determine the process group"):
            await _ps_module._terminate_process_tree(self._Proc(), platform="linux")

    async def test_posix_killpg_process_gone_then_group_empty_returns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _killpg(pgid: int, sig: int) -> None:
            raise ProcessLookupError

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module.signal, "SIGKILL", 9, raising=False)
        monkeypatch.setattr(_ps_module.os, "getpgid", lambda pid: 4242, raising=False)
        monkeypatch.setattr(_ps_module.os, "killpg", _killpg, raising=False)
        monkeypatch.setattr(_ps_module, "_probe_posix_group_alive", lambda pgid, **kwargs: False)
        await _ps_module._terminate_process_tree(self._Proc(), platform="linux")

    async def test_wait_timeout_escalates_to_direct_kill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _no_issue(pid: int) -> str | None:
            return None

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module, "_run_taskkill", _no_issue)
        proc = self._TimeoutProc(returncode=None, settle=True)
        await _ps_module._terminate_process_tree(proc, platform="win32")  # type: ignore[arg-type]
        assert proc.killed is True
        assert proc.wait_calls == 2

    async def test_wait_timeout_after_kill_raises_typed_without_taskkill_detail(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _no_issue(pid: int) -> str | None:
            return None

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module, "_run_taskkill", _no_issue)
        proc = self._TimeoutProc(returncode=None, settle=False)
        with pytest.raises(RuntimeProviderError, match="did not exit after termination was requested;") as excinfo:
            await _ps_module._terminate_process_tree(proc, platform="win32")  # type: ignore[arg-type]
        assert "taskkill" not in str(excinfo.value)
        assert proc.killed is True

    async def test_windows_wait_timeout_reports_taskkill_issue_detail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _issue(pid: int) -> str:
            return "taskkill exited 1: denied"

        monkeypatch.setattr(_ps_module, "_snapshot_process_tree", lambda pid: [])
        monkeypatch.setattr(_ps_module, "_run_taskkill", _issue)
        proc = self._TimeoutProc(returncode=1, settle=False)
        with pytest.raises(RuntimeProviderError, match=r"did not exit after termination was requested \(taskkill exited 1: denied\)"):
            await _ps_module._terminate_process_tree(proc, platform="win32")  # type: ignore[arg-type]
        assert proc.killed is False


class TestRunCancellationBranches:
    class _FakeRunningProc:
        def __init__(self, *, pid: int = 4242, communicate: object = None, returncode: int | None = None) -> None:
            self.pid = pid
            self.returncode = returncode
            self._communicate = communicate
            self.killed = False

        async def communicate(self) -> tuple[bytes, bytes]:
            if self._communicate is not None:
                return await self._communicate()  # type: ignore[misc]
            return b"out", b"err"

        def kill(self) -> None:
            self.killed = True

    async def test_abort_set_before_start_returns_cancelled(self, tmp_path: Path) -> None:
        sandbox = ProcessSandbox(executor_argv=[str(tmp_path / "never-started")])
        abort = asyncio.Event()
        abort.set()
        result = await sandbox.run(
            SandboxPolicy(workspace_dir=str(tmp_path)),
            ["echo", "hi"],
            container_id="c",
            abort_event=abort,
        )
        assert result.exit_code == -1
        assert "Command cancelled before start" in result.stderr

    async def test_abort_drains_communicate_after_termination(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            await finish.wait()
            return b"partial-out", b"partial-err"

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _terminate(p: object, **kwargs: object) -> None:
            finish.set()

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()

        async def _set_soon() -> None:
            await asyncio.sleep(0.01)
            abort.set()

        setter = asyncio.create_task(_set_soon())
        try:
            result = await sandbox.run(
                SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                ["echo", "hi"],
                container_id="c",
                abort_event=abort,
            )
        finally:
            await asyncio.gather(setter, return_exceptions=True)
        assert result.exit_code == -1
        assert "cancelled" in result.stderr
        assert "partial-out" in result.stdout

    async def test_abort_when_communicate_never_drains_times_out_cleanly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(_ps_module, "_COMMUNICATE_DRAIN_TIMEOUT", 0.01)
        never = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            await never.wait()
            return b"", b""

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _terminate(p: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()

        async def _set_soon() -> None:
            await asyncio.sleep(0.01)
            abort.set()

        setter = asyncio.create_task(_set_soon())
        try:
            result = await sandbox.run(
                SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                ["echo", "hi"],
                container_id="c",
                abort_event=abort,
            )
        finally:
            await asyncio.gather(setter, return_exceptions=True)
        assert result.exit_code == -1
        assert "cancelled" in result.stderr

    async def test_cancellation_cancels_pending_tasks_and_logs_terminate_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        started = asyncio.Event()
        never = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            started.set()
            await never.wait()
            return b"", b""

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _terminate(p: object, **kwargs: object) -> None:
            raise RuntimeError("kill failed")

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()
        task = asyncio.create_task(
            sandbox.run(
                SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                ["echo", "hi"],
                container_id="c",
                abort_event=abort,
            )
        )
        await started.wait()
        task.cancel()
        with caplog.at_level("ERROR", logger="farna.core.runtime_provider.process_sandbox"), pytest.raises(asyncio.CancelledError):
            await task
        assert "failed to terminate the executor tree after cancellation" in caplog.text

    async def test_cancellation_reraises_when_terminate_is_cancelled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        started = asyncio.Event()
        never = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            started.set()
            await never.wait()
            return b"", b""

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _terminate(p: object, **kwargs: object) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        task = asyncio.create_task(
            sandbox.run(
                SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                ["echo", "hi"],
                container_id="c",
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_cancellation_during_termination_with_communicate_already_done(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        finish = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            await finish.wait()
            return b"", b""

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        calls = {"n": 0}

        async def _terminate(p: object, **kwargs: object) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                finish.set()
                await asyncio.sleep(0)
                raise asyncio.CancelledError

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()

        async def _abort_soon() -> None:
            await asyncio.sleep(0.01)
            abort.set()

        setter = asyncio.create_task(_abort_soon())
        try:
            with pytest.raises(asyncio.CancelledError):
                await sandbox.run(
                    SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                    ["echo", "hi"],
                    container_id="c",
                    abort_event=abort,
                )
        finally:
            await asyncio.gather(setter, return_exceptions=True)
        assert calls["n"] == 2

    async def test_completion_cancels_pending_abort_watcher(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        proc = self._FakeRunningProc(returncode=0)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()
        result = await sandbox.run(
            SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
            ["echo", "hi"],
            container_id="c",
            abort_event=abort,
        )
        assert result.exit_code == 0
        assert result.stdout == "out"

    async def test_terminate_failure_cancels_pending_communicate_in_finally(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        started = asyncio.Event()
        never = asyncio.Event()

        async def _communicate() -> tuple[bytes, bytes]:
            started.set()
            await never.wait()
            return b"", b""

        proc = self._FakeRunningProc(communicate=_communicate)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _terminate(p: object, **kwargs: object) -> None:
            raise RuntimeProviderError("tree stuck")

        monkeypatch.setattr(_ps_module, "_spawn_executor", _spawn)
        monkeypatch.setattr(_ps_module, "_terminate_process_tree", _terminate)
        sandbox = ProcessSandbox(executor_argv=["fake-exec"], platform="linux")
        abort = asyncio.Event()
        task = asyncio.create_task(
            sandbox.run(
                SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=30),
                ["echo", "hi"],
                container_id="c",
                abort_event=abort,
            )
        )
        await started.wait()
        abort.set()
        with pytest.raises(RuntimeProviderError, match="tree stuck"):
            await task


class TestCleanupTemp:
    def test_cleanup_temp_swallows_oserror_for_a_directory(self, tmp_path: Path) -> None:
        directory = tmp_path / "cannot-unlink-dir"
        directory.mkdir()
        _ps_module._cleanup_temp(str(directory))
        assert directory.exists()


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

    async def test_host_backed_command_keeps_control_files_private(self, tmp_path: Path) -> None:
        from farna.core.pipeline_engine.node_runner import (
            _SANDBOX_LOG_PATH,
            _sandbox_command_argv_for_provider,
            _sandbox_map_exec_environment,
        )

        folder = tmp_path / "host-workspace"
        folder.mkdir()
        keep = folder / "keep.txt"
        keep.write_text("host data", encoding="utf-8")
        provider = LocalRuntimeProvider(sandbox=ProcessSandbox())
        spec = WorkspaceSpec(
            environment_profile_id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            image_ref="local",
            capabilities=["shell"],
            timeout_seconds=30,
            egress_policy="none",
            host_workspace_path=str(folder),
        )
        ref = await provider.create_workspace(spec)
        control_dir = Path(provider._control_dirs[ref])
        try:
            await provider.write_file(ref, "/home/user/schemas/node-1/input.active.json", b"{}")
            mapped_prompt = provider.map_agent_text(ref, "schema=/home/user/schemas/node-1/input.active.json output=/home/user/output.json")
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
            assert (control_dir / "output.json").read_bytes() == mapped_prompt.encode("utf-8")
            assert (control_dir / "schema_env.txt").read_text(encoding="utf-8").strip() == "SCHEMA_OK"
            assert (folder / "workspace_change.txt").read_text(encoding="utf-8").strip() == "HOST_OK"
            assert sorted(path.name for path in folder.iterdir()) == ["keep.txt", "workspace_change.txt"]
        finally:
            await provider.destroy_workspace(ref)
        assert folder.is_dir()
        assert keep.read_text(encoding="utf-8") == "host data"
        assert not await asyncio.to_thread(control_dir.exists)

    async def test_node_shaped_command_with_space_and_non_ascii_workspace(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Real executor: exact mapped /home/user command on a space+non-ASCII path."""
        import farna.core.runtime_provider.local as local_mod
        from farna.core.pipeline_engine.node_runner import (
            _SANDBOX_LOG_PATH,
            _sandbox_command_argv_for_provider,
            _sandbox_map_exec_environment,
        )

        spaced_ws = tmp_path / "ws space \u00e9"
        spaced_ws.mkdir()
        monkeypatch.setattr(local_mod.tempfile, "mkdtemp", lambda *args, **kwargs: str(spaced_ws))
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
            await provider.write_file(ref, "/home/user/prompt.md", b"REAL_NONASCII_SPACE_PROMPT")
            (spaced_ws / "schemas").mkdir()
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
            assert await provider.read_file(ref, "/home/user/output.json") == b"REAL_NONASCII_SPACE_PROMPT"
            schema_written = (await provider.read_file(ref, "/home/user/schema.txt")).decode("utf-8", errors="replace").strip()
            assert schema_written == "SCHEMA_OK"
            log_text = (await provider.read_file(ref, "/home/user/agent.log")).decode("utf-8", errors="replace")
            assert "NODE_OK" in log_text
            assert not (spaced_ws / ".farna-sandbox.cmd").exists()
        finally:
            await provider.destroy_workspace(ref)

    async def test_timeout_kill_leaves_no_child_process(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_ps_module, "_COMMAND_TIMEOUT_GRACE_SECONDS", -1.0)
        marker = f"FAR3279_MXC_TIMEOUT_MARKER_{uuid.uuid4().hex}"
        ws = tmp_path / "ws"
        ws.mkdir()
        if sys.platform == "win32":
            stall_script = ws / f".stall-{marker}.cmd"
            stall_script.write_text("@echo off\r\n:loop\r\nfor /l %%i in (1,1,1000000) do @rem\r\ngoto loop\r\n", encoding="utf-8", newline="")
            command = ["cmd.exe", "/d", "/c", stall_script.name]
        else:
            command = ["sh", "-c", "sleep 60 & echo $! > child.pid; wait", marker]
        result = await ProcessSandbox().run(
            SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=3),
            command,
            container_id="real-timeout-kill",
        )
        assert result.exit_code == -1
        assert result.timed_out is True
        assert "timed out" in result.stderr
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
            assert not _pid_alive(child_pid), f"child process {child_pid} survived the timeout kill"

    async def test_cancelling_run_kills_real_executor_tree(self, tmp_path: Path) -> None:
        marker = f"FAR3279_MXC_CANCEL_MARKER_{uuid.uuid4().hex}"
        ws = tmp_path / "ws"
        ws.mkdir()
        if sys.platform == "win32":
            stall_script = ws / f".stall-{marker}.cmd"
            stall_script.write_text("@echo off\r\n:loop\r\nfor /l %%i in (1,1,1000000) do @rem\r\ngoto loop\r\n", encoding="utf-8", newline="")
            command = ["cmd.exe", "/d", "/c", stall_script.name]
        else:
            command = ["sh", "-c", "sleep 60 & echo $! > child.pid; wait", marker]
        sandbox = ProcessSandbox()
        task = asyncio.create_task(
            sandbox.run(
                SandboxPolicy(workspace_dir=str(ws), command_timeout_seconds=60),
                command,
                container_id="real-cancel-tree",
            )
        )
        try:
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
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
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
                assert not _pid_alive(child_pid), f"child process {child_pid} survived run cancellation"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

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


def test_sandbox_policy_control_dir_is_granted_readwrite_without_changing_cwd(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    request = build_sandbox_request(
        SandboxPolicy(workspace_dir=str(workspace), control_dir=str(control)),
        ["echo", "hi"],
        container_id="control-dir",
        platform="linux",
    )
    assert request["process"]["cwd"] == str(workspace.resolve())
    readwrite = request["filesystem"]["readwritePaths"]
    assert str(workspace.resolve()) in readwrite
    assert str(control.resolve()) in readwrite
