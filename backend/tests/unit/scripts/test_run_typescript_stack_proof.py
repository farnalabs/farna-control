"""Unit tests for the platform-safe invocation helpers in scripts/run_typescript_stack_proof.py.

On Windows ``shutil.which("pnpm")`` resolves to ``pnpm.CMD``, which
``CreateProcess`` cannot execute directly (``WinError 193``). These tests pin
the command resolution that wraps ``.cmd``/``.bat`` shims through
``cmd.exe /d /s /c`` with one raw command line (not an argv list, which
``subprocess`` re-quotes with backslash-escaped inner quotes that cmd.exe
misparses for paths/arguments containing spaces or parentheses), show that
``_run_command`` and the version probe use that resolved command, and prove
that ``live_toolchain_unavailable_reason`` reports a tool that
``shutil.which`` resolves but cannot actually launch or that cannot satisfy
the pinned toolchain (so the live proof test skips instead of failing with
``StackProofError`` on such a host).
"""

from __future__ import annotations

import os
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
_WINDOWS_PNPM_X86 = r"C:\Program Files (x86)\nodejs\pnpm.CMD"
_WINDOWS_NPM = r"C:\Program Files\nodejs\npm.cmd"
_COMSPEC = r"C:\Windows\System32\cmd.exe"
_WINDOWS_PNPM_PROBE = f'{_COMSPEC} /d /s /c ""{_WINDOWS_PNPM}" --version"'
_WINDOWS_NPM_PROBE = f'{_COMSPEC} /d /s /c ""{_WINDOWS_NPM}" --version"'


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["tool"], returncode, stdout, stderr)


def _install_which(
    monkeypatch: pytest.MonkeyPatch,
    mapping: dict[str, str | None],
    seen_paths: list[str | None] | None = None,
) -> None:
    def fake_which(name: str, path: str | None = None) -> str | None:
        if seen_paths is not None:
            seen_paths.append(path)
        return mapping.get(name)

    monkeypatch.setattr(mod.shutil, "which", fake_which)


def _fake_run(monkeypatch: pytest.MonkeyPatch, calls: list[str | list[str]], result: Any) -> None:
    def fake(cmd: str | list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd if isinstance(cmd, str) else list(cmd))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(mod.subprocess, "run", fake)


def _manifest_stub(versions: dict[str, str] | None = None) -> Any:
    pinned = {"toolchain": "12.30.1"} if versions is None else versions
    stack = SimpleNamespace(
        id=mod.TYPESCRIPT_PNPM_VITEST_STACK_ID,
        support_window="Node 26",
        versions=pinned,
    )
    return SimpleNamespace(supported_stacks=[stack])


def _tool_kind(command: str | list[str]) -> str:
    text = command if isinstance(command, str) else " ".join(command)
    lowered = text.lower()
    if "pnpm" in lowered:
        return "pnpm"
    if "npm" in lowered:
        return "npm"
    if "node" in lowered:
        return "node"
    return ""


def _tool_aware_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failures: dict[str, BaseException] | None = None,
    outputs: dict[str, str] | None = None,
) -> list[str | list[str]]:
    failure_map = failures or {}
    output_map = outputs or {}
    calls: list[str | list[str]] = []

    def fake(cmd: str | list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd if isinstance(cmd, str) else list(cmd))
        kind = _tool_kind(cmd)
        if kind in failure_map:
            raise failure_map[kind]
        stdout = output_map.get(kind)
        if stdout is None:
            stdout = "v26.14.0\n" if kind == "node" else "12.30.1\n"
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(mod.subprocess, "run", fake)
    return calls


# ---------------------------------------------------------------------------
# Platform-safe command resolution
# ---------------------------------------------------------------------------
def test_resolve_tool_command_resolves_a_unix_binary(monkeypatch):
    _install_which(monkeypatch, {"pnpm": "/usr/local/bin/pnpm"})

    argv = mod.resolve_tool_command(["pnpm", "install", "--frozen-lockfile"], env={"PATH": "/usr/local/bin"})

    assert argv == ["/usr/local/bin/pnpm", "install", "--frozen-lockfile"]


def test_resolve_tool_command_resolves_against_the_provided_env_path(monkeypatch):
    seen_paths: list[str | None] = []
    _install_which(monkeypatch, {"pnpm": "/boot/pnpm"}, seen_paths)

    argv = mod.resolve_tool_command(["pnpm", "install"], env={"PATH": "/boot"})

    assert argv == ["/boot/pnpm", "install"]
    assert seen_paths == ["/boot"]


def test_resolve_tool_command_isolated_env_without_path_does_not_use_ambient_path(monkeypatch):
    seen_paths: list[str | None] = []

    def fake_which(name: str, path: str | None = None) -> str | None:
        del name
        seen_paths.append(path)
        return "/ambient/pnpm" if path is None else None

    monkeypatch.setattr(mod.shutil, "which", fake_which)

    argv = mod.resolve_tool_command(["pnpm", "install"], env={})

    assert argv == ["pnpm", "install"]
    assert seen_paths == [""]


def test_resolve_tool_command_routes_a_windows_cmd_shim_through_comspec(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})

    argv = mod.resolve_tool_command(
        ["pnpm", "install", "--frozen-lockfile"],
        env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
    )

    assert argv[:4] == [_COMSPEC, "/d", "/s", "/c"]
    assert argv[4] == f'"{_WINDOWS_PNPM}" install --frozen-lockfile'


def test_resolve_tool_command_quotes_a_parenthesised_shim_path(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM_X86})

    argv = mod.resolve_tool_command(["pnpm", "install"], env={"PATH": r"C:\Program Files (x86)\nodejs", "COMSPEC": _COMSPEC})

    assert argv == [_COMSPEC, "/d", "/s", "/c", f'"{_WINDOWS_PNPM_X86}" install']
    assert mod._process_command(argv) == f'{_COMSPEC} /d /s /c ""{_WINDOWS_PNPM_X86}" install"'


def test_resolve_tool_command_quotes_arguments_with_spaces(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})
    temp_prefix = r"C:\Users\John Doe\Temp\pnpm-tools"

    argv = mod.resolve_tool_command(
        ["pnpm", "install", "--prefix", temp_prefix],
        env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
    )

    expected_script = f'"{_WINDOWS_PNPM}" install --prefix "{temp_prefix}"'
    assert argv[4] == expected_script
    assert mod._process_command(argv) == f'{_COMSPEC} /d /s /c "{expected_script}"'


def test_resolve_tool_command_wraps_an_absolute_cmd_path_without_which(monkeypatch):
    _install_which(monkeypatch, {})

    argv = mod.resolve_tool_command(
        [_WINDOWS_NPM, "install", "--prefix", "tools"],
        env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
    )

    assert argv == [_COMSPEC, "/d", "/s", "/c", f'"{_WINDOWS_NPM}" install --prefix tools']


def test_resolve_tool_command_defaults_to_cmd_exe_without_comspec(monkeypatch):
    monkeypatch.delenv("COMSPEC", raising=False)
    _install_which(monkeypatch, {"pnpm": r"C:\nodejs\pnpm.bat"})

    argv = mod.resolve_tool_command(["pnpm", "--version"], env={"PATH": r"C:\nodejs"})

    assert argv == ["cmd.exe", "/d", "/s", "/c", r"C:\nodejs\pnpm.bat --version"]


def test_resolve_tool_command_uses_ambient_comspec_when_env_has_none(monkeypatch):
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    _install_which(monkeypatch, {})

    argv = mod.resolve_tool_command([_WINDOWS_PNPM, "--version"], env={"PATH": r"C:\Program Files\nodejs"})

    assert argv == [_COMSPEC, "/d", "/s", "/c", f'"{_WINDOWS_PNPM}" --version']


def test_resolve_tool_command_uses_ambient_comspec_without_env(monkeypatch):
    monkeypatch.setenv("COMSPEC", _COMSPEC)

    argv = mod.resolve_tool_command([_WINDOWS_PNPM, "--version"])

    assert argv == [_COMSPEC, "/d", "/s", "/c", f'"{_WINDOWS_PNPM}" --version']


def test_resolve_tool_command_rejects_a_double_quote_argument(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})

    with pytest.raises(mod.StackProofError, match="double quote"):
        mod.resolve_tool_command(
            ["pnpm", "--prefix", 'bad"argument'],
            env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
        )


def test_resolve_tool_command_rejects_a_percent_argument(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})

    with pytest.raises(mod.StackProofError, match="percent sign"):
        mod.resolve_tool_command(
            ["pnpm", "--prefix", r"C:\Users\%USERNAME%\Temp"],
            env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
        )


def test_resolve_tool_command_rejects_a_quoted_argument_ending_in_backslash(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})

    with pytest.raises(mod.StackProofError, match="backslash"):
        mod.resolve_tool_command(
            ["pnpm", "--prefix", "C:\\Users\\John Doe\\"],
            env={"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC},
        )


def test_resolve_tool_command_raises_on_an_empty_command():
    with pytest.raises(mod.StackProofError, match="empty command"):
        mod.resolve_tool_command([])


def test_process_command_passes_non_cmd_argv_through_as_a_list():
    command = ["/usr/local/bin/pnpm", "install"]

    assert mod._process_command(command) == command


def test_run_command_spawns_a_raw_cmd_command_line(monkeypatch):
    _install_which(monkeypatch, {"pnpm": _WINDOWS_PNPM})
    calls: list[str | list[str]] = []
    seen: list[dict[str, object]] = []

    def fake(cmd: str | list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        seen.append(dict(kwargs))
        return _completed()

    monkeypatch.setattr(mod.subprocess, "run", fake)
    env = {"PATH": r"C:\Program Files\nodejs", "COMSPEC": _COMSPEC}

    mod._run_command(["pnpm", "--version"], cwd=Path("/work"), env=env, timeout_seconds=7)

    assert calls == [_WINDOWS_PNPM_PROBE]
    assert seen[0]["cwd"] == Path("/work")
    assert seen[0]["timeout"] == 7
    assert seen[0]["env"] == env


def test_run_command_passes_a_posix_command_as_an_argv_list(monkeypatch):
    _install_which(monkeypatch, {"node": "/usr/local/bin/node"})
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, _completed())

    mod._run_command(["node", "--version"], cwd=Path("/work"), env={"PATH": "/usr/local/bin"}, timeout_seconds=7)

    assert calls == [["/usr/local/bin/node", "--version"]]


# ---------------------------------------------------------------------------
# Version probe failures
# ---------------------------------------------------------------------------
def test_probe_tool_version_reports_a_launch_failure(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, FileNotFoundError("WinError 193"))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is None
    assert "could not be executed" in str(failure)
    assert calls == [["/usr/bin/pnpm", "--version"]]


def test_probe_tool_version_reports_a_nonzero_exit(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, _completed(returncode=1))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is None
    assert failure == "failed with exit code 1"


def test_probe_tool_version_returns_stdout_on_success(monkeypatch):
    _install_which(monkeypatch, {})
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, _completed(stdout="12.30.1\n"))

    completed, failure = mod._probe_tool_version(["/usr/bin/pnpm", "--version"])

    assert completed is not None
    assert completed.stdout == "12.30.1\n"
    assert failure is None


def test_probe_tool_version_runs_a_cmd_shim_as_a_raw_command_line(monkeypatch):
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    _install_which(monkeypatch, {})
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, _completed(stdout="12.30.1\n"))

    mod._probe_tool_version([_WINDOWS_PNPM, "--version"])

    assert calls == [_WINDOWS_PNPM_PROBE]


def test_probe_tool_version_reports_a_token_that_cannot_be_quoted(monkeypatch):
    calls: list[str | list[str]] = []
    _fake_run(monkeypatch, calls, _completed())

    completed, failure = mod._probe_tool_version([_WINDOWS_PNPM, r"C:\bad%path"])

    assert completed is None
    assert "could not be prepared for execution" in str(failure)
    assert "percent sign" in str(failure)
    assert not calls


# ---------------------------------------------------------------------------
# Pinned pnpm resolution and npm bootstrap fallback
# ---------------------------------------------------------------------------
def test_resolve_pnpm_bootstraps_via_npm_when_pnpm_is_unusable(tmp_path, monkeypatch):
    workdir = tmp_path / "fixture"
    workdir.mkdir()
    _install_which(monkeypatch, {"pnpm": "/usr/bin/pnpm", "npm": "/usr/bin/npm"})
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake(cmd: str | list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = [cmd] if isinstance(cmd, str) else list(cmd)
        calls.append((command, dict(kwargs)))
        if "install" in command:
            return _completed()
        if command[0] == "/usr/bin/pnpm":
            if "pnpm-tools" not in str(kwargs["env"].get("PATH", "")):
                raise FileNotFoundError("WinError 193")
            return _completed(stdout="12.30.1\n")
        raise RuntimeError(f"unexpected command {command!r}")

    monkeypatch.setattr(mod.subprocess, "run", fake)

    env, resolution = mod._resolve_pnpm(workdir, "12.30.1", 60)

    bin_dir = tmp_path / "pnpm-tools" / "node_modules" / ".bin"
    assert env["PATH"].startswith(f"{bin_dir}{os.pathsep}")
    assert resolution.value == "pnpm 12.30.1 installed into the isolated proof workspace with npm"
    assert calls[0][0] == ["/usr/bin/pnpm", "--version"]
    assert calls[1][0][:2] == ["/usr/bin/npm", "install"]
    assert calls[1][0][-1] == "pnpm@12.30.1"
    assert calls[2][0] == ["/usr/bin/pnpm", "--version"]


def test_resolve_pnpm_fails_closed_when_pnpm_is_unusable_and_npm_is_missing(tmp_path, monkeypatch):
    workdir = tmp_path / "fixture"
    workdir.mkdir()
    _install_which(monkeypatch, {"pnpm": "/usr/bin/pnpm", "npm": None})

    def fake(cmd: str | list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del cmd
        del kwargs
        raise FileNotFoundError("WinError 193")

    monkeypatch.setattr(mod.subprocess, "run", fake)

    with pytest.raises(mod.StackProofError, match="npm is unavailable to install it"):
        mod._resolve_pnpm(workdir, "12.30.1", 60)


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
    assert calls[1] == _WINDOWS_PNPM_PROBE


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
    assert calls[1] == _WINDOWS_PNPM_PROBE
    assert calls[2] == _WINDOWS_NPM_PROBE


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


def test_live_reason_reports_an_unpinned_pnpm_without_npm_fallback(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": "/usr/local/bin/pnpm",
            "npm": None,
        },
    )
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    _tool_aware_run(monkeypatch, outputs={"pnpm": "12.29.0\n"})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is not None
    assert "pnpm --version reported '12.29.0'" in reason
    assert "expected pinned '12.30.1'" in reason


def test_live_reason_accepts_an_unpinned_pnpm_when_npm_can_bootstrap(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": "/usr/local/bin/pnpm",
            "npm": "/usr/local/bin/npm",
        },
    )
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    calls = _tool_aware_run(monkeypatch, outputs={"pnpm": "12.29.0\n", "npm": "11.21.3\n"})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is None
    assert calls[1] == ["/usr/local/bin/pnpm", "--version"]
    assert calls[2] == ["/usr/local/bin/npm", "--version"]


def test_live_reason_accepts_npm_when_pnpm_is_missing(monkeypatch):
    _install_which(
        monkeypatch,
        {
            "node": "/usr/local/bin/node",
            "pnpm": None,
            "npm": _WINDOWS_NPM,
        },
    )
    monkeypatch.setenv("COMSPEC", _COMSPEC)
    monkeypatch.setattr(mod, "load_manifest", _manifest_stub)
    calls = _tool_aware_run(monkeypatch, outputs={"npm": "11.21.3\n"})

    reason = mod.live_toolchain_unavailable_reason()

    assert reason is None
    assert calls[1] == _WINDOWS_NPM_PROBE


def test_live_reason_reports_a_tuple_without_a_pinned_pnpm(monkeypatch):
    _install_which(monkeypatch, {"node": "/usr/local/bin/node"})
    monkeypatch.setattr(mod, "load_manifest", lambda: _manifest_stub(versions={}))
    _tool_aware_run(monkeypatch)

    reason = mod.live_toolchain_unavailable_reason()

    assert reason == "typescript-pnpm-vitest tuple does not pin a pnpm toolchain version"
