"""Architecture pins for single protected batch promotion (FAR-3472).

CI never executes ``.github/workflows/`` itself, so these static checks pin the
wiring that makes the locked merge-queue workflow the only path that promotes
the validated batch:

* the merge job records the explicit authority transfer before the protected
  promotion step, and no other workflow or script merges a batch PR;
* the promotion step invokes ``.github/scripts/batch_promotion.py promote``
  with the durable batch id and the workflow grants ``statuses: write``;
* the promotion module owns the one merge call, carrying the expected batch-head
  SHA precondition, with no administrator bypass flag;
* authority transfer and late-event audit live in the durable state module and
  the promotion module fails closed on missing gates.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SCRIPTS = REPO_ROOT / ".github" / "scripts"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
PROMOTION = SCRIPTS / "batch_promotion.py"
BATCH_STATE = SCRIPTS / "batch_state.py"
BATCH_PR = SCRIPTS / "batch_pr.py"
MERGE_COMMAND_RE = re.compile(r"^\s*(?:if\s+)?(?:GH_TOKEN=\"[^\"]*\"\s+)?gh\s+pr\s+merge\b", re.MULTILINE)


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    for step in _steps(job):
        if step.get("name") == name:
            return step
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def _step_index(job: dict[str, Any], name: str) -> int:
    for index, step in enumerate(_steps(job)):
        if step.get("name") == name:
            return index
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def test_merge_queue_records_authority_transfer_before_protected_promotion() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    transfer_index = _step_index(merge, "Record authority transfer for the validated batch")
    promote_index = _step_index(merge, "Promote the validated batch via protected batch promotion")
    assert transfer_index < promote_index
    transfer = _steps(merge)[transfer_index]
    promote = _steps(merge)[promote_index]
    assert transfer.get("id") == "batch_transfer"
    assert promote.get("id") == "ghmerge"
    transfer_run = str(transfer.get("run") or "")
    promote_run = str(promote.get("run") or "")
    assert ".github/scripts/batch_promotion.py transfer" in transfer_run
    assert ".github/scripts/batch_promotion.py promote" in promote_run
    for run in (transfer_run, promote_run):
        assert '--batch-id "$MERGE_BATCH_ID"' in run
        assert "--state /tmp/batch_state.json" in run
        assert '--repo "${{ github.repository }}"' in run
    assert "steps.batch_transfer.outputs.authority_transfer == 'present'" in str(promote.get("if") or "")
    for condition in (str(transfer.get("if") or ""), str(promote.get("if") or "")):
        assert "needs.build.result == 'success'" in condition
        assert "needs.validate.result == 'success'" in condition
        assert "steps.tree_gate.outputs.equal == 'true'" in condition
    permissions = merge.get("permissions") or {}
    assert permissions.get("contents") == "write"
    assert permissions.get("pull-requests") == "write"
    assert permissions.get("statuses") == "write"
    assert permissions.get("checks") == "read"


def test_exactly_one_merge_path_across_workflows_and_scripts() -> None:
    landing_steps: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _load(path)
        for job_id, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            for step in _steps(job):
                run = str(step.get("run") or "")
                if MERGE_COMMAND_RE.search(run) or ".github/scripts/batch_promotion.py promote" in run:
                    landing_steps.append(f"{path.name}:{job_id}:{step.get('name')}")
                if path != MERGE_QUEUE and "batch_promotion.py" in run:
                    raise AssertionError(f"non-queue workflow {path.name} invokes batch promotion")
    assert landing_steps == ["merge-queue.yml:merge:Promote the validated batch via protected batch promotion"]

    promotion_source = PROMOTION.read_text(encoding="utf-8")
    assert promotion_source.count('"pr", "merge"') == 1
    assert '"--match-head-commit", head' in promotion_source
    assert "--admin" not in promotion_source
    assert "--admin" not in BATCH_PR.read_text(encoding="utf-8")
    assert "gh pr merge" not in BATCH_PR.read_text(encoding="utf-8")
    assert "batch_promotion" not in BATCH_STATE.read_text(encoding="utf-8")


def test_promotion_module_requires_transfer_independent_approval_and_both_checks() -> None:
    source = PROMOTION.read_text(encoding="utf-8")
    for fragment in (
        'MERGE_GATE_CONTEXT = "merge-gate/verified"',
        'PROVE_FIX_CHECK_NAME = "Prove the fix marker"',
        "REQUIRED_CHECKS: tuple[str, ...] = (MERGE_GATE_CONTEXT, PROVE_FIX_CHECK_NAME)",
        "def evaluate_independent_approval(",
        "def source_eligibility_problems(",
        "def required_check_problems(",
        "def validate_up_to_date_main(",
        "def audit_late_events(",
        "batch_state.record_authority_transfer(",
        "record_late_events(",
        "refusing to promote",
        "failing closed",
    ):
        assert fragment in source, f"batch_promotion.py is missing {fragment!r}"


def test_durable_state_has_authority_transfer_and_late_event_transitions() -> None:
    source = BATCH_STATE.read_text(encoding="utf-8")
    for fragment in (
        "def record_authority_transfer(",
        "def record_late_events(",
        "AUTHORITY_TRANSFER_KEYS",
        "LATE_EVENT_KINDS",
        "BATCH_OPTIONAL_KEYS",
    ):
        assert fragment in source


def test_batch_promotion_requires_real_prove_check_and_review_producers() -> None:
    """Promotion gates must have real producers wired for a GITHUB_TOKEN PR.

    prove-the-fix.yml is dispatched by the merge train on the batch branch with
    the exact batch head (workflow_dispatch), and pr-review.yml accepts that
    explicit dispatch so the independent reviewer can bind the exact head.
    """
    prove = _load(WORKFLOWS / "prove-the-fix.yml")
    on = prove.get("on") if isinstance(prove.get("on"), dict) else prove.get(True)
    assert isinstance(on, dict)
    dispatch = on.get("workflow_dispatch")
    assert isinstance(dispatch, dict), "prove-the-fix.yml must support workflow_dispatch for the batch head"
    inputs = dispatch.get("inputs") or {}
    assert "pr_number" in inputs
    assert "head_sha" in inputs
    job = prove["jobs"]["prove-the-fix"]
    runs = " ".join(str(step.get("run") or "") for step in (job.get("steps") or []) if isinstance(step, dict))
    assert "gh api" in runs
    assert "repos/${REPO}/pulls/${PR_NUMBER}" in runs
    assert "CHECKOUT_HEAD" in runs
    assert "HEAD_SHA" in runs
    module = PROMOTION.read_text(encoding="utf-8")
    assert "PROVE_CHECK_WAIT_ATTEMPTS" in module
    assert "def wait_for_prove_fix_check(" in module
    assert "wait_for_prove_fix_check(repo, batch_head)" in module


def test_merge_queue_closes_landed_source_prs_after_the_durable_outcome() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    outcome_index = _step_index(merge, "Record the durable batch outcome")
    closure_index = _step_index(merge, "Close landed source PRs and clean up their branches")
    cleanup_index = _step_index(merge, "Clean up the temporary batch PR and branch")
    assert outcome_index < closure_index < cleanup_index
    closure = _steps(merge)[closure_index]
    run = str(closure.get("run") or "")
    assert ".github/scripts/batch_source_cleanup.py" in run
    assert '--batch-id "$MERGE_BATCH_ID"' in run
    assert "--state /tmp/batch_state.json" in run
    assert '--repo "${{ github.repository }}"' in run
    condition = str(closure.get("if") or "")
    assert "always()" in condition
    assert "steps.batch_outcome.outputs.landed == 'true'" in condition
    module = PROMOTION.read_text(encoding="utf-8")
    assert "def close_landed_source_prs(" in module
    assert "newer commits" in module
    assert "stacked PR" in module
    assert "already_closed_prs" in module
    cleanup = (SCRIPTS / "batch_source_cleanup.py").read_text(encoding="utf-8")
    assert "promotion.close_landed_source_prs(" in cleanup
