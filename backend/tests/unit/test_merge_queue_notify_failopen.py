"""Structural gate: the merge train's triage + merge steps keep the failure-signal
contract the deleted ``queue`` job's notification steps owned (merge-queue run
39633573993, 2026-10-21; FAR-1939 / FAR-2915).

The legacy ``queue`` job was deleted when the merge train became the only merge
path. The train's two triage steps inherit the same obligations, scoped to the
train:

* each triage step posts a DURABLE per-PR signal BEFORE it dispatches the
  Branch Fixer webhook, so a PR is never left with no record when the webhook is
  undelivered. The excluded-PR triage step applies the ``merge-queue-failed``
  hold label via ``gh api`` plus a ``gh pr comment``; the build/validation-failure
  step repairs the batch in place, so on a first failure it posts the durable
  ``gh pr comment`` and ``merge-train-retry:1`` marker and deliberately applies
  no hold label - a repair, not a hold, so a red ``main`` cannot cool innocent
  PRs down for an hour;
* if the Branch Fixer dispatch fails, the step emits a loud ``::warning::``
  naming the durable signal and does NOT discard it with an ``exit 1`` (an
  undelivered notification must not fail the pass - the 2026-10-21 defect); and
* the train's merge step is fail-closed: it refuses to merge when
  ``train_state.json`` is missing or records no PRs, instead of merging nothing
  and staying green (a silent no-op is the worst failure mode for a merge path).

These are structural assertions over the REAL step text. Only a live tick with a
real conflict and a real undelivered dispatch exercises the path end to end, and
CI never does that.

The FAR-2098 per-head Branch Fixer dedupe that lived only in the deleted
``queue`` job's conflict step has NO train equivalent and is not covered here; its
behavioural harness (``test_merge_queue_fixer_dedupe_harness.py``) was deleted
with the behaviour it tested.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"

MERGE_JOB = "merge"
EXCLUDED_STEP = "Triage excluded PRs (migration collisions / conflicts)"
CI_FAILURE_STEP = "Triage build/validation failure"
MERGE_STEP_ID = "ghmerge"

DISPATCH = "bash scripts/dispatch_with_retry.sh"


def _step_run(step_name: str) -> str:
    """The shell ``run`` block of a merge-job step, by name."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"][MERGE_JOB]["steps"]:
        if isinstance(step, dict) and step.get("name") == step_name:
            run = step.get("run")
            assert isinstance(run, str), f"'{step_name}': step has no shell run block"
            return run
    raise AssertionError(f"merge-queue.yml has no '{step_name}' step in the {MERGE_JOB} job")


def _step_env(step_name: str) -> dict[str, object]:
    """The ``env`` mapping of a merge-job step, by name."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"][MERGE_JOB]["steps"]:
        if isinstance(step, dict) and step.get("name") == step_name:
            env = step.get("env", {})
            assert isinstance(env, dict), f"'{step_name}': step env is not a mapping"
            return env
    raise AssertionError(f"merge-queue.yml has no '{step_name}' step in the {MERGE_JOB} job")


def _merge_run() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"][MERGE_JOB]["steps"]:
        if isinstance(step, dict) and step.get("id") == MERGE_STEP_ID:
            run = step.get("run")
            assert isinstance(run, str), "the train merge step has no shell run block"
            return run
    raise AssertionError(f"merge-queue.yml has no '{MERGE_STEP_ID}' step")


def _dispatch_failure_arm(run: str) -> str:
    """The ``else`` arm of the Branch Fixer dispatch's if/else, as text."""
    dispatch = run.index(DISPATCH)
    else_pos = run.index("else", dispatch)
    fi_pos = run.index("fi", else_pos)
    return run[else_pos:fi_pos]


def _branch_after(run: str, header: str) -> str:
    """The body of an ``if <header>; then ... fi`` block, as text."""
    start = run.index(header)
    return run[start : run.index("fi", start)]


def test_triage_steps_post_a_durable_signal_before_dispatching() -> None:
    """Each triage path records its durable signal before notifying the fixer."""
    excluded_run = _step_run(EXCLUDED_STEP)
    excluded_dispatch = excluded_run.index(DISPATCH)
    excluded_label = excluded_run.index("/issues/$NUM/labels")
    excluded_comment = excluded_run.index('gh pr comment "$NUM"')
    assert excluded_label < excluded_dispatch, f"'{EXCLUDED_STEP}': the durable label is applied only after the Branch Fixer dispatch"
    assert excluded_comment < excluded_dispatch, f"'{EXCLUDED_STEP}': the durable PR comment is posted only after the Branch Fixer dispatch"
    assert "merge-queue-failed" in excluded_run, f"'{EXCLUDED_STEP}': the durable label is not merge-queue-failed"

    failure_run = _step_run(CI_FAILURE_STEP)
    failure_dispatch = failure_run.index(DISPATCH)
    failure_comment = failure_run.index('gh pr comment "$NUM"')
    assert failure_comment < failure_dispatch, f"'{CI_FAILURE_STEP}': the durable PR comment is posted only after the Branch Fixer dispatch"
    dispatch_preceding_region = failure_run[:failure_dispatch]
    assert "merge-queue-failed" not in dispatch_preceding_region, f"'{CI_FAILURE_STEP}': the first-failure path applies a hold label before dispatch"
    failure_env = _step_env(CI_FAILURE_STEP)
    assert failure_env.get("RETRY_ONE_MARKER") == "<!-- merge-train-retry:1 -->", f"'{CI_FAILURE_STEP}': the retry-one marker no longer identifies merge-train-retry:1"
    assert "$RETRY_ONE_MARKER" in failure_run, f"'{CI_FAILURE_STEP}': the first-failure retry marker is never written"


def test_a_failed_dispatch_warns_and_keeps_the_durable_signal() -> None:
    """An undelivered Branch Fixer notification warns; it never discards the pass."""
    for step_name in (EXCLUDED_STEP, CI_FAILURE_STEP):
        run = _step_run(step_name)
        failure_arm = _dispatch_failure_arm(run)
        assert "::warning::" in failure_arm, f"'{step_name}': a failed Branch Fixer dispatch is silent (no ::warning::)"
        assert "exit 1" not in failure_arm, f"'{step_name}': a failed Branch Fixer dispatch now fails the pass, discarding a completed train"
        assert "durable" in failure_arm.lower(), f"'{step_name}': the fail-open warning does not name the durable signal"


def test_merge_step_refuses_to_merge_when_train_state_is_missing() -> None:
    """A missing train-state artifact fails the run rather than silently merging nothing."""
    run = _merge_run()
    body = _branch_after(run, "if [ ! -f /tmp/train_state.json ]; then")
    assert "::error::" in body, "a missing train_state.json no longer surfaces a loud error"
    assert "exit 1" in body, "a missing train_state.json no longer fails closed"


def test_merge_step_refuses_to_merge_when_no_prs_are_recorded() -> None:
    """A train-state with no merged PRs fails the run (fail closed, never a no-op green)."""
    run = _merge_run()
    body = _branch_after(run, 'if [ -z "$PR_NUMS" ]; then')
    assert "::error::" in body, "an empty train_state PR set no longer surfaces a loud error"
    assert "exit 1" in body, "an empty train_state PR set no longer fails closed"
