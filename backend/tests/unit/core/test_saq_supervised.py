"""Coverage for :mod:`farna.core.saq_supervised` (FAR-3115).

The wrapper is the runs worker's kernel-backstop shim: it arms the declared
parent-death signal (only when a parent is declared) and then execs the exact
SAQ argv, unchanged — including the launcher's ``-B`` (no bytecode) interpreter
flag, so the re-exec behaves like the original launch. ``os.execvpe`` is
replaced by a recorder so no real exec happens; the assertions pin the argv, the
environment and whether the arm call ran. On Windows ``os.execv*`` is replaced
by ``subprocess.call`` with the same argv and environment, and the child's
return code becomes the wrapper's ``SystemExit`` code.
"""

from __future__ import annotations

import os
import runpy
import sys
from typing import Any

import pytest

from farna.core import saq_supervised
from farna.launcher import env_contract, parent_liveness


def _record_exec(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _exec(executable: str, argv: list[str], environ: Any) -> None:
        calls.append({"executable": executable, "argv": argv, "environ": environ})

    monkeypatch.setattr(saq_supervised.os, "execvpe", _exec)
    return calls


def _record_subprocess(monkeypatch: pytest.MonkeyPatch, *, returncode: int) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _call(argv: list[str], **kwargs: Any) -> int:
        calls.append({"argv": argv, "kwargs": kwargs})
        return returncode

    monkeypatch.setattr(saq_supervised.subprocess, "call", _call)
    return calls


def test_direct_launch_execs_saq_unchanged_without_arming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No declared parent: arm is never called, and the SAQ argv is unchanged."""
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    arm_calls: list[int] = []
    monkeypatch.setattr(
        parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected_parent: arm_calls.append(expected_parent),
    )
    exec_calls = _record_exec(monkeypatch)

    saq_supervised.main(["farna.core.saq_worker.runs_settings"])

    assert arm_calls == []
    assert exec_calls == [
        {
            "executable": sys.executable,
            "argv": [sys.executable, "-B", "-m", "saq", "farna.core.saq_worker.runs_settings"],
            "environ": saq_supervised.os.environ,
        }
    ]


def test_supervised_launch_arms_the_declared_parent_then_execs_the_same_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared parent: arm the guard with that pid, then exec SAQ unchanged."""
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4242")
    arm_calls: list[int] = []
    monkeypatch.setattr(
        parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected_parent: arm_calls.append(expected_parent) or True,
    )
    exec_calls = _record_exec(monkeypatch)

    saq_supervised.main(["farna.core.saq_worker.runs_settings"])

    assert arm_calls == [4242]
    assert exec_calls == [
        {
            "executable": sys.executable,
            "argv": [sys.executable, "-B", "-m", "saq", "farna.core.saq_worker.runs_settings"],
            "environ": saq_supervised.os.environ,
        }
    ]


def test_bare_invocation_defaults_to_the_runs_settings_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No args: exec the SAME settings module the launcher's shim passes."""
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    monkeypatch.setattr(parent_liveness, "arm_parent_death_signal_or_exit", lambda _expected: False)
    exec_calls = _record_exec(monkeypatch)

    saq_supervised.main([])

    assert exec_calls == [
        {
            "executable": sys.executable,
            "argv": [sys.executable, "-B", "-m", "saq", saq_supervised.RUNS_SETTINGS_MODULE],
            "environ": saq_supervised.os.environ,
        }
    ]
    assert saq_supervised.RUNS_SETTINGS_MODULE == "farna.core.saq_worker.runs_settings"


def test_module_entry_point_execs_saq_via_the_main_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``python -m farna.core.saq_supervised`` entry runs main() for real.

    ``runpy`` executes the module as ``__main__`` in-process, so the guard line
    (and the call under it) is genuinely exercised rather than excluded. The
    exec target is replaced by a recorder, so no process is replaced.
    """
    monkeypatch.delenv(env_contract.SUPERVISED_PARENT_ENV, raising=False)
    monkeypatch.setattr(parent_liveness, "arm_parent_death_signal_or_exit", lambda _expected: False)
    exec_calls = _record_exec(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["farna.core.saq_supervised"])
    # runpy warns when the module is already imported; run it as a fresh
    # __main__ and put the imported module back afterwards untouched.
    saved = sys.modules.pop(saq_supervised.__name__, None)
    try:
        runpy.run_module(saq_supervised.__name__, run_name="__main__")
    finally:
        if saved is not None:
            sys.modules[saq_supervised.__name__] = saved

    assert exec_calls == [
        {
            "executable": sys.executable,
            "argv": [sys.executable, "-B", "-m", "saq", saq_supervised.RUNS_SETTINGS_MODULE],
            "environ": saq_supervised.os.environ,
        }
    ]


def test_saq_argv_keeps_the_no_bytecode_flag_and_defaults_to_the_runs_settings_module() -> None:
    """A bare invocation execs `python -B -m saq <RUNS_SETTINGS_MODULE>`."""
    expected_bare = ["/usr/bin/python3", "-B", "-m", "saq", saq_supervised.RUNS_SETTINGS_MODULE]
    assert saq_supervised.saq_argv([], executable="/usr/bin/python3") == expected_bare
    explicit = ["farna.core.saq_worker.runs_settings"]
    expected_explicit = ["/usr/bin/python3", "-B", "-m", "saq", *explicit]
    assert saq_supervised.saq_argv(explicit, executable="/usr/bin/python3") == expected_explicit


def test_windows_runs_saq_as_a_child_instead_of_execvpe_and_propagates_the_return_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows: run the exact SAQ argv as a child, never ``os.execvpe`` (FAR-2346)."""
    monkeypatch.setenv(env_contract.SUPERVISED_PARENT_ENV, "4242")
    arm_calls: list[int] = []
    monkeypatch.setattr(
        parent_liveness,
        "arm_parent_death_signal_or_exit",
        lambda expected_parent: arm_calls.append(expected_parent) or True,
    )
    monkeypatch.setattr(saq_supervised, "is_windows", lambda: True)
    monkeypatch.setenv("FARNA_CONTROL_TEST_WINDOWS_CHILD_ENV", "kept")
    exec_calls = _record_exec(monkeypatch)
    subprocess_calls = _record_subprocess(monkeypatch, returncode=3)

    with pytest.raises(SystemExit) as excinfo:
        saq_supervised.main(["farna.core.saq_worker.runs_settings"])

    assert excinfo.value.code == 3
    assert arm_calls == [4242]
    assert not exec_calls
    assert subprocess_calls == [
        {
            "argv": [sys.executable, "-B", "-m", "saq", "farna.core.saq_worker.runs_settings"],
            "kwargs": {"env": dict(os.environ)},
        }
    ]
