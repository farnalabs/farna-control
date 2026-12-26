"""Unit tests for scripts/run_test_suite_quality.py wrapper defaults (FAR-3481).

Pins the Windows-reliability fix: the per-test timeout default leaves room for
the whole-tree dead-fixture scan, the Windows auto job count is capped at 2,
and an xdist worker crash is surfaced with a timeout diagnostic instead of
being left as the opaque "node down" crash.
"""

from __future__ import annotations

import subprocess
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_test_suite_quality.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_test_suite_quality.py)")

_loader = SourceFileLoader("run_test_suite_quality", str(script_path))
_spec = spec_from_loader("run_test_suite_quality", _loader)
assert _spec is not None
mod = module_from_spec(_spec)
_loader.exec_module(mod)

_CRASH_OUTPUT = "[gw1] node down: Not properly terminated\nworker 'gw1' crashed while running 'tests/architecture/test_test_suite_quality.py::test_no_dead_fixtures'\n"


def _per_test_timeout(command: list[str]) -> int:
    """Return the ``N`` in the pytest-timeout ``--timeout=N`` flag of *command*."""
    for arg in command:
        if arg.startswith("--timeout="):
            return int(arg.split("=", 1)[1])
    raise AssertionError(f"no --timeout flag in command: {command}")


def test_default_timeout_leaves_headroom_for_whole_tree_dead_fixture_scan() -> None:
    """FAR-3481: the scoped dead-fixture lens parses the whole tree inside its
    test (~70s on the Linux dev box, ~122s on Windows), so the 120s default
    timed out and killed the xdist worker. The default must stay >= 600s."""
    args = mod._build_parser().parse_args([])
    command = mod._build_pytest_command(args, "2")
    timeout = _per_test_timeout(command)
    assert timeout >= 600
    assert args.timeout == mod._DEFAULT_TIMEOUT_SECONDS


def test_windows_auto_jobs_are_capped_at_two() -> None:
    """Windows auto mode must not fan out one whole-tree parser per core."""
    assert mod._resolve_jobs("auto", cpu_count=16, platform_name="win32") == "2"


def test_windows_auto_jobs_still_honour_a_single_cpu() -> None:
    """The cap never invents workers a 1-CPU box cannot run."""
    assert mod._resolve_jobs("auto", cpu_count=1, platform_name="win32") == "1"


def test_linux_auto_jobs_keep_the_eight_worker_cap() -> None:
    """The Windows cap must not regress the Linux default."""
    assert mod._resolve_jobs("auto", cpu_count=16, platform_name="linux") == "8"


def test_linux_auto_jobs_follow_cpu_count_below_the_cap() -> None:
    """Linux derives its worker count from CPU count while below the cap."""
    assert mod._resolve_jobs("auto", cpu_count=4, platform_name="linux") == "4"


def test_explicit_jobs_bypass_the_windows_auto_cap_and_are_sanitized() -> None:
    """An operator-supplied --jobs stays explicit (sanitized) on Windows."""
    assert mod._resolve_jobs("6", cpu_count=16, platform_name="win32") == "6"
    assert mod._resolve_jobs("4x", cpu_count=16, platform_name="win32") == "4"


def test_xdist_worker_crash_output_is_recognised_as_a_timeout_diagnostic() -> None:
    """The xdist crash signature yields a diagnostic naming timeout and escapes."""
    diagnostic = mod._xdist_crash_diagnostic(_CRASH_OUTPUT, 600)
    assert diagnostic is not None
    assert "timeout" in diagnostic
    assert "--timeout=600" in diagnostic
    assert "--jobs 1" in diagnostic


def test_normal_pytest_failure_has_no_xdist_crash_diagnostic() -> None:
    """A normal scanner assertion failure must not be mislabelled as a crash."""
    output = "1 failed, 211 passed in 30.00s\n"
    assert mod._xdist_crash_diagnostic(output, 600) is None


def test_xdist_crash_with_timeout_disabled_does_not_blame_a_timeout() -> None:
    """With ``--timeout 0`` pytest-timeout cannot have fired; say so instead."""
    diagnostic = mod._xdist_crash_diagnostic(_CRASH_OUTPUT, 0)
    assert diagnostic is not None
    assert "disabled" in diagnostic
    assert "--timeout=0s" not in diagnostic


def test_main_prints_the_timeout_diagnostic_when_an_xdist_worker_crashes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Main surfaces the output and the actionable crash diagnostic, preserving rc."""
    result = subprocess.CompletedProcess(args=["pytest"], returncode=1, stdout=_CRASH_OUTPUT, stderr="")
    monkeypatch.setattr(mod.subprocess, "run", lambda *args, **kwargs: result)

    exit_code = mod.main(["--full"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "node down: Not properly terminated" in captured.out
    assert "pytest-timeout" in captured.err


def test_main_returns_pytest_exit_code_without_diagnostic_on_normal_result(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A normal non-zero scanner verdict keeps its exit code and adds no crash hint."""
    normal_output = "1 failed, 211 passed in 30.00s\n"
    result = subprocess.CompletedProcess(args=["pytest"], returncode=1, stdout=normal_output, stderr="")
    monkeypatch.setattr(mod.subprocess, "run", lambda *args, **kwargs: result)

    exit_code = mod.main(["--full"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "1 failed, 211 passed" in captured.out
    assert "pytest-xdist worker exited abruptly" not in captured.err
