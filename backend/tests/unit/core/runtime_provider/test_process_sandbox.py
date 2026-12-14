"""ProcessSandbox adapter tests: policy construction, fail-closed, and real proofs.

Pure/contract tests run everywhere (the fake executor in ``_fake_executor`` is the
CI path). The ``TestRealMxcExecutor`` class runs against the pinned v1.0.0
``wxc-exec.exe`` when it is present on this host and skips otherwise — it is
local evidence, never a network-dependent CI test.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

from farna.core.runtime_provider import process_sandbox as _ps_module
from farna.core.runtime_provider.process_sandbox import (
    LOCAL_SANDBOX_ENGINE,
    LocalSandboxConfigError,
    ProcessSandbox,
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


REAL_EXECUTOR = r"C:\Users\dunca\AppData\Local\Temp\opencode\mxc-spike\art\mxc-src\src\target\x86_64-pc-windows-msvc\release\wxc-exec.exe"
_REAL_PRESENT = Path(REAL_EXECUTOR).exists()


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
        assert local_unsupported_controls({}, "selected") is not None
        assert local_unsupported_controls({"sandbox": {"engine": "mxc"}}, "outbound") is None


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
            raise SandboxExecutorUnavailableError("No OS-sandbox executor found on this host")

        monkeypatch.setattr(_ps_module, "discover_executor", _missing)
        status = await _ps_module.local_runner_status()
        assert status.state == "executor_missing"

    async def test_local_runner_status_unusable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _unusable(**kwargs: object) -> object:
            raise SandboxExecutorUnavailableError("probe exited 1: broken")

        monkeypatch.setattr(_ps_module, "discover_executor", _unusable)
        status = await _ps_module.local_runner_status()
        assert status.state == "executor_unusable"

    def test_peek_discovery_cache_reports_populated_entry(self) -> None:
        _clear_cache()
        info = _ps_module.SandboxExecutorInfo(path="wxc-exec.exe", tier="t", needs_dacl_augmentation=False)
        _ps_module._DISCOVERY_CACHE[("k", 0.0)] = info
        try:
            assert _ps_module.peek_discovery_cache() is info
        finally:
            _clear_cache()

    def test_peek_discovery_cache_empty_is_none(self) -> None:
        _clear_cache()
        assert _ps_module.peek_discovery_cache() is None

    def test_stat_executor_missing_raises_typed(self, tmp_path: Path) -> None:
        with pytest.raises(SandboxExecutorUnavailableError, match="does not exist"):
            _ps_module._stat_executor(str(tmp_path / "nope.bin"))

    async def test_run_start_failure_raises_typed(self, tmp_path: Path) -> None:
        sandbox = ProcessSandbox(executor_argv=[str(tmp_path / "no-such-executor.exe")])
        with pytest.raises(SandboxExecutorUnavailableError):
            await sandbox.run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hi"], container_id="c")

    def test_command_line_quotes_tokens_with_spaces(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo hello world"], container_id="c")
        assert request["process"]["commandLine"] == 'cmd /c "echo hello world"'

    def test_single_token_command_line_is_verbatim(self, tmp_path: Path) -> None:
        request = build_sandbox_request(SandboxPolicy(workspace_dir=str(tmp_path)), ["solo-command"], container_id="c")
        assert request["process"]["commandLine"] == "solo-command"


class TestProbeAndRunEdgeCases:
    class _FakeProc:
        def __init__(self, *, returncode: int | None, stdout: bytes = b"", stderr: bytes = b"") -> None:
            self.returncode = returncode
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
        with pytest.raises(SandboxExecutorUnavailableError, match="could not be started"):
            await _ps_module._run_probe("missing-exec")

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

    async def test_run_timeout_kills_and_reports(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        proc = self._FakeProc(returncode=None)

        async def _spawn(*args: object, **kwargs: object) -> object:
            return proc

        async def _timeout(coro: object, **kwargs: object) -> object:
            await coro  # type: ignore[misc]
            raise TimeoutError

        monkeypatch.setattr(_ps_module.asyncio, "create_subprocess_exec", _spawn)
        monkeypatch.setattr(_ps_module.asyncio, "wait_for", _timeout)
        result = await ProcessSandbox(executor_argv=["fake"]).run(SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=1), ["cmd", "/c", "echo hi"], container_id="c")
        assert result.exit_code == -1
        assert "timed out" in result.stderr

    def test_resolve_uses_install_root_layout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
        binary = _ps_module.platform_executor_name()
        assert binary is not None
        (tmp_path / "mxc").mkdir()
        candidate = tmp_path / "mxc" / binary
        candidate.write_text("x", encoding="utf-8")
        assert resolve_mxc_executor(install_root=str(tmp_path)) == str(candidate)


@pytest.mark.skipif(not _REAL_PRESENT, reason="real wxc-exec.exe not present on this host")
class TestRealMxcExecutor:
    """Local evidence against the pinned v1.0.0 executor (skipped where absent)."""

    @pytest.fixture(autouse=True)
    def _executor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", REAL_EXECUTOR)
        _clear_cache()

    async def test_preseeded_prompt_file_is_readable(self, tmp_path: Path) -> None:
        _clear_cache()
        prompt = tmp_path / "prompt.md"
        prompt.write_text("PRESEEDED_PROMPT_CONTENT_12345", encoding="utf-8")
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "type", str(prompt)], container_id="real-preseed")
        assert result.exit_code == 0
        assert "PRESEEDED_PROMPT_CONTENT_12345" in result.stdout

    async def test_allowed_write_inside_workspace(self, tmp_path: Path) -> None:
        target = tmp_path / "allowed.txt"
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo", "ALLOWED_OK>", str(target)], container_id="real-allowed")
        assert result.exit_code == 0
        assert target.exists()

    async def test_denied_write_outside_workspace(self, tmp_path: Path) -> None:
        outside = Path(tempfile.gettempdir()) / "far3279-real-denied.txt"
        if outside.exists():
            outside.unlink()
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "echo", "DENY>", str(outside)], container_id="real-denied")
        assert result.exit_code != 0
        assert not outside.exists()

    async def test_seeded_secret_absent_from_child(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FERNET_KEY", "SEEDED_FERNET_SECRET_ZZZ")
        monkeypatch.setenv("DATABASE_URL", "postgres://SEEDED_DB_ZZZ")
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path)), ["cmd", "/c", "set"], container_id="real-env")
        assert result.exit_code == 0
        assert "FERNET_KEY" not in result.stdout
        assert "SEEDED_FERNET_SECRET_ZZZ" not in result.stdout
        assert "DATABASE_URL" not in result.stdout
        assert "SEEDED_DB_ZZZ" not in result.stdout

    async def test_egress_denied_while_host_succeeds(self, tmp_path: Path) -> None:
        import asyncio

        host = await asyncio.create_subprocess_exec("curl.exe", "-sS", "-m", "6", "https://1.1.1.1/", "-o", os.devnull, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(host.communicate(), timeout=12)
            host_ok = host.returncode == 0
        except TimeoutError:
            host.kill()
            host_ok = False
        target = tmp_path / "egress.tmp"
        result = await ProcessSandbox().run(SandboxPolicy(workspace_dir=str(tmp_path), command_timeout_seconds=20), ["cmd", "/c", "curl.exe", "-sS", "-m", "6", "https://1.1.1.1/", "-o", str(target)], container_id="real-egress")
        assert host_ok
        assert result.exit_code != 0
