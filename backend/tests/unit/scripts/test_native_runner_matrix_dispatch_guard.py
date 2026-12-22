"""Unit tests for the native-runner-matrix dispatch guard (FAR-3494).

A manual ``workflow_dispatch`` from a non-main ref cannot run the signing-key
gated bundle job or the matrix job that needs it, so without the guard the run
would conclude SUCCESS having proved nothing (the FAR-2152 class). These tests
pin the guard's behaviour and the workflow wiring that makes it fire.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import yaml

for parent in Path(__file__).resolve().parents:
    guard_path = parent / ".github" / "scripts" / "native_runner_matrix_dispatch_guard.py"
    if guard_path.exists():
        break
else:
    raise RuntimeError("Could not find .github/scripts/native_runner_matrix_dispatch_guard.py")

WORKFLOW_PATH = parent / ".github" / "workflows" / "native-runner-matrix.yml"

_loader = SourceFileLoader("native_runner_matrix_dispatch_guard", str(guard_path))
_module = module_from_spec(spec_from_loader("native_runner_matrix_dispatch_guard", _loader))
sys.modules["native_runner_matrix_dispatch_guard"] = _module
_loader.exec_module(_module)
guard: Any = _module


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "native-runner-matrix.yml root is not a mapping"
    return data


def _jobs() -> dict[str, Any]:
    jobs = _workflow().get("jobs") or {}
    assert isinstance(jobs, dict), "native-runner-matrix.yml jobs is not a mapping"
    return jobs


def _guard_step() -> dict[str, Any]:
    guard_job = _jobs().get("dispatch-guard")
    assert isinstance(guard_job, dict), "native-runner-matrix.yml no longer declares a dispatch-guard job"
    for step in guard_job.get("steps") or []:
        if isinstance(step, dict) and "native_runner_matrix_dispatch_guard.py" in str(step.get("run") or ""):
            return step
    raise AssertionError("dispatch-guard does not run .github/scripts/native_runner_matrix_dispatch_guard.py")


def test_dispatch_error_accepts_only_main() -> None:
    assert guard.dispatch_error("refs/heads/main") is None
    for rejected in (None, "", "   ", "refs/heads/feature", "refs/heads/main-2", "main", "refs/tags/v1"):
        error = guard.dispatch_error(rejected)
        assert error is not None, f"{rejected!r} must be rejected"
        assert "refs/heads/main" in error


def test_main_exits_nonzero_with_an_error_annotation_for_a_non_main_ref(
    monkeypatch: Any,
    capsys: Any,
) -> None:
    monkeypatch.setenv("DISPATCH_REF", "refs/heads/feature")
    assert guard.main() == 1
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "refs/heads/feature" in out
    monkeypatch.setenv("DISPATCH_REF", "refs/heads/main")
    assert guard.main() == 0


def test_workflow_runs_the_guard_for_dispatch_only_before_any_other_job() -> None:
    jobs = _jobs()
    guard_job = jobs.get("dispatch-guard")
    assert isinstance(guard_job, dict)
    assert str(guard_job.get("if") or "") == "github.event_name == 'workflow_dispatch'"
    assert not guard_job.get("needs"), "dispatch-guard must be standalone so a skipped guard cannot skip scheduled/push runs"
    assert next(iter(jobs)) == "dispatch-guard"
    for job_id, job in jobs.items():
        if isinstance(job, dict):
            assert "dispatch-guard" not in str(job.get("needs") or ""), f"job {job_id!r} must not need dispatch-guard"


def test_workflow_guard_step_maps_the_dispatch_ref() -> None:
    env = _guard_step().get("env") or {}
    assert env.get("DISPATCH_REF") == "${{ github.ref }}"


def test_workflow_keeps_the_main_only_signing_gate() -> None:
    bundle = _jobs().get("bundle")
    assert isinstance(bundle, dict), "the bundle job disappeared"
    assert str(bundle.get("if") or "") == "github.ref == 'refs/heads/main'"
    matrix = _jobs().get("native-runner-matrix")
    assert isinstance(matrix, dict), "the native-runner-matrix job disappeared"
    assert "needs.bundle.result == 'success'" in str(matrix.get("if") or "")
