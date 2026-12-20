"""Architecture pins for landed batch reconciliation and delivery records (FAR-3473).

CI never executes ``.github/workflows/`` itself, so these static checks pin the
wiring that makes post-landing bookkeeping durable, idempotent and
crash-recoverable without adding a second merge path:

* the eligibility gate reconciles the durable batch state and landed
  deliveries before deciding eligibility, so an idle tick resumes a crashed
  post-merge bookkeeping window;
* the merge job reconciles the batch it just landed after recording the
  durable outcome and before cleaning up the temporary batch PR;
* the old merged-PR-title Linear/GitHub closure steps are gone; closure is
  reconciled from reviewed source PRs inside ``batch_reconcile.py``;
* branch/stack cleanup consumers treat landed-via-batch source PRs as landed;
* the changelog generator expands batch landings from the durable delivery
  manifest instead of listing only the temporary batch PR title.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SCRIPTS = REPO_ROOT / ".github" / "scripts"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
RECONCILE = SCRIPTS / "batch_reconcile.py"
BATCH_STATE = SCRIPTS / "batch_state.py"
CHANGELOG = REPO_ROOT / "scripts" / "generate_changelog.py"
FAST_LANE_CLASSIFY = REPO_ROOT / "scripts" / "fast_lane_classify.py"
FAST_LANE_AUDIT_WORKFLOW = WORKFLOWS / "fast-lane-post-merge-audit.yml"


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
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    return _steps(job)[_step_index(job, name)]


def _has_step(job: dict[str, Any], name: str) -> bool:
    return any(step.get("name") == name for step in _steps(job))


def test_eligibility_gate_reconciles_landed_deliveries_before_deciding() -> None:
    workflow = _load(MERGE_QUEUE)
    gate = workflow["jobs"]["eligibility-gate"]
    fetch = _step_named(gate, "Fetch the durable batch state")
    reconcile_state = _step_named(gate, "Reconcile the durable batch state before eligibility")
    reconcile_delivery = _step_named(gate, "Reconcile landed batch deliveries")
    check = _step_named(gate, "Decide whether any open PR is eligible for the merge train")
    assert ".github/scripts/batch_state.py fetch" in str(fetch.get("run") or "")
    assert ".github/scripts/batch_state.py reconcile" in str(reconcile_state.get("run") or "")
    assert ".github/scripts/batch_reconcile.py reconcile" in str(reconcile_delivery.get("run") or "")
    assert "--report-file /tmp/batch_delivery_report.json" in str(reconcile_delivery.get("run") or "")
    assert (reconcile_delivery.get("env") or {}).get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
    assert _step_index(gate, "Fetch the durable batch state") < _step_index(gate, "Reconcile the durable batch state before eligibility") < _step_index(gate, "Reconcile landed batch deliveries") < _step_index(gate, "Decide whether any open PR is eligible for the merge train")
    permissions = gate.get("permissions") or {}
    assert permissions.get("contents") == "write"
    assert permissions.get("pull-requests") == "write"
    assert permissions.get("issues") == "write"
    checkout = _step_named(gate, "Checkout repository")
    with_block = checkout.get("with") or {}
    assert with_block.get("fetch-depth") == 0
    assert with_block.get("persist-credentials") is False
    assert check.get("id") == "check"


def test_merge_job_reconciles_the_landed_batch_after_outcome_before_cleanup() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    reconcile = _step_named(merge, "Reconcile the landed batch delivery")
    run = str(reconcile.get("run") or "")
    assert ".github/scripts/batch_reconcile.py reconcile" in run
    assert '--batch-id "$MERGE_BATCH_ID"' in run
    assert "--state /tmp/batch_state.json" in run
    assert "--ref-file /tmp/batch_state.ref" in run
    assert '--repo "${{ github.repository }}"' in run
    assert "--report-file /tmp/batch_delivery_report.json" in run
    env = reconcile.get("env") or {}
    assert env.get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
    condition = str(reconcile.get("if") or "")
    assert "always()" in condition
    assert "steps.ghmerge.outputs.gh_merged_pr_nums != ''" in condition
    assert _step_index(merge, "Record the durable batch outcome") < _step_index(merge, "Reconcile the landed batch delivery") < _step_index(merge, "Clean up the temporary batch PR and branch")


def test_title_based_merged_pr_closure_is_retired() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    assert not _has_step(merge, "Close Linear tickets for merged PRs")
    assert not _has_step(merge, "Close GitHub issues referenced by merged PRs")
    raw = MERGE_QUEUE.read_text(encoding="utf-8")
    assert "Close Linear tickets for merged PRs" not in raw
    assert "Close GitHub issues referenced by merged PRs" not in raw


def test_branch_cleanup_consumers_include_landed_via_batch_source_prs() -> None:
    workflow = _load(MERGE_QUEUE)
    merge = workflow["jobs"]["merge"]
    retarget = str(_step_named(merge, "Find and retarget stacked PRs (FAR-917)").get("run") or "")
    delete = str(_step_named(merge, "Delete branches whose PRs are already merged (defense-in-depth)").get("run") or "")
    for run in (retarget, delete):
        assert "landed-via-batch" in run
        assert ".labels" in run


def test_reconcile_module_owns_source_pr_delivery_without_a_merge_path() -> None:
    module = RECONCILE.read_text(encoding="utf-8")
    for fragment in (
        'LANDED_VIA_BATCH_LABEL = "landed-via-batch"',
        "def verify_landed_tree(",
        "def extract_closing_references(",
        "def extract_linear_ids(",
        "def is_partial_title(",
        "def reconcile(",
        "batch_state.record_delivery(",
        "batch_state.record_landing(",
        "DELIVERY_NEWER_WORK_PRESERVED",
    ):
        assert fragment in module, f"batch_reconcile.py is missing {fragment!r}"
    assert "gh pr merge" not in module
    assert '"pr", "merge"' not in module
    assert "--admin" not in module
    state_module = BATCH_STATE.read_text(encoding="utf-8")
    for fragment in ("def record_delivery(", "DELIVERY_KEYS", '"delivery"'):
        assert fragment in state_module, f"batch_state.py is missing {fragment!r}"


def test_fast_lane_consumers_include_batch_delivered_source_prs() -> None:
    classify = FAST_LANE_CLASSIFY.read_text(encoding="utf-8")
    assert "landed-via-batch" in classify
    assert '"--state",\n        "closed"' in classify
    workflow = FAST_LANE_AUDIT_WORKFLOW.read_text(encoding="utf-8")
    assert "landed-via-batch" in workflow
    assert "--state closed" in workflow
    assert ".closedAt" in workflow


def test_changelog_generator_expands_delivered_batch_sources() -> None:
    source = CHANGELOG.read_text(encoding="utf-8")
    for fragment in (
        "def manifest_delivered_prs(",
        "def resolve_delivery_pr_numbers(",
        "def _load_delivery_manifest(",
        "merge-train-state",
        "resolve_delivery_pr_numbers(numbers, manifest, commits_in_range)",
    ):
        assert fragment in source, f"generate_changelog.py is missing {fragment!r}"
    assert "batch_state.json" in source
