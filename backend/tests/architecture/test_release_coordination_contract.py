"""Architecture contract for FAR-3477 release/merge coordination wiring."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MODULE = REPO_ROOT / ".github" / "scripts" / "release_coordination.py"


def _workflow(name: str) -> dict[str, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(workflow: dict[str, Any], job: str) -> list[dict[str, Any]]:
    steps = workflow["jobs"][job]["steps"]
    assert isinstance(steps, list)
    return steps


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"missing step {name!r}")


def test_release_marker_pushes_are_behind_the_authorised_service_operation() -> None:
    module = MODULE.read_text(encoding="utf-8")
    assert "RELEASE_COORDINATION_AUTHORIZED" in module
    assert "def marker_git_service" in module
    assert "only accepts marker push operations" in module

    release = _workflow("release-unified.yml")
    for job in release["jobs"].values():
        for step in job.get("steps", []):
            run = step.get("run")
            if not isinstance(run, str):
                continue
            if "marker_git() {" in run:
                assert "release_coordination.py" in run
                assert "marker git --repo-root . --remote origin --" in run
            assert "git push origin --delete refs/heads/release-freeze" not in run
            assert "git push origin refs/heads/release-freeze" not in run
            assert "git push origin --delete refs/heads/release-publication-hold" not in run


def test_merge_queue_uses_shared_lock_and_promote_only_gate() -> None:
    merge = _workflow("merge-queue.yml")
    steps = _steps(merge, "merge")
    names = [step.get("name") for step in steps]
    lock_index = _step_index(steps, "Acquire release coordination lock for merge")
    toctou_index = names.index("Re-verify freeze before merging (TOCTOU guard)")
    gate_index = names.index("Validate promote-only landing authority")
    merge_index = names.index("Promote the validated batch via protected batch promotion")
    release_index = names.index("Record release coordination outcome and release merge lock")
    assert lock_index < toctou_index < gate_index < merge_index < release_index
    lock_run = steps[_step_index(steps, "Acquire release coordination lock for merge")]["run"]
    assert "release_coordination.py lock acquire" in lock_run
    assert "--operation merge" in lock_run
    gate_run = steps[gate_index]["run"]
    assert "release_coordination.py validate-merge" in gate_run
    release_run = steps[release_index]["run"]
    assert "release_coordination.py merge-complete" in release_run
    assert "release_coordination.py lock release" in release_run
    assert "lock ambiguous" in release_run
    assert steps[release_index]["if"].startswith("always()")
    assert "delete refs/heads/release-freeze" not in (WORKFLOWS / "merge-queue.yml").read_text(encoding="utf-8")
    assert "git push origin --delete refs/heads/release-freeze" not in (WORKFLOWS / "merge-queue.yml").read_text(encoding="utf-8")


def test_release_promotion_records_intent_before_thaw_and_releases_lock_before_wait() -> None:
    release = _workflow("release-unified.yml")
    steps = _steps(release, "release")
    promote = next(step for step in steps if step.get("name") == "Promote to GA and lift freeze")
    run = promote["run"]
    begin_index = run.index("promote-begin")
    wait_index = run.index("MAX_POLLS=360")
    assert begin_index < wait_index
    assert "release_coordination.py" in run[:begin_index]
    assert '--promote-pr "$PR_NUMBER"' in run
    assert '--promote-head "$PR_SHA"' in run
    # No lock is held by the shell across the wait; promote-begin releases it.
    assert "lock acquire" not in run
    assert "promote-complete" in run
    assert "promote-restore" in run
    assert 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-freeze' not in run


def test_watchdog_and_startup_reconcile_restore_alert_only() -> None:
    watchdog = _workflow("merge-queue-watchdog.yml")
    steps = _steps(watchdog, "sweep")
    reconcile_index = _step_index(steps, "Reconcile the durable release coordination state (watchdog restore/alert only)")
    reconcile = steps[reconcile_index]
    run = reconcile["run"]
    assert "release_coordination.py" in run
    assert "reconcile" in run
    assert "--mode watchdog" in run
    assert "--restore-marker" in run
    assert "authorize" not in run
    assert "promote" not in run
    assert "delete refs/heads" not in run
    assert "git push origin --delete refs/heads/release-freeze" not in (WORKFLOWS / "merge-queue-watchdog.yml").read_text(encoding="utf-8")
    assert "git push origin --delete refs/heads/release-freeze" not in run

    merge = _workflow("merge-queue.yml")
    admit = _steps(merge, "admit")
    startup = steps_for_name(admit, "Reconcile durable release coordination state (startup)")
    assert "release_coordination.py reconcile" in startup["run"]
    assert "--mode startup" in startup["run"]
    assert "--restore-marker" in startup["run"]


def steps_for_name(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return steps[_step_index(steps, name)]


def test_watchdog_sweep_still_runs_when_reconcile_fails_closed() -> None:
    watchdog = _workflow("merge-queue-watchdog.yml")
    steps = _steps(watchdog, "sweep")
    reconcile = steps_for_name(steps, "Reconcile the durable release coordination state (watchdog restore/alert only)")
    sweep = steps_for_name(steps, "Cancel stuck merge-queue runs and re-arm")
    escalate = steps_for_name(steps, "Escalate alert to Linear (deduped per condition)")
    assert "always()" in str(reconcile.get("if") or "")
    assert "always()" in str(sweep.get("if") or "")
    assert "failure()" in str(escalate.get("if") or "")
    assert _step_index(steps, "Reconcile the durable release coordination state (watchdog restore/alert only)") < _step_index(steps, "Cancel stuck merge-queue runs and re-arm")
