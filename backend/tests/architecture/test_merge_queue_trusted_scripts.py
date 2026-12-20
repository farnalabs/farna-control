"""Architecture pins for the merge-queue trusted-script boundary.

The merge train's ``build`` job checks out ``main``, captures the main helper
scripts into a trusted location, and then ``merge_train_build.py`` checks out and
composes the PR train branch in that same working tree. Every helper invoked
AFTER that composition runs with real durable-state/GitHub write credentials, so
it must come from the trusted main capture (``$TRUSTED_SCRIPTS_ROOT``) - never
from the unvalidated train branch's own ``.github/scripts`` or ``scripts`` copy.

The ``merge`` job's pre-merge tree gate also recomposes the train branch in its
checkout, so every helper at or after that gate must likewise come from the
trusted capture. Validation workflows (``merge-validate.yml``,
``merge-diagnose.yml`` and the reusable ``runner-ci-harness.yml`` it calls)
deliberately test the PR tree and must never execute the durable-state / landing
/ promotion / cleanup helpers.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
MERGE_VALIDATE = WORKFLOWS / "merge-validate.yml"
MERGE_DIAGNOSE = WORKFLOWS / "merge-diagnose.yml"
RUNNER_CI_HARNESS = WORKFLOWS / "runner-ci-harness.yml"

#: The script-invocation prefix a trusted capture path takes in the workflow.
TRUSTED_SCRIPT_ROOT_EXPR = '"$TRUSTED_SCRIPTS_ROOT"/'
TRUSTED_BATCH_PR_ENV_EXPR = "${{ env.TRUSTED_SCRIPTS_ROOT }}/.github/scripts/batch_pr.py"

#: Durable-state / landing / promotion / cleanup helpers. These must only run
#: from the trusted main capture once a train composition has touched a checkout.
STATE_AND_LANDING_HELPERS = (
    "batch_state.py",
    "batch_pr.py",
    "batch_promotion.py",
    "batch_source_cleanup.py",
    "merge_train_build.py",
)

INVOCATION_RE = re.compile(r"(?:^|[\s(])(?:python3|bash|sh)\s+(?P<path>[^\s\\;|&)]+)")
SCRIPT_TOKEN_RE = re.compile(r"(?:\.github/scripts/|scripts/)[A-Za-z0-9_.-]+\.(?:py|sh)$")


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def _step_named(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return steps[_step_index(steps, name)]


def _script_invocations(step: dict[str, Any]) -> list[str]:
    """Every interpreter-invoked repo script token in a step's ``run`` block."""
    run = str(step.get("run") or "")
    paths: list[str] = []
    for line in run.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for match in INVOCATION_RE.finditer(line):
            token = match.group("path")
            if token in ('"$BATCH_PR_SCRIPT"', "$BATCH_PR_SCRIPT") or SCRIPT_TOKEN_RE.search(token):
                paths.append(token)
    return paths


def _trusted_invocation(token: str, step: dict[str, Any]) -> bool:
    if token.startswith(TRUSTED_SCRIPT_ROOT_EXPR):
        return True
    if token.startswith("$TRUSTED_SCRIPTS_ROOT/"):
        return True
    if token in ('"$BATCH_PR_SCRIPT"', "$BATCH_PR_SCRIPT"):
        env_value = str((step.get("env") or {}).get("BATCH_PR_SCRIPT") or "")
        return env_value == TRUSTED_BATCH_PR_ENV_EXPR
    return False


def _trusted_prefix(script: str) -> str:
    return f'"$TRUSTED_SCRIPTS_ROOT"/.github/scripts/{script}'


def _assert_trusted_capture_step(step: dict[str, Any]) -> list[str]:
    """The capture step copies the whole scripts dir and its train_evidence import."""
    run = str(step.get("run") or "")
    violations: list[str] = []
    if "cp -a .github/scripts" not in run:
        violations.append("  capture step does not copy the whole .github/scripts directory")
    if '"$TRUSTED_SCRIPTS_ROOT/.github/scripts"' not in run:
        violations.append("  capture step does not copy .github/scripts under the trusted root")
    if "cp -a scripts/train_evidence.py" not in run:
        violations.append("  capture step does not copy scripts/train_evidence.py (trusted sibling import)")
    if '"$TRUSTED_SCRIPTS_ROOT/scripts/train_evidence.py"' not in run:
        violations.append("  capture step does not preserve the scripts/ layout under the trusted root")
    if "git rev-parse HEAD" not in run:
        violations.append("  capture step does not record the trusted main revision it captured")
    return violations


def test_trusted_scripts_root_is_defined_outside_the_checkout() -> None:
    workflow = _load(MERGE_QUEUE)
    root = str((workflow.get("env") or {}).get("TRUSTED_SCRIPTS_ROOT") or "")
    assert root, "merge-queue.yml: TRUSTED_SCRIPTS_ROOT is not defined in workflow env"
    assert root.startswith("/tmp/"), f"merge-queue.yml: TRUSTED_SCRIPTS_ROOT must be an absolute temp path outside the checkout, got {root!r}"
    assert ".github" not in root, f"merge-queue.yml: TRUSTED_SCRIPTS_ROOT points inside the repo script tree: {root!r}"


def test_build_job_runs_all_post_composition_scripts_from_trusted_main_capture() -> None:
    workflow = _load(MERGE_QUEUE)
    steps = _steps(workflow["jobs"]["build"])
    capture_index = _step_index(steps, "Capture trusted main helper scripts")
    build_index = _step_index(steps, "Build the train branch")
    assert capture_index < build_index, "merge-queue.yml/build: trusted helper scripts must be captured BEFORE merge_train_build.py checks out and composes the PR train branch in the working tree"
    violations = _assert_trusted_capture_step(steps[capture_index])
    for step in steps[build_index:]:
        name = step.get("name")
        for token in _script_invocations(step):
            if not _trusted_invocation(token, step):
                violations.append(f"  jobs.build / {name!r}: invokes working-tree script {token!r} after composition - it must run from $TRUSTED_SCRIPTS_ROOT")
    assert not violations, "merge-queue.yml build job can execute the unvalidated train branch's helper scripts:\n" + "\n".join(violations)

    # Pin every post-composition helper site explicitly so a partial fix cannot
    # leave one of the durable-state / GitHub-writing commands on the PR tree.
    expected = {
        "Build the train branch": _trusted_prefix("merge_train_build.py"),
        "Compute the train fingerprint": _trusted_prefix("merge_train_fingerprint.py") + " compute",
        "Check recorded failure fingerprint (bounded revalidation guard)": _trusted_prefix("merge_train_fingerprint.py") + " guard",
        "Plan a targeted preflight from recorded failing tests": _trusted_prefix("merge_train_fingerprint.py") + " preflight-plan",
        "Record the composed batch in the durable batch manifest": _trusted_prefix("batch_state.py") + " record-build",
        "Ensure the reserved batch PR exists": _trusted_prefix("batch_pr.py") + " ensure",
    }
    for step_name, fragment in expected.items():
        run = str(_step_named(steps, step_name).get("run") or "")
        assert fragment in run, f"merge-queue.yml/build/{step_name!r}: expected trusted invocation {fragment!r}"


def test_merge_job_runs_post_tree_gate_scripts_from_trusted_main_capture() -> None:
    workflow = _load(MERGE_QUEUE)
    steps = _steps(workflow["jobs"]["merge"])
    capture_index = _step_index(steps, "Capture trusted main helper scripts")
    tree_gate_index = _step_index(steps, "Verify the composed tree matches the validated train tree (pre-merge gate)")
    assert capture_index < tree_gate_index, "merge-queue.yml/merge: trusted helper scripts must be captured BEFORE the pre-merge tree gate recomposes the PR train branch in the working tree"
    violations = _assert_trusted_capture_step(steps[capture_index])
    for step in steps[tree_gate_index:]:
        name = step.get("name")
        for token in _script_invocations(step):
            if not _trusted_invocation(token, step):
                violations.append(f"  jobs.merge / {name!r}: invokes working-tree script {token!r} after the tree gate recomposition - it must run from $TRUSTED_SCRIPTS_ROOT")
    assert not violations, "merge-queue.yml merge job can execute the unvalidated train branch's helper scripts:\n" + "\n".join(violations)

    expected = {
        "Verify the composed tree matches the validated train tree (pre-merge gate)": _trusted_prefix("merge_train_build.py"),
        "Record authority transfer for the validated batch": _trusted_prefix("batch_promotion.py") + " transfer",
        "Promote the validated batch via protected batch promotion": _trusted_prefix("batch_promotion.py") + " promote",
        "Record the durable batch outcome": _trusted_prefix("batch_state.py") + " record-landing",
        "Close landed source PRs and clean up their branches": _trusted_prefix("batch_source_cleanup.py"),
        "Find and retarget stacked PRs (FAR-917)": _trusted_prefix("retarget-stacked-prs.py"),
    }
    for step_name, fragment in expected.items():
        run = str(_step_named(steps, step_name).get("run") or "")
        assert fragment in run, f"merge-queue.yml/merge/{step_name!r}: expected trusted invocation {fragment!r}"
    outcome_run = str(_step_named(steps, "Record the durable batch outcome").get("run") or "")
    assert _trusted_prefix("batch_state.py") + " abort" in outcome_run, "merge-queue.yml/merge/'Record the durable batch outcome': abort path must run batch_state.py from the trusted capture"
    cleanup = _step_named(steps, "Clean up the temporary batch PR and branch")
    cleanup_env = cleanup.get("env") or {}
    assert cleanup_env.get("BATCH_PR_SCRIPT") == TRUSTED_BATCH_PR_ENV_EXPR
    assert 'python3 "$BATCH_PR_SCRIPT" cleanup' in str(cleanup.get("run") or "")


def test_reusable_validation_workflows_never_run_durable_state_or_landing_scripts() -> None:
    violations: list[str] = []
    for path in (MERGE_VALIDATE, MERGE_DIAGNOSE, RUNNER_CI_HARNESS):
        raw = path.read_text(encoding="utf-8")
        for helper in STATE_AND_LANDING_HELPERS:
            if helper in raw:
                violations.append(f"  {path.name}: references durable-state/landing helper {helper!r}; validation checkouts deliberately test PR code and must not run trusted-state scripts")
    assert not violations, "a reusable validation workflow can execute untrusted train-branch state/landing code:\n" + "\n".join(violations)
