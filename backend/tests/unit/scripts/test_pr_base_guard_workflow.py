"""Regression tests for ``.github/workflows/pr-base-guard.yml`` (FAR-3809).

The workflow is the PR-time enforcement of the base-branch rule: a pull
request must target ``main`` or the head branch of an open pull request. CI
never executes workflow YAML on its own, so structural drift in the trigger,
the checkout ref, the env wiring or the run command would silently disarm the
guard.

These tests parse the workflow and execute its real ``run:`` block under
``bash`` with a stubbed ``python3``, pinning both the wiring and the
missing-script bootstrap path.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

pytestmark = pytest.mark.posix_only

WORKFLOW_RELATIVE = Path(".github") / "workflows" / "pr-base-guard.yml"
_EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")
_DEFAULT_EXPRESSIONS = {
    "github.token": "ghs_test_token",
    "github.repository": "farnalabs/farna-control",
    "github.event.pull_request.base.ref": "dist/far-3529-base",
    "github.event.pull_request.head.ref": "deliver/far-2-child",
    "github.event.pull_request.number": "4724",
}
_GUARD_ENV_KEYS = ("GH_TOKEN", "REPO", "PR_BASE", "PR_HEAD", "PR_NUMBER")

_FAKE_GUARD = """import json
import os
import sys
from pathlib import Path

payload = {
    "argv": sys.argv[1:],
    "env": {key: os.environ.get(key) for key in ("GH_TOKEN", "REPO", "PR_BASE", "PR_HEAD", "PR_NUMBER")},
}
Path(os.environ["CAPTURE_PATH"]).write_text(json.dumps(payload), encoding="utf-8")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

for _parent in Path(__file__).resolve().parents:
    _workflow_path = _parent / WORKFLOW_RELATIVE
    if _workflow_path.exists():
        REPO_ROOT = _parent
        WORKFLOW_PATH = _workflow_path
        break
else:
    raise RuntimeError(f"Could not find repo root ({WORKFLOW_RELATIVE})")


def _workflow() -> dict:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "pr-base-guard.yml root is not a mapping"
    return data


def _on_block(workflow: dict) -> dict:
    """Return the trigger mapping — PyYAML parses the bare key ``on`` as True."""
    on = workflow.get("on", workflow.get(True))
    assert isinstance(on, dict), "Top-level 'on' block is not a mapping"
    return on


def _runs_guard(step: object) -> bool:
    return isinstance(step, dict) and "scripts/run_check_pr_base.py" in str(step.get("run") or "")


def _guard_job(workflow: dict) -> dict:
    jobs = workflow.get("jobs") or {}
    assert isinstance(jobs, dict), "pr-base-guard.yml jobs is not a mapping"
    matching = [job for job in jobs.values() if isinstance(job, dict) and any(_runs_guard(step) for step in job.get("steps") or [])]
    assert len(matching) == 1, f"expected exactly one job running scripts/run_check_pr_base.py, found {len(matching)}"
    return matching[0]


def _guard_step() -> dict:
    steps = _guard_job(_workflow()).get("steps") or []
    matching = [step for step in steps if _runs_guard(step)]
    assert len(matching) == 1, f"expected exactly one guard run step, found {len(matching)}"
    return matching[0]


def _render(value: str, overrides: dict[str, str] | None = None) -> str:
    values = {**_DEFAULT_EXPRESSIONS, **(overrides or {})}

    def substitute(match: re.Match[str]) -> str:
        expression = match.group(1)
        if expression not in values:
            raise AssertionError(f"Unmapped GitHub expression {expression!r} in pr-base-guard.yml — add it to _DEFAULT_EXPRESSIONS so the step stays executable under test")
        return values[expression]

    return _EXPRESSION.sub(substitute, value)


def _rendered_env(step: dict, overrides: dict[str, str] | None = None) -> dict[str, str]:
    return {key: _render(str(value), overrides) for key, value in (step.get("env") or {}).items()}


def _run_guard_step(
    tmp_path: Path,
    *,
    repo_dir: Path,
    bin_dir: Path,
    overrides: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> CompletedProcess[str]:
    step = _guard_step()
    script = tmp_path / "pr-base-guard-step.sh"
    script.write_text(_render(str(step.get("run") or ""), overrides), encoding="utf-8")
    env = dict(os.environ)
    for key in _GUARD_ENV_KEYS:
        env.pop(key, None)
    env.update(_rendered_env(step, overrides))
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    if extra_env:
        env.update(extra_env)
    bash = shutil.which("bash")
    assert bash is not None, "bash is required to execute the workflow run step"
    return subprocess.run(  # noqa: S603 - fixed argv: resolved bash and a test-owned script path
        [bash, str(script)],
        check=False,
        capture_output=True,
        text=True,
        cwd=repo_dir,
        env=env,
        timeout=30,
    )


def _python3_bin_dir(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    return bin_dir


# --- Trigger, checkout and env wiring ---------------------------------------


def test_trigger_is_pull_request_on_events_that_cover_a_base_change() -> None:
    workflow = _workflow()
    on = _on_block(workflow)

    assert "pull_request_target" not in on, "the guard must run with the read-only pull_request token"
    pull_request = on.get("pull_request")
    assert isinstance(pull_request, dict), "pr-base-guard.yml no longer triggers on pull_request"
    assert set(pull_request.get("types") or []) == {"opened", "reopened", "synchronize", "edited"}


def test_permissions_are_read_only() -> None:
    workflow = _workflow()
    assert workflow.get("permissions") == {"contents": "read", "pull-requests": "read"}


def test_checkout_checks_out_the_guard_from_main_before_the_guard_step() -> None:
    job = _guard_job(_workflow())
    steps = job.get("steps") or []
    checkout_indices = [index for index, step in enumerate(steps) if isinstance(step, dict) and str(step.get("uses") or "").startswith("actions/checkout@")]
    assert len(checkout_indices) == 1, f"expected exactly one actions/checkout step, found {len(checkout_indices)}"
    checkout_index = checkout_indices[0]
    checkout = steps[checkout_index]
    uses = str(checkout.get("uses"))
    ref = uses.split("@", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{40}", ref) is not None, "the checkout action must stay pinned to a commit SHA"
    with_block = checkout.get("with")
    assert isinstance(with_block, dict), "the checkout step has no with: block"
    assert with_block.get("ref") == "main", "the guard must be checked out from main, not from the PR head or base"
    assert with_block.get("persist-credentials") is False
    guard_indices = [index for index, step in enumerate(steps) if _runs_guard(step)]
    assert checkout_index < guard_indices[0], "the guard must be checked out before the guard step runs"


def test_guard_step_wires_the_pull_request_context_into_env() -> None:
    env = _guard_step().get("env")
    assert isinstance(env, dict), "the guard step has no env: block"

    assert env.get("GH_TOKEN") == "${{ github.token }}"
    assert env.get("REPO") == "${{ github.repository }}"
    assert env.get("PR_BASE") == "${{ github.event.pull_request.base.ref }}"
    assert env.get("PR_HEAD") == "${{ github.event.pull_request.head.ref }}"
    assert env.get("PR_NUMBER") == "${{ github.event.pull_request.number }}"


# --- Behaviour: execute the real run block ----------------------------------


def test_run_step_passes_the_pr_context_to_the_guard_script(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    scripts = repo_dir / "scripts"
    scripts.mkdir()
    (scripts / "run_check_pr_base.py").write_text(_FAKE_GUARD, encoding="utf-8")
    capture = tmp_path / "captured.json"

    result = _run_guard_step(
        tmp_path,
        repo_dir=repo_dir,
        bin_dir=_python3_bin_dir(tmp_path),
        extra_env={"CAPTURE_PATH": str(capture)},
    )

    assert result.returncode == 0, result.stderr
    assert capture.exists(), f"the guard script was not invoked: {result.stdout}"
    payload = json.loads(capture.read_text(encoding="utf-8"))
    assert payload["argv"] == [
        "--repo",
        "farnalabs/farna-control",
        "--base",
        "dist/far-3529-base",
        "--head",
        "deliver/far-2-child",
        "--number",
        "4724",
    ]
    assert payload["env"] == {
        "GH_TOKEN": "ghs_test_token",
        "REPO": "farnalabs/farna-control",
        "PR_BASE": "dist/far-3529-base",
        "PR_HEAD": "deliver/far-2-child",
        "PR_NUMBER": "4724",
    }


def test_run_step_propagates_a_guard_failure(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    scripts = repo_dir / "scripts"
    scripts.mkdir()
    (scripts / "run_check_pr_base.py").write_text(_FAKE_GUARD, encoding="utf-8")

    result = _run_guard_step(
        tmp_path,
        repo_dir=repo_dir,
        bin_dir=_python3_bin_dir(tmp_path),
        extra_env={"CAPTURE_PATH": str(tmp_path / "captured.json"), "FAKE_EXIT": "1"},
    )

    assert result.returncode == 1


def test_run_step_runs_the_real_guard_script_for_main(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    scripts = repo_dir / "scripts"
    scripts.mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "run_check_pr_base.py", scripts / "run_check_pr_base.py")

    result = _run_guard_step(
        tmp_path,
        repo_dir=repo_dir,
        bin_dir=_python3_bin_dir(tmp_path),
        overrides={
            "github.repository": "farnalabs/farna-control",
            "github.event.pull_request.base.ref": "main",
            "github.event.pull_request.head.ref": "deliver/far-2-child",
            "github.event.pull_request.number": "5040",
        },
        extra_env={"GITHUB_REPOSITORY": ""},
    )

    assert result.returncode == 0, result.stderr
    assert "PR base branch 'main' is allowed" in result.stdout


def test_run_step_bootstraps_when_the_guard_is_not_on_main_yet(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "python-called.txt"
    trap = bin_dir / "python3"
    trap.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$TRAP_MARKER"\nexit 9\n', encoding="utf-8")
    trap.chmod(trap.stat().st_mode | stat.S_IXUSR)

    result = _run_guard_step(
        tmp_path,
        repo_dir=repo_dir,
        bin_dir=bin_dir,
        extra_env={"TRAP_MARKER": str(marker)},
    )

    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "not on main yet" in result.stdout
    assert not marker.exists(), "the bootstrap path must skip the guard without invoking python"
