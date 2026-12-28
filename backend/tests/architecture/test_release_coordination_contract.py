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
