"""Structural gate: the merge train's batch promotion keeps the landing
guarantees that still apply, and the sizing invariants that replaced the ones
that do not (FAR-2906 / FAR-2915 / FAR-3472).

The legacy ``queue`` job's multi-PR ``merge`` / ``ghmerge`` steps were deleted
when the merge train became the only merge path. The train now lands the
validated batch through the single protected promotion module
(``.github/scripts/batch_promotion.py``) invoked by the ``ghmerge`` step. This
module pins the replacement behaviours against the REAL module and step text so
a refactor cannot silently drop them:

* an ineligible source PR (non-APPROVED review decision) is refused
  fail-closed at authority transfer (nothing merges);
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


def test_an_ineligible_source_pr_blocks_authority_transfer_and_promotion_fail_closed() -> None:
    """A non-APPROVED source refuses authority transfer and promotion (nothing merges)."""
    run = _ghmerge_run()
    assert ".github/scripts/batch_promotion.py promote" in run, "the ghmerge step no longer invokes the protected promotion module"
    promotion = PROMOTION.read_text(encoding="utf-8")
    transfer = _promotion_function_source("transfer_authority", "def _record_late_events(")
    transfer_gate = _promotion_function_source("_transfer_for_head", "def _handle_late_events(")
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    eligibility = _promotion_function_source("source_eligibility_problems", "def required_check_problems(")
    observation = _promotion_function_source("_source_observation_problems", "def source_eligibility_problems(")
    trusted = _promotion_function_source("_trusted_approver_problems", "def _source_observation_problems(")
    assert 'review_decision != "APPROVED"' in observation, "source eligibility no longer rejects a non-APPROVED review decision"
    assert "has no APPROVED review from a trusted repository approver" in trusted, "the trusted source-approval requirement is no longer named"
    assert "_source_observation_problems(" in eligibility, "source eligibility no longer checks every source observation"
    assert "source_eligibility_problems(" in transfer, "transfer_authority no longer re-checks source eligibility before recording the transfer"
    assert "source eligibility re-check failed before authority transfer" in transfer, "an ineligible source no longer refuses authority transfer"
    assert "_transfer_for_head(" in promote, "promotion no longer requires the recorded authority transfer"
    assert "has no recorded authority transfer" in transfer_gate, "the authority transfer gate is no longer fail-closed"
    assert "raise PromotionBlockedError" in promote, "a rejected precondition no longer aborts promotion"
    assert "def evaluate_independent_approval(" not in promotion, "promotion grew back a batch-head review gate that no workflow can produce"


def test_the_merge_gate_status_is_posted_before_the_merge() -> None:
    """The required landing status is posted on the batch head before the merge."""
    module = PROMOTION.read_text(encoding="utf-8")
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    merge_helper = _promotion_function_source("_merge_after_gate", "def _landed_batch_result(")
    status_call = '_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"'
    status_post = promote.index(status_call)
    merge = promote.index("_merge_after_gate(")
    assert status_post < merge, "merge-gate/verified is no longer posted before the merge"
    assert "execute_merge(repo=repo" in merge_helper, "the guarded merge helper no longer runs the protected merge"
    assert "merge-gate/verified" in module, "the status context is no longer merge-gate/verified"
    assert "repos/{repo}/statuses/{sha}" in module, "the status is no longer posted on the exact head SHA"


def test_a_failed_merge_gate_status_post_fails_closed_before_merging() -> None:
    """The status is the gate: if it cannot be posted, refuse to merge."""
    module = PROMOTION.read_text(encoding="utf-8")
    status_helper = _promotion_function_source("_post_commit_status", "def execute_merge(")
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    merge_helper = _promotion_function_source("_merge_after_gate", "def _landed_batch_result(")
    assert "def _post_commit_status(" in module
    assert "_gh(" in status_helper, "the status post no longer goes through the fail-closed gh runner"
    assert "BatchPromotionError" in module, "a failed status post no longer raises fail-closed"
    status_call = promote.index('_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"')
    merge = promote.index("_merge_after_gate(")
    assert status_call < merge, "the merge runs even when the status post is not ordered before it"
    assert "execute_merge(repo=repo" in merge_helper
    assert "Merge queue refused promotion" in merge_helper, "a post-gate failure or failed merge does not clear the gate fail-closed"
