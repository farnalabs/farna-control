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
2. The ``Chain the next merge-train run while an approved PR is waiting`` step
   exists and its ``if`` expression contains ``success()``.

Pure static test: no network, no live calls, no shell.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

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


def test_chain_step_is_gated_on_success_so_a_failed_run_cannot_redispatch() -> None:
    """A failed run must not chain itself: the chain step is success()-gated."""
    step = _find_step(CHAIN_STEP_NAME)
    if_expr = step.get("if")
    assert isinstance(if_expr, str), f"Step {CHAIN_STEP_NAME!r} has no string 'if' expression; a failed run could re-dispatch itself and hot-loop (FAR-3025)."
    assert "success()" in if_expr, f"Step {CHAIN_STEP_NAME!r} must be gated on success() so a failed train does not chain the next run, but its 'if' was: {if_expr!r} (FAR-3025)."
