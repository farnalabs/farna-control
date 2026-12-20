"""Architecture pins for temporary batch PR isolation (FAR-3471).

CI never executes ``.github/workflows/`` itself, so these static checks pin the
wiring that isolates a reserved merge-train batch PR from ordinary automation:

* merge-queue.yml opens the reserved batch PR only after the branch is pushed
  and the composed build is recorded in the durable batch manifest, and cleans
  the PR/branch up after the durable landing/abort outcome;
* ci.yml classifies a reserved batch PR in the shared current-head gate and the
  unconditional PR-tier gates skip it;
* pr-review.yml keeps automatic review paths off a reserved batch PR but lets
  the merge train's explicit workflow_dispatch review it (the independent
  review producer promotion requires); branch-fixer.yml skips it entirely;
* the build job dispatches prove-the-fix.yml against the batch branch/head and
  pr-review.yml for the batch PR (both are real producers for promotion gates
  that GITHUB_TOKEN-created PRs never trigger automatically);
* batch_pr.py contains no path that merges a PR (FAR-3472 owns promotion).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tests.architecture._ci_gate_pins import RESERVED_BATCH_JOB_SKIP_CONDITION

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
CI = WORKFLOWS / "ci.yml"
PR_REVIEW = WORKFLOWS / "pr-review.yml"
BRANCH_FIXER = WORKFLOWS / "branch-fixer.yml"
BATCH_PR = REPO_ROOT / ".github" / "scripts" / "batch_pr.py"

UNCONDITIONAL_CI_JOBS = (
    "renovate-config",
    "backend-lint",
    "uv-lock-check",
    "schema-freshness",
    "gitleaks",
    "copy-consistency",
    "scim-frontdoor-parity",
    "migration-heads-check",
)


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_index(job: dict[str, Any], name: str) -> int:
    for index, step in enumerate(_steps(job)):
        if step.get("name") == name:
            return index
    raise AssertionError(f"missing step {name!r}")


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    return _steps(job)[_step_index(job, name)]


def _job_named(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict) and job.get("name") == name:
            return job
    raise AssertionError(f"missing job named {name!r}")


def test_merge_queue_opens_reserved_batch_pr_after_branch_and_reservation() -> None:
    workflow = _load(MERGE_QUEUE)
    assert isinstance((workflow.get("env") or {}).get("MERGE_BATCH_ID"), str)
    build = workflow["jobs"]["build"]
    steps = _steps(build)
    push_index = _step_index(build, "Push the train branch")
    record_index = _step_index(build, "Record the composed batch in the durable batch manifest")
    ensure_index = _step_index(build, "Ensure the reserved batch PR exists")
    assert push_index < record_index
    assert record_index < ensure_index
    build_step = _step_named(build, "Build the train branch")
    fingerprint_step = _step_named(build, "Compute the train fingerprint")
    assert (build_step.get("env") or {}).get("BRANCH") == "${{ env.MERGE_BATCH_ID }}"
    assert (fingerprint_step.get("env") or {}).get("BRANCH") == "${{ env.MERGE_BATCH_ID }}"
    ensure = steps[ensure_index]
    ensure_run = str(ensure.get("run") or "")
    assert ".github/scripts/batch_pr.py ensure" in ensure_run
    assert '--batch-id "$MERGE_BATCH_ID"' in ensure_run
    assert '--branch-ref "${{ steps.build.outputs.branch_ref }}"' in ensure_run
    assert '--repo "${{ github.repository }}"' in ensure_run
    assert "needs.admit" not in str(ensure.get("if") or "")
    permissions = build.get("permissions") or {}
    assert permissions.get("contents") == "write"
    assert permissions.get("pull-requests") == "write"
    assert permissions.get("actions") == "write"

    # FAR-3472: the two required promotion gates are produced by workflows the
    # GITHUB_TOKEN-created batch PR never triggers automatically, so the build
    # job dispatches both real producers against the exact batch head.
    prove_index = _step_index(build, "Dispatch the Prove the fix marker check for the batch PR")
    review_index = _step_index(build, "Dispatch the independent review for the batch PR")
    assert ensure_index < prove_index
    assert ensure_index < review_index
    prove = steps[prove_index]
    prove_run = str(prove.get("run") or "")
    assert "gh workflow run prove-the-fix.yml --ref" in prove_run
    assert '-f pr_number="$PR_NUMBER"' in prove_run
    assert '-f head_sha="$HEAD_SHA"' in prove_run
    assert (prove.get("env") or {}).get("PR_NUMBER") == "${{ steps.batch_pr.outputs.pr_number }}"
    assert (prove.get("env") or {}).get("HEAD_SHA") == "${{ steps.batch_pr.outputs.head_sha }}"
    review = steps[review_index]
    review_run = str(review.get("run") or "")
    assert "repos/${REPO}/dispatches" in review_run
    assert "event_type=batch-review" in review_run
    assert "client_payload[pr_number]=$PR_NUMBER" in review_run
    assert "client_payload[head_sha]=$HEAD_SHA" in review_run
    assert "client_payload[head_branch]=$BRANCH_REF" in review_run
    pr_review = _load(PR_REVIEW)
    on = pr_review.get("on") if isinstance(pr_review.get("on"), dict) else pr_review.get(True)
    assert isinstance(on, dict)
    repo_dispatch = on.get("repository_dispatch")
    assert isinstance(repo_dispatch, dict)
    assert "batch-review" in (repo_dispatch.get("types") or [])


def test_merge_queue_cleans_up_batch_pr_after_durable_outcome() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    outcome_index = _step_index(merge, "Record the durable batch outcome")
    cleanup_index = _step_index(merge, "Clean up the temporary batch PR and branch")
    assert outcome_index < cleanup_index
    cleanup = _step_named(merge, "Clean up the temporary batch PR and branch")
    cleanup_run = str(cleanup.get("run") or "")
    cleanup_env = cleanup.get("env") or {}
    assert cleanup_env.get("BATCH_PR_SCRIPT") == "${{ env.TRUSTED_SCRIPTS_ROOT }}/.github/scripts/batch_pr.py"
    assert '"$BATCH_PR_SCRIPT" cleanup' in cleanup_run
    assert '--batch-id "$MERGE_BATCH_ID"' in cleanup_run
    assert "--state /tmp/batch_state.json" in cleanup_run
    cleanup_if = str(cleanup.get("if") or "")
    assert "always()" in cleanup_if
    assert "needs.admit.outputs.admitted != ''" in cleanup_if
    permissions = merge.get("permissions") or {}
    assert permissions.get("contents") == "write"
    assert permissions.get("pull-requests") == "write"


def test_batch_pr_module_never_merges_a_pr() -> None:
    source = BATCH_PR.read_text(encoding="utf-8")
    assert "gh pr merge" not in source
    assert '"pr", "merge"' not in source
    assert "--squash" not in source
    assert "def ensure_batch_pr(" in source
    assert "def cleanup_batch_pr(" in source
    assert "reserved_batch_identity_problem" in source
    assert "batch_artefact_problem" in source


def test_ci_skips_reserved_batch_prs_in_the_current_head_gate_and_pr_tier() -> None:
    workflow = _load(CI)
    gate = workflow["jobs"]["current-head-gate"]
    steps = _steps(gate)
    checkouts = [step for step in steps if str(step.get("uses") or "").startswith("actions/checkout@")]
    assert len(checkouts) == 1
    check_run = str(_step_named(gate, "Verify this run still owns the PR head").get("run") or "")
    assert ".github/scripts/batch_pr.py pr-gate" in check_run
    assert "--run-head-sha" in check_run
    assert "--github-output" in check_run
    for job_name in UNCONDITIONAL_CI_JOBS:
        job = workflow["jobs"][job_name]
        assert "if" in job, f"{job_name} must carry the reserved-batch skip gate"
        assert str(job.get("if") or "").strip() == RESERVED_BATCH_JOB_SKIP_CONDITION
    notify = workflow["jobs"]["notify-pr-failure"]
    superseded = _step_named(notify, "Skip if this run was superseded by a newer push")
    assert (superseded.get("env") or {}).get("HEAD_STATUS") == "${{ needs.current-head-gate.outputs.current }}"


def test_pr_review_skips_reserved_batch_prs_automatically_but_allows_explicit_dispatch() -> None:
    workflow = _load(PR_REVIEW)
    job = _job_named(workflow, "Trigger Farna Control PR Review")
    steps = _steps(job)
    checkout_index = _step_index(job, "Checkout repository (for the gate scripts)")
    guard_index = _step_index(job, "Classify reserved merge-train batch PR for review dispatch (FAR-3471)")
    assert checkout_index < guard_index
    guard = steps[guard_index]
    guard_run = str(guard.get("run") or "")
    assert ".github/scripts/batch_pr.py is-reserved-pr" in guard_run
    # Automatic paths skip a reserved batch PR; the explicit dispatches the
    # merge train's build job sends (repository_dispatch type batch-review, and
    # a manual workflow_dispatch) are the independent review producer, so `skip`
    # must be false for those events only.
    assert "EVENT_NAME" in guard_run
    assert '[ "$EVENT_NAME" != "workflow_dispatch" ]' in guard_run
    assert '[ "$EVENT_NAME" != "repository_dispatch" ]' in guard_run
    assert 'echo "skip=true"' in guard_run
    assert 'echo "skip=false"' in guard_run
    assert 'echo "explicit_batch=true"' in guard_run
    dedup_condition = str(_step_named(job, "Skip when head already reviewed (dedup)").get("if") or "")
    assert "steps.batch-pr-guard.outputs.skip != 'true'" in dedup_condition
    assert "github.event_name != 'repository_dispatch'" in dedup_condition
    author_condition = str(_step_named(job, "Same-repo author gate (FAR-264)").get("if") or "")
    assert "steps.batch-pr-guard.outputs.skip != 'true'" in author_condition
    assert "steps.batch-pr-guard.outputs.explicit_batch != 'true'" in author_condition
    webhook_condition = str(_step_named(job, "Send webhook to Farna Control PR Review Agent").get("if") or "")
    assert "steps.batch-pr-guard.outputs.skip != 'true'" in webhook_condition
    assert "steps.batch-pr-guard.outputs.explicit_batch != 'true'" not in webhook_condition


def test_branch_fixer_skips_reserved_batch_prs_before_dispatch() -> None:
    workflow = _load(BRANCH_FIXER)
    job = _job_named(workflow, "Trigger Farna Control Branch Fixer")
    steps = _steps(job)
    checkout_names = [str(step.get("name") or "") for step in steps if str(step.get("uses") or "").startswith("actions/checkout@")]
    assert len(checkout_names) == 1
    checkout_index = _step_index(job, checkout_names[0])
    guard_index = _step_index(job, "Skip reserved merge-train batch PRs (FAR-3471)")
    webhook_index = _step_index(job, "Send webhook to Farna Control Branch Fixer")
    assert checkout_index < guard_index
    assert guard_index < webhook_index
    guard = steps[guard_index]
    guard_run = str(guard.get("run") or "")
    assert ".github/scripts/batch_pr.py is-reserved-pr" in guard_run
    webhook_if = str(steps[webhook_index].get("if") or "")
    assert "steps.batch-pr-guard.outputs.reserved != 'true'" in webhook_if
