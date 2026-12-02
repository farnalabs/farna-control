"""Structural gate: the merge train's merge step keeps the batch-era guarantees
that still apply, and the sizing invariants that replaced the ones that do not
(FAR-2906 / FAR-2915).

The legacy ``queue`` job's multi-PR ``merge`` / ``ghmerge`` steps were deleted
when the merge train became the only merge path. Three properties from that era
still exist in the train's ``Merge source PRs via gh pr merge`` step, and one
(``BATCH_LIMIT``) does not - sizing is now the admission cap rather than a
per-step slot counter. This module pins the replacement behaviours against the
REAL step text so a refactor cannot silently drop them:

* a PR that fails the review-decision re-check is SKIPPED and left open, not a
  fatal error that aborts the rest of the batch;
* the required ``merge-gate/verified`` status is posted BEFORE the merge; and
* a failed status post fails CLOSED (``exit 1``) before any merge, rather than
  merging without the landing gate.

Sizing is pinned at its new home, ``merge_train_admit.py``: the train admits the
oldest eligible batch (``TRAIN_BATCH_SIZE``, default 4) and reports any further
eligible PR as deferred, so there is no target/ceiling to configure.

The old behaviour this module no longer covers - "a failed status post after an
earlier PR already landed must not abort the step" - was the reverse of what the
train guarantees. The train's landing gate is fail-closed per PR (the status is
the gate), so that assertion was retargeted at the actual guarantee rather than
kept as a test that cannot pass.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"
ADMIT_SCRIPT = REPO_ROOT / ".github" / "scripts" / "merge_train_admit.py"


def _ghmerge_run() -> str:
    """The shell ``run`` block of the train's ``Merge source PRs`` step."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["merge"]["steps"]:
        if isinstance(step, dict) and step.get("id") == "ghmerge":
            run = step.get("run")
            assert isinstance(run, str), "the ghmerge step has no shell run block"
            return run
    raise AssertionError("merge-queue.yml has no 'ghmerge' step in the merge job")


def test_the_train_admits_a_batch_of_four_by_default() -> None:
    """Sizing moved from the deleted step's BATCH_LIMIT to the one admission knob."""
    source = ADMIT_SCRIPT.read_text(encoding="utf-8")
    assert "DEFAULT_BATCH_SIZE = 4" in source, "the train's default batch size is no longer 4"
    assert "TRAIN_BATCH_SIZE" in source, "the train no longer reads the single TRAIN_BATCH_SIZE knob"
    assert "eligible[:batch_size]" in source, "the train no longer admits the oldest batch_size eligible PRs"
    assert "deferred_count" in source, "the manifest no longer reports deferred eligible PRs for self-chaining"
    for knob in ("train_target", "train_max", "window_minutes"):
        assert knob not in source, f"the removed multi-knob sizing is back ({knob})"


def test_a_pr_that_fails_the_review_decision_recheck_is_skipped_not_fatal() -> None:
    """A non-APPROVED PR stays open; the batch keeps going (no fatal abort)."""
    run = _ghmerge_run()
    gate = run.index('if [ "$REVIEW_DECISION" != "APPROVED" ]; then')
    # The skip arm now also comments (a real if/fi, so delimit on the outer arm's
    # closing line rather than the first `fi`).
    boundary = run.index("\n  fi", gate)
    branch = run[gate:boundary]
    assert "continue" in branch, "a PR whose reviewDecision is not APPROVED no longer continues past the merge"
    assert "exit 1" not in branch, "a non-APPROVED PR now aborts the whole step instead of being skipped"
    assert "skipping merge (stays open)" in branch, "the skipped-PR reason is no longer named"


def test_the_merge_gate_status_is_posted_before_the_merge() -> None:
    """The required landing status is posted on the head before `gh pr merge`."""
    run = _ghmerge_run()
    status_post = run.index("--method POST")
    merge = run.index("gh pr merge --squash")
    assert status_post < merge, "merge-gate/verified is no longer posted before the merge"
    assert "merge-gate/verified" in run[status_post:merge], "the status context is no longer merge-gate/verified"


def test_a_failed_merge_gate_status_post_fails_closed_before_merging() -> None:
    """The status is the gate: if it cannot be posted, refuse to merge (exit 1)."""
    run = _ghmerge_run()
    status_post = run.index("--method POST")
    failure_arm = run[status_post : run.index("gh pr merge --squash", status_post)]
    assert "::error::" in failure_arm, "a failed status post no longer emits a loud error"
    assert "exit 1" in failure_arm, "a failed status post no longer aborts the merge (fail open)"
    # The POST is guarded so the failure arm is actually reachable.
    assert run.rfind("if !", 0, status_post) != -1, "the status POST is not wrapped in a fail-closed guard"
