"""Structural gate: merge-queue.yml must classify conflict-class Branch Fixer
dispatches with the structural ``taskKind`` marker pr-conflict-reconcile.yml
already sends (FAR-2033).

Only a live merge-train tick with a real conflict can prove the field reaches
the Branch Fixer, and CI never exercises that path. This test is the gate that
keeps the payload honest. The legacy ``queue`` job's conflict- and
migration-collision dispatches were folded into the merge train's single
``Triage excluded PRs`` step, so that one dispatch must carry
``taskKind: conflict`` (a conflict and a migration collision are the same
conflict-class work), while the genuine CI-failure ``Triage build/validation
failure`` dispatch must keep omitting it - an absent marker is what selects the
CI-failure profile.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"

EXCLUDED_STEP = "- name: Triage excluded PRs (migration collisions / conflicts)"
CI_FAILURE_STEP = "- name: Triage build/validation failure"


def _raw() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _workflow() -> dict:
    return yaml.safe_load(_raw())


def _step_block(marker: str) -> str:
    """Raw text of one step, up to the next step at the same indentation.

    Scoping to the step matters: both dispatches carry a ``phase``, so a
    file-wide substring check would pass even if only one of them gained the
    marker.
    """
    raw = _raw()
    start = raw.index(marker)
    rest = raw[start + len(marker) :]
    end = rest.find("\n      - name: ")
    return rest if end == -1 else rest[:end]


def test_workflow_file_exists_and_parses() -> None:
    assert WORKFLOW.exists(), f"Workflow file missing: {WORKFLOW}"
    wf = _workflow()
    assert isinstance(wf, dict), "YAML root is not a mapping"


def test_excluded_prs_dispatch_carries_conflict_task_kind() -> None:
    """FAR-2033: conflict / migration-collision runs carried a ``phase`` and no
    ``taskKind``, so the receiver had to guess the task kind and conflict work
    inherited the CI-failure profile. The train's ``Triage excluded PRs`` step
    handles both classes, so it must send ``taskKind: conflict``."""
    block = _step_block(EXCLUDED_STEP)
    assert '--arg phase "migration-collision"' in block, "migration-collision phase marker missing"
    assert '--arg taskKind "conflict"' in block, "excluded-PR dispatch omits --arg taskKind (FAR-2033)"
    assert "taskKind: $taskKind" in block, "excluded-PR jq object omits the taskKind key (FAR-2033)"


def test_excluded_prs_dispatch_names_the_collision_prs() -> None:
    """The migration-collision detail is what lets the receiver identify the
    excluded PRs; a dispatch that dropped it would send a bare phase marker."""
    block = _step_block(EXCLUDED_STEP)
    assert '--arg collisionPrs "$EXCLUDED"' in block, "excluded-PR dispatch no longer names the excluded PRs"
    assert "collisionPrs: $collisionPrs" in block, "excluded-PR jq object omits the collisionPrs key"


def test_ci_failure_dispatch_deliberately_omits_task_kind() -> None:
    """The CI-failure dispatch must keep no ``taskKind``: an absent marker is
    what selects the CI-failure retry ladder. Adding it would change the
    receiving profile for genuine CI failures - FAR-2025/FAR-2032 territory."""
    block = _step_block(CI_FAILURE_STEP)
    assert '--arg phase "ci-failure"' in block, "ci-failure phase marker missing"
    assert "--arg taskKind" not in block, "CI-failure dispatch must not set a taskKind (FAR-2033)"
    assert "taskKind: $taskKind" not in block, "CI-failure jq object must not carry a taskKind (FAR-2033)"
