"""Unit tests for the platform-safe invocation helpers in scripts/run_typescript_stack_proof.py.

On Windows ``shutil.which("pnpm")`` resolves to ``pnpm.CMD``, which
``CreateProcess`` cannot execute directly (``WinError 193``). These tests pin
the command resolution that wraps ``.cmd``/``.bat`` shims through the command
interpreter, show that ``_run_command`` uses the resolved argv, and prove that
``live_toolchain_unavailable_reason`` reports a tool that ``shutil.which``
resolves but cannot actually launch (so the live proof test skips instead of
failing with ``StackProofError`` on such a host).
"""

from __future__ import annotations

import subprocess
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_typescript_stack_proof.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_typescript_stack_proof.py)")

_loader = SourceFileLoader("run_typescript_stack_proof", str(script_path))
_spec = spec_from_loader("run_typescript_stack_proof", _loader)
assert _spec is not None
mod = module_from_spec(_spec)
_loader.exec_module(mod)

_WINDOWS_PNPM = r"C:\Program Files\nodejs\pnpm.CMD"
_WINDOWS_NPM = r"C:\Program Files\nodejs\npm.cmd"
_COMSPEC = r"C:\Windows\System32\cmd.exe"


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["tool"], returncode, stdout, stderr)


def _install_which(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str | None]) -> None:
    def fake_which(name: str, path: str | None = None) -> str | None:
        del path
        return mapping.get(name)

    monkeypatch.setattr(mod.shutil, "which", fake_which)


def _fake_run(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], result: Any) -> None:
    def fake(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(mod.subprocess, "run", fake)


def _manifest_stub() -> Any:
    stack = SimpleNamespace(id=mod.TYPESCRIPT_PNPM_VITEST_STACK_ID, support_window="Node 26")
    return SimpleNamespace(supported_stacks=[stack])


def _tool_aware_run(monkeypatch: pytest.MonkeyPatch, *, failures: dict[str, BaseException] | None = None) -> list[list[str]]:
    failures = failures or {}
    calls: list[list[str]] = []

    def fake(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        joined = " ".join(cmd).lower()
        for name, failure in failures.items():
            if name in joined:
                raise failure
        if "node" in joined:
            return subprocess.CompletedProcess(cmd, 0, "v26.14.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "12.30.1\n", "")

    monkeypatch.setattr(mod.subprocess, "run", fake)
    return calls


# ---------------------------------------------------------------------------
# Platform-safe command resolution
# ---------------------------------------------------------------------------
def test_resolve_tool_command_resolves_a_unix_binary(monkeypatch):
    _install_which(monkeypatch, {"pnpm": "/usr/local/bin/pnpm"})

    argv = mod.resolve_tool_command(["pnpm", "install", "--frozen-lockfile"], env={"PATH": "/usr/local/bin"})

    assert argv == ["/usr/local/bin/pnpm", "install", "--frozen-lockfile"]


def test_resolve_tool_command_routes_a_windows_cmd_shim_through_comspec(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})

    argv = mod.resolve_tool_command(
        ["pnpm", "install", "--frozen-lockfile"],
        env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
    )

    assert argv[:3] == [_COMSPEC, "/c", _WINDOWS_PNPM]
    assert argv[3:] == ["install", "--frozen-lockfile"]


def test_resolve_tool_command_wraps_an_absolute_cmd_path_without_which(monkeypatch):
    _install_which(monkeypatch, {})

    argv = mod.resolve_tool_command(
        [_WINDOWS_NPM, "install", "--prefix", "tools"],
        env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
    )

    assert argv == [_COMSPEC, "/c", _WINDOWS_NPM, "install", "--prefix", "tools"]


def test_resolve_tool_command_defaults_to_cmd_exe_without_comspec(monkeypatch):
    monkeypatch.delenv("COMSPEC", raising=False)
    _install_which(monkeypatch, {"pnpm": r"C:\nodejs\pnpm.bat"})

    argv = mod.resolve_tool_command(["pnpm", "--version"], env={"PATH": r"C:\nodejs"})

    assert argv == ["cmd.exe", "/c", r"C:\nodejs\pnpm.bat", "--version"]


def test_resolve_tool_command_uses_ambient_comspec_when_env_has_none(monkeypatch):
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    _install_which(monkeypatch, {})

    argv = mod.resolve_tool_command([_WINDOWS_PNPM, "--version"], env={"PATH": r"C:\Program Files\nodejs"})

    assert argv == [_COMSPEC, "/c", _WINDOWS_PNPM, "--version"]


def test_resolve_tool_command_uses_ambient_comspec_without_env(monkeypatch):
    monkeypatch.setenv("COMSPEC", _COMSPEC)

    argv = mod.resolve_tool_command([_WINDOWS_PNPM, "--version"])

    assert argv == [_COMSPEC, "/c", _WINDOWS_PNPM, "--version"]


def test_resolve_tool_command_raises_on_an_empty_command():
    with pytest.raises(mod.StackProofError, match="empty command"):
        mod.resolve_tool_command([])


def test_run_command_spawns_the_resolved_cmd_shim_command(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})
    calls: list[list[str]] = []
    seen: list[dict[str, object]] = []

    def fake(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        seen.append(dict(kwargs))
        return _completed()

    monkeypatch.setattr(mod.subprocess, "run", fake)
    env = {"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC}

    mod._run_command(["pnpm", "--version"], cwd=Path("/work"), env=env, timeout_seconds=7)

    assert calls == [[_COMSPEC, "/c", _WINDOWS_PNPM, "--version"]]
    assert seen[0]["cwd"] == Path("/work")
    assert seen[0]["timeout"] == 7
    assert seen[0]["env"] == env


# ---------------------------------------------------------------------------
# Version probe failures
# ---------------------------------------------------------------------------
def test_probe_tool_version_reports_a_launch_failure(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, FileNotFoundError("WinError 193"))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is None
    assert "could not be executed" in str(failure)
    assert calls == [["/usr/bin/pnpm", "--version"]]


def test_probe_tool_version_reports_a_nonzero_exit(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, _completed(returncode=1))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is None
    assert failure == "failed with exit code 1"


def test_probe_tool_version_returns_stdout_on_success(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, _completed(stdout="12.30.1\n"))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is not None
    assert completed.stdout == "12.30.1\n"
    assert failure is None


# ---------------------------------------------------------------------------
# live_toolchain_unavailable_reason availability guard
# ---------------------------------------------------------------------------
def test_live_reason_accepts_a_windows_cmd_shim_through_the_wrapped_probe(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": _WINDOWS_PNPM,
            "npm": None,
        },
    )
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    calls = _tool_aware_run(monkeypatch)

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is None
    assert calls[0] == ["/usr/local/bin/node", "--version"]
    assert calls[1] == [_COMSPEC, "/c", _WINDOWS_PNPM, "--version"]


def test_live_reason_reports_a_resolved_but_unlaunchable_tool(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": _WINDOWS_PNPM,
            "npm": None,
        },
    )
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    _tool_aware_run(monkeypatch, failures={"pnpm": FileNotFoundError("WinError 193")})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is not None
    assert "pnpm --version could not be executed" in reason
    assert "WinError 193" in reason


def test_live_reason_falls_through_to_npm_when_pnpm_is_unlaunchable(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": _WINDOWS_PNPM,
            "npm": _WINDOWS_NPM,
        },
    )
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    calls = _tool_aware_run(monkeypatch, failures={"pnpm": FileNotFoundError("WinError 193")})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is None
    assert calls[1] == [_COMSPEC, "/c", _WINDOWS_PNPM, "--version"]
    assert calls[2] == [_COMSPEC, "/c", _WINDOWS_NPM, "--version"]


def test_live_reason_reports_both_unlaunchable_tools(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": _WINDOWS_PNPM,
            "npm": _WINDOWS_NPM,
        },
    )
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    _tool_aware_run(
        monkeypatch,
        failures={
            "pnpm": FileNotFoundError("no pnpm"),
            "npm": FileNotFoundError("no npm"),
        },
    )

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is not None
    assert "pnpm --version could not be executed" in reason
    assert "npm --version could not be executed" in reason


def test_live_reason_reports_both_toolchains_missing(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": None,
            "npm": None,
        },
    )
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    _tool_aware_run(monkeypatch)

    reason = mod.live_toolchain_unavailable_reason()

    assert reason == "neither pnpm nor npm is on PATH"


def test_live_reason_reports_an_unlaunchable_node(monkeypatch):
    _install_which(monkeypatch, {"node": "/usr/local/bin/node"})
    _tool_aware_run(monkeypatch, failures={"node": FileNotFoundError("no node")})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is not None
    assert reason.startswith("node --version could not be executed")
