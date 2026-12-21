"""Structural gate: the merge train's batch promotion keeps the landing
guarantees that still apply, and the sizing invariants that replaced the ones
that do not (FAR-2906 / FAR-2915 / FAR-3472).

The legacy ``queue`` job's multi-PR ``merge`` / ``ghmerge`` steps were deleted
when the merge train became the only merge path. The train now lands the
validated batch through the single protected promotion module
(``.github/scripts/batch_promotion.py``) invoked by the ``ghmerge`` step. This
module pins the replacement behaviours against the REAL module and step text so
a refactor cannot silently drop them:

* a batch whose review decision or fresh independent approval is not APPROVED
  is refused fail-closed (nothing merges);
* the required ``merge-gate/verified`` status is posted on the exact batch head
  BEFORE the protected merge call; and
* a failed status post fails CLOSED before any merge.

Sizing is pinned at its new home, ``merge_train_admit.py``: the train admits the
oldest eligible batch (``TRAIN_BATCH_SIZE``, default 4) and reports any further
eligible PR as deferred, so there is no target/ceiling to configure.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"
ADMIT_SCRIPT = REPO_ROOT / ".github" / "scripts" / "merge_train_admit.py"
PROMOTION = REPO_ROOT / ".github" / "scripts" / "batch_promotion.py"


def _ghmerge_run() -> str:
    """The shell ``run`` block of the train's protected promotion step."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["merge"]["steps"]:
        if isinstance(step, dict) and step.get("id") == "ghmerge":
            run = step.get("run")
            assert isinstance(run, str), "the ghmerge step has no shell run block"
            return run
    raise AssertionError("merge-queue.yml has no 'ghmerge' step in the merge job")


def _promotion_function_source(function_name: str, next_marker: str) -> str:
    raw = PROMOTION.read_text(encoding="utf-8")
    start = raw.index(f"def {function_name}(")
    end = raw.index(next_marker, start)
    return "\n".join(line for line in raw[start:end].splitlines() if not line.lstrip().startswith("#"))


def test_the_train_admits_a_batch_of_four_by_default() -> None:
    """Sizing moved from the deleted step's BATCH_LIMIT to the one admission knob."""
    source = ADMIT_SCRIPT.read_text(encoding="utf-8")
    assert "DEFAULT_BATCH_SIZE = 4" in source, "the train's default batch size is no longer 4"
    assert "TRAIN_BATCH_SIZE" in source, "the train no longer reads the single TRAIN_BATCH_SIZE knob"
    assert "eligible[:batch_size]" in source, "the train no longer admits the oldest batch_size eligible PRs"
    assert "deferred_count" in source, "the manifest no longer reports deferred eligible PRs for self-chaining"
    for knob in ("train_target", "train_max", "window_minutes"):
        assert knob not in source, f"the removed multi-knob sizing is back ({knob})"


def test_a_pr_that_fails_the_review_decision_recheck_blocks_promotion_fail_closed() -> None:
    """A non-APPROVED batch review decision refuses promotion (nothing merges)."""
    run = _ghmerge_run()
    assert ".github/scripts/batch_promotion.py promote" in run, "the ghmerge step no longer invokes the protected promotion module"
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    approval = _promotion_function_source("evaluate_independent_approval", "def _dedupe(")
    assert "reviewDecision is" in approval, "the independent approval gate no longer rejects a non-APPROVED review decision"
    assert "not APPROVED" in approval, "the non-APPROVED refusal reason is no longer named"
    assert "fresh independent approval gate failed" in promote, "promote no longer fails closed when the approval gate rejects"
    assert "raise PromotionBlockedError" in promote, "a rejected approval no longer aborts promotion"


def test_the_merge_gate_status_is_posted_before_the_merge() -> None:
    """The required landing status is posted on the batch head before the merge."""
    module = PROMOTION.read_text(encoding="utf-8")
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    merge_helper = _promotion_function_source("_execute_promotion_merge", "def promote_batch(")
    status_call = '_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"'
    status_post = promote.index(status_call)
    merge_call = promote.index("merge_result = _execute_promotion_merge(")
    assert status_post < merge_call, "merge-gate/verified is no longer posted before the merge"
    assert "execute_merge(repo=repo" in merge_helper, "the promotion merge helper no longer executes the protected merge"
    assert "merge-gate/verified" in module, "the status context is no longer merge-gate/verified"
    assert "repos/{repo}/statuses/{sha}" in module, "the status is no longer posted on the exact head SHA"


def test_a_failed_merge_gate_status_post_fails_closed_before_merging() -> None:
    """The status is the gate: if it cannot be posted, refuse to merge."""
    module = PROMOTION.read_text(encoding="utf-8")
    status_helper = _promotion_function_source("_post_commit_status", "def execute_merge(")
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    assert "def _post_commit_status(" in module
    assert "_gh(" in status_helper, "the status post no longer goes through the fail-closed gh runner"
    assert "BatchPromotionError" in module, "a failed status post no longer raises fail-closed"
    status_call = promote.index('_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"')
    merge = promote.index("merge_result = _execute_promotion_merge(")
    assert status_call < merge, "the merge runs even when the status post is not ordered before it"
    assert "Merge queue refused promotion" in module, "a post-gate failure does not clear the gate fail-closed"
