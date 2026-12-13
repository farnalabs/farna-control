"""Architecture test: the merge-train failure path is a SINGLE cheap repair
pass, never a failure hot-loop (FAR-3025).

The merge queue deliberately repairs a failed train exactly once: the
``Triage build/validation failure`` step dispatches the Branch Fixer once at the
same admitted batch, and the ``Chain the next merge-train run`` step is gated on
``success()`` so a failed run cannot re-dispatch itself. Turning either into a
retry loop would burn runner spend on a train that keeps failing.

CI never executes ``.github/workflows/`` itself, so a future edit could silently
drop the one repair pass or reintroduce a hot loop with every other suite still
green. These two tests pin the load-bearing invariants by parsing the workflow
statically (``yaml.safe_load``):

1. The ``Triage build/validation failure`` step exists and its ``run`` block
   references ``dispatch_with_retry.sh`` exactly once.
2. It cannot be made non-blocking: a ``continue-on-error`` or a ``||`` no-op
   fallback on the dispatch statement would leave the repair pass unable to fail
   the run (FAR-3257, sharing the gate-step guard with the other CI pins).
3. The ``Chain the next merge-train run while an approved PR is waiting`` step
   exists and its ``if`` expression contains ``success()``.

Pure static test: no network, no live calls, no shell.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.architecture._ci_gate_pins import gate_step_violations

REPO_ROOT = Path(__file__).resolve().parents[3]
MERGE_QUEUE_YML = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"

TRIAGE_STEP_NAME = "Triage build/validation failure"
CHAIN_STEP_NAME = "Chain the next merge-train run while an approved PR is waiting"
DISPATCH_SCRIPT = "dispatch_with_retry.sh"


def _all_steps() -> list[dict[str, Any]]:
    """Every step across every job in ``merge-queue.yml``, flattened."""
    assert MERGE_QUEUE_YML.exists(), f"Workflow file missing: {MERGE_QUEUE_YML}"
    workflow = yaml.safe_load(MERGE_QUEUE_YML.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "merge-queue.yml did not parse to a mapping"

    steps: list[dict[str, Any]] = []
    for job in workflow.get("jobs", {}).values():
        for step in job.get("steps", []) or []:
            steps.append(step)
    return steps


def _job_owning_step(name: str) -> dict[str, Any]:
    """The single job that carries the unique step named ``name``."""
    assert MERGE_QUEUE_YML.exists(), f"Workflow file missing: {MERGE_QUEUE_YML}"
    workflow = yaml.safe_load(MERGE_QUEUE_YML.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "merge-queue.yml did not parse to a mapping"

    owners = [job for job in workflow.get("jobs", {}).values() if any(isinstance(step, dict) and step.get("name") == name for step in (job.get("steps") or []))]
    assert len(owners) == 1, f"merge-queue.yml must carry the step {name!r} in exactly one job, found {len(owners)}"
    return owners[0]


def _repair_pass_violations(job: dict[str, Any], *, failure_signals: tuple[str, ...] = ("needs.build.result", "needs.validate.result")) -> list[str]:
    """Every way the single repair pass can be neutered.

    The triage step is legitimately conditional - it only runs on a failed train -
    so the job-level and step-level ``if:``/``needs:`` arms are opted out. The
    job-level ADVISORY arm is still checked (a ``continue-on-error: true`` on the
    ``merge`` job would neuter the repair), and the step's ``if:`` must depend on
    the upstream results it relies on rather than be a constant. A ``||`` no-op
    fallback on the dispatch (or on a compound terminator that closes it) is
    rejected: either would leave a failed train unrepaired with this pin green.
    """
    return gate_step_violations(
        job,
        gate_label="merge-train repair",
        token=DISPATCH_SCRIPT,
        step_name=TRIAGE_STEP_NAME,
        job_label="the merge-train `merge` job",
        step_condition_consequence="can skip the repair pass on some trains",
        require_job_unconditional=False,
        require_step_unconditional=False,
        required_step_condition_tokens=failure_signals,
    )


def _find_step(name: str) -> dict[str, Any]:
    """Return the unique step named ``name``, failing loud if it is gone."""
    matches = [step for step in _all_steps() if step.get("name") == name]
    assert matches, f"merge-queue.yml has no step named {name!r}. If the step was renamed or removed, update this test's expectation AND confirm the merge-train failure path still performs exactly one repair pass (FAR-3025)."
    if len(matches) > 1:
        pytest.fail(f"merge-queue.yml has {len(matches)} steps named {name!r}; the failure path expects exactly one so the repair/chain semantics are unambiguous.")
    return matches[0]


def test_triage_failure_dispatches_the_branch_fixer_exactly_once() -> None:
    """The single repair pass is pinned: exactly one dispatch per failed train."""
    step = _find_step(TRIAGE_STEP_NAME)
    run = step.get("run")
    assert isinstance(run, str), f"Step {TRIAGE_STEP_NAME!r} has no string 'run' block; the repair pass was restructured and cannot be verified (FAR-3025)."

    count = run.count(DISPATCH_SCRIPT)
    assert count == 1, f"Step {TRIAGE_STEP_NAME!r} must reference {DISPATCH_SCRIPT!r} exactly once (a single cheap repair pass), but found {count} occurrence(s). More than one reintroduces a failure hot-loop; zero drops the repair entirely (FAR-3025)."


def test_triage_failure_step_cannot_be_made_non_blocking() -> None:
    """The repair dispatch must be able to fail the run: no advisory step, no swallowed exit."""
    job = _job_owning_step(TRIAGE_STEP_NAME)
    violations = _repair_pass_violations(job)
    assert not violations, "merge-queue.yml's repair pass can be silently neutered:\n" + "\n".join(violations)


#: A blocking repair step - passes every arm of ``_repair_pass_violations``.
_TRIAGE_STEP_RUN = "if DISPATCH_URL; then\n  bash scripts/dispatch_with_retry.sh\nfi\n"

#: A legitimate conditional ``if:`` - depends on the upstream results (the
#: failure signals the repair pass relies on) rather than being constant.
_TRIAGE_STEP_IF = 'always() && (contains(fromJSON(\'["failure","cancelled","timed_out"]\'), needs.build.result) || contains(fromJSON(\'["failure","cancelled","timed_out"]\'), needs.validate.result))'


def _synthetic_repair_job(step_overrides: dict | None = None) -> dict[str, Any]:
    """A minimal ``merge``-job-shaped job carrying one triage step.

    The base step is a valid repair pass; ``step_overrides`` replaces/adds fields
    to simulate the specific non-blocking shapes this pin guards against.
    """
    step: dict[str, Any] = {"name": TRIAGE_STEP_NAME, "if": _TRIAGE_STEP_IF, "run": _TRIAGE_STEP_RUN}
    step.update(step_overrides or {})
    return {"steps": [step]}


def test_repair_guard_flags_a_missing_triage_step() -> None:
    """A merge job with no triage step has dropped the repair pass."""
    violations = _repair_pass_violations({"steps": [{"name": "Merge the train", "run": "gh pr merge --squash"}]})
    assert any("has no step named" in violation for violation in violations), "guard did not flag a missing triage step:\n" + "\n".join(violations)


def test_repair_guard_flags_an_ambiguous_triage_step() -> None:
    """Two triage steps make the repair semantics ambiguous."""
    job = _synthetic_repair_job()
    job["steps"].append({"name": TRIAGE_STEP_NAME, "run": _TRIAGE_STEP_RUN})
    violations = _repair_pass_violations(job)
    assert any("has 2 steps named" in violation for violation in violations), "guard did not flag an ambiguous triage step:\n" + "\n".join(violations)


def test_repair_guard_flags_an_advisory_step() -> None:
    """A `continue-on-error` on the triage step leaves a failed train unrepaired."""
    violations = _repair_pass_violations(_synthetic_repair_job({"continue-on-error": True}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag an advisory repair step:\n" + "\n".join(violations)


def test_repair_guard_flags_a_swallowed_dispatch_exit() -> None:
    """A `|| true` on the dispatch statement discards a failed repair."""
    violations = _repair_pass_violations(_synthetic_repair_job({"run": "bash scripts/dispatch_with_retry.sh || true\n"}))
    assert any("no-op fallback" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a swallowed dispatch exit:\n" + "\n".join(violations)


def test_repair_guard_flags_a_removed_dispatch() -> None:
    """A triage step that no longer runs the dispatch script has dropped the repair."""
    violations = _repair_pass_violations(_synthetic_repair_job({"run": "echo 'nothing to repair'\n"}))
    assert any("does not run" in violation and DISPATCH_SCRIPT in violation for violation in violations), "guard did not flag a triage step without the dispatch:\n" + "\n".join(violations)


def test_repair_guard_flags_a_commented_out_dispatch() -> None:
    """A commented-out dispatch is not a shell statement (FAR-3257)."""
    violations = _repair_pass_violations(_synthetic_repair_job({"run": "# bash scripts/dispatch_with_retry.sh\n"}))
    assert any("as a shell statement" in violation and DISPATCH_SCRIPT in violation for violation in violations), "guard did not flag a commented-out dispatch:\n" + "\n".join(violations)


def test_repair_guard_allows_the_conditional_triage_step() -> None:
    """The triage step is meant to run only on a failed train; a result-based `if:` is not a neuter."""
    violations = _repair_pass_violations(_synthetic_repair_job({"if": "always() && (needs.build.result == 'failure' || needs.validate.result == 'failure')"}))
    assert not violations, "a legitimately conditional repair step must not be flagged:\n" + "\n".join(violations)


def test_repair_guard_flags_a_job_level_continue_on_error_even_when_conditional() -> None:
    """Opting the job out of the `if:`/`needs:` arms must NOT disable the advisory arm.

    The merge job is legitimately conditional, so its job-level `if:`/`needs:` are
    opted out. A job-level `continue-on-error: true` is a different downgrade -
    it makes a failing gate non-blocking - and nothing else pins it (FAR-3257,
    Major 2).
    """
    job = _synthetic_repair_job()
    job["continue-on-error"] = True
    violations = _repair_pass_violations(job)
    assert any("job is advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag a job-level advisory merge job:\n" + "\n".join(violations)


def test_repair_guard_flags_a_constant_false_condition() -> None:
    """A step `if: false` can never run the repair pass, so a failed train is never repaired."""
    violations = _repair_pass_violations(_synthetic_repair_job({"if": "false"}))
    assert any("provably constant" in violation for violation in violations), "guard did not flag a constant-false step `if:`:\n" + "\n".join(violations)


def test_repair_guard_flags_a_condition_ending_in_and_false() -> None:
    """A trailing `&& false` makes the condition always false - the repair never fires."""
    violations = _repair_pass_violations(_synthetic_repair_job({"if": "always() && failure() && false"}))
    assert any("provably constant" in violation for violation in violations), "guard did not flag a trailing `&& false` condition:\n" + "\n".join(violations)


def test_repair_guard_flags_a_condition_ending_in_or_true() -> None:
    """A trailing `|| true` makes the condition always true - the repair runs on every train."""
    violations = _repair_pass_violations(_synthetic_repair_job({"if": "failure() || true"}))
    assert any("provably constant" in violation for violation in violations), "guard did not flag a trailing `|| true` condition:\n" + "\n".join(violations)


def test_repair_guard_flags_a_condition_that_ignores_the_failure_signals() -> None:
    """A conditional step whose `if:` omits the upstream results cannot depend on them."""
    violations = _repair_pass_violations(_synthetic_repair_job({"if": "always() && failure()"}))
    assert any("does not reference" in violation and "needs.build.result" in violation for violation in violations), "guard did not flag an `if:` that ignores the failure signals:\n" + "\n".join(violations)


def test_repair_guard_ignores_an_auxiliary_best_effort_fallback() -> None:
    """A `|| true` on an unrelated best-effort read must not be read as a swallowed gate."""
    run = "git log --oneline 2>/dev/null || true\nif DISPATCH_URL; then\n  bash scripts/dispatch_with_retry.sh\nfi\n"
    violations = _repair_pass_violations(_synthetic_repair_job({"run": run}))
    assert not violations, "an auxiliary best-effort fallback must not be flagged as a swallowed gate exit:\n" + "\n".join(violations)


def test_repair_guard_accepts_a_clean_repair_step() -> None:
    """The blocking form passes: non-advisory, dispatch present, no swallowed exit."""
    violations = _repair_pass_violations(_synthetic_repair_job())
    assert not violations, "guard must pass on a clean repair step:\n" + "\n".join(violations)


def test_chain_step_is_gated_on_success_so_a_failed_run_cannot_redispatch() -> None:
    """A failed run must not chain itself: the chain step is success()-gated."""
    step = _find_step(CHAIN_STEP_NAME)
    if_expr = step.get("if")
    assert isinstance(if_expr, str), f"Step {CHAIN_STEP_NAME!r} has no string 'if' expression; a failed run could re-dispatch itself and hot-loop (FAR-3025)."
    assert "success()" in if_expr, f"Step {CHAIN_STEP_NAME!r} must be gated on success() so a failed train does not chain the next run, but its 'if' was: {if_expr!r} (FAR-3025)."
