"""Architecture test: a cut freezes main at the RC commit before long release work.

A ``cut`` tags the release candidate at the version-bump merge commit. Before
FAR-2831 the authoritative ``release-freeze`` branch was pushed only in the tag
step, after the long exact-commit schema-freshness proof, so ``main`` could merge
other PRs past the RC in that window. On the first 0.3.331 cut the bump PR
merged as ``0c6e4ce1c`` at 18:06:31 (the RC tag commit) and another PR merged as
``ecd445fe`` at 18:12:46 - six minutes later - while the freeze was pushed at
the RC commit only around 18:45. ``promote`` safety 4 requires ``origin/main`` to
equal the validated RC commit, so that RC could never be promoted, and a later
manual deploy shipped the newer commit to production mid-validation.

The cut must therefore establish the freeze at the bump merge commit as soon as
that commit exists - before the schema proof and every build/publication job -
and it must assert ``origin/main`` still equals the RC commit both when it
freezes and when it tags, failing closed with a message naming both commits.

These tests parse the workflow YAML; they do not execute it. The step-level
rehearsals live in ``tests/unit/test_deploy_workflow_rehearsal.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
MAIN_ASSERT_HELPER = REPO_ROOT / "scripts" / "release-assert-main-at-rc.sh"
MAIN_ASSERT_INVOCATION = "scripts/release-assert-main-at-rc.sh"

#: The step that establishes the freeze at the bump merge commit, and the tag
#: step that must keep asserting main has not moved since.
EARLY_FREEZE_STEP_ID = "early-freeze"
CUT_STEP_ID = "cut"
CUT_COMMIT_STEP_ID = "cut-commit"

#: Step ids in the ``release`` job that consume the window a cut must not spend
#: unfrozen: the exact-commit schema proof and the publication steps that run
#: inside the job. The separate bundle/installer/Release jobs are covered by the
#: ``needs: release`` dependency asserted below.
_LONG_OR_PUBLISHING_STEP_IDS = (
    "schema-freshness",
    "publish_runner_image",
    "publish_images",
)

#: Jobs that build, sign, package or publish the release. Each must run after the
#: ``release`` job, so a freeze established inside that job precedes them.
#: ``produce-sbom`` is deliberately absent: it inspects the resolved target in
#: parallel with the release job and neither consumes the freeze nor publishes a
#: release.
_PUBLICATION_JOBS = (
    "bundle",
    "linux-deb",
    "windows-native-artifacts",
    "windows-installer",
    "macos-installer",
    "final-release-manifest",
    "verify-notarization-tickets",
    "publish-release",
    "dispatch-staple-retry",
    "dispatch-apt-repo",
    "attest-artefacts",
)


def _workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "release-unified.yml did not parse as a mapping"
    return loaded


def _release_steps() -> list[dict[str, Any]]:
    steps = _workflow()["jobs"]["release"]["steps"]
    assert isinstance(steps, list), "the release job has no step list"
    return steps


def _step_index(steps: list[dict[str, Any]], step_id: str) -> int:
    indexes = [index for index, step in enumerate(steps) if step.get("id") == step_id]
    assert len(indexes) == 1, f"expected exactly one step with id {step_id!r}, found {len(indexes)}"
    return indexes[0]


def _run_text(step: dict[str, Any]) -> str:
    run = step.get("run")
    assert isinstance(run, str), f"step {step.get('name')!r} has no shell run block"
    return run


def _transitive_needs(jobs: dict[str, Any], job_id: str) -> set[str]:
    seen: set[str] = set()
    pending = [job_id]
    while pending:
        current = pending.pop()
        needs = jobs[current].get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        for need in needs:
            if need not in seen:
                seen.add(need)
                pending.append(need)
    return seen


def test_freeze_is_established_at_the_cut_commit_before_long_release_work() -> None:
    """The freeze lands at the bump merge commit, not after the proof and builds."""
    steps = _release_steps()
    freeze_index = _step_index(steps, EARLY_FREEZE_STEP_ID)
    freeze = steps[freeze_index]

    # It freezes exactly the commit the bump PR merged as, never a later HEAD or
    # a fresh origin/main sample.
    assert freeze["env"]["CUT_SHA"] == "${{ steps.cut-commit.outputs.cut_sha }}"
    assert "inputs.mode == 'cut'" in freeze["if"]
    assert "inputs.freeze == 'true'" in freeze["if"]

    freeze_run = _run_text(freeze)
    assert 'git branch -f release-freeze "$CUT_SHA"' in freeze_run
    assert "refs/heads/release-freeze:refs/heads/release-freeze" in freeze_run
    # Create-only. The ruleset-protected force pushes are the existing marker
    # MOVES; a new force push here would widen that budget without review.
    assert "--force" not in freeze_run

    # It runs after the commit exists and before every long or publishing step
    # of the release job.
    assert _step_index(steps, CUT_COMMIT_STEP_ID) < freeze_index
    for step_id in _LONG_OR_PUBLISHING_STEP_IDS:
        assert freeze_index < _step_index(steps, step_id), f"{EARLY_FREEZE_STEP_ID} must precede {step_id}"

    # And every publication job starts only after the release job completes, so
    # the freeze cannot be established after any of them.
    jobs = _workflow()["jobs"]
    for job_id in _PUBLICATION_JOBS:
        assert "release" in _transitive_needs(jobs, job_id), f"{job_id} must run after the release job"


def test_a_failed_cut_before_tagging_does_not_strand_the_early_freeze() -> None:
    """The cut exports the commit it froze, and the finalizer clears exactly that one.

    Freezing before the long proof means a cut can fail before it tags, when no
    RC tag exists for the FAR-2316 finalizer to prove ownership from - so without
    this path a failed cut would pause every merge. The release job records the
    commit it froze and the finalizer clears only that commit, still letting a
    published bundle win.
    """
    workflow = _workflow()
    outputs = workflow["jobs"]["release"]["outputs"]
    assert outputs["early_freeze_sha"] == "${{ steps.early-freeze.outputs.freeze_sha }}"

    steps = workflow["jobs"]["freeze-cleanup"]["steps"]
    candidates = [step for step in steps if "early_freeze_sha" in str(step.get("if", ""))]
    assert len(candidates) == 1, "exactly one finalizer step must own the early freeze"
    step = candidates[0]
    assert "needs.release.outputs.early_freeze_sha" in step["if"]

    run = _run_text(step)
    # Ownership is the recorded commit; anything else is preserved.
    assert 'if [ "$freeze_sha" != "$EARLY_FREEZE_SHA" ]; then' in run
    assert "::error::" in run
    assert 'marker_git push "$MARKER_REMOTE" --delete refs/heads/release-freeze' in run
    # A published bundle always wins, exactly as in the stranded-freeze finalizer.
    assert "refs/tags/bundle-v${VERSION}" in run


def test_tag_and_freeze_fail_closed_when_main_has_moved_past_the_rc() -> None:
    """Both the early freeze and the tag assert origin/main == the RC commit.

    The guard must name both commits so a recurrence is diagnosable from the
    failure itself, instead of surfacing much later as a promote refusal.
    """
    assert MAIN_ASSERT_HELPER.is_file(), f"{MAIN_ASSERT_INVOCATION} is the shared main-has-not-moved guard"

    helper = MAIN_ASSERT_HELPER.read_text(encoding="utf-8")
    assert "git rev-parse origin/main" in helper
    assert "exit 1" in helper

    error_lines = [line for line in helper.splitlines() if "::error::" in line]
    assert error_lines, "the guard must fail with an ::error:: annotation"
    naming = [line for line in error_lines if "${RC_SHA}" in line and "${MAIN_SHA}" in line]
    assert naming, "the guard's failure must name both the RC commit and the current origin/main commit"

    steps = _release_steps()

    freeze_run = _run_text(steps[_step_index(steps, EARLY_FREEZE_STEP_ID)])
    assert f'{MAIN_ASSERT_INVOCATION} "$CUT_SHA"' in freeze_run
    assert freeze_run.index(MAIN_ASSERT_INVOCATION) < freeze_run.index("git branch -f release-freeze")

    cut_run = _run_text(steps[_step_index(steps, CUT_STEP_ID)])
    assert f'{MAIN_ASSERT_INVOCATION} "$RC_SHA"' in cut_run
    assert cut_run.index(MAIN_ASSERT_INVOCATION) < cut_run.index('git tag -a "$RC_TAG"')
