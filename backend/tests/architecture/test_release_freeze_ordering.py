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
and, when a freeze is being established (``freeze=true``), assert ``origin/main``
still equals the RC commit both when it freezes and when it tags, failing closed
with a message naming both commits. A ``freeze=false`` dispatch establishes no
freeze and cannot be promoted, so it performs no main-equality assert and main
may advance during its proof. A recut applies the same rule to its resolved
target, except that an explicit ``target_sha`` pin is an immutable validated
commit and is tagged as resolved rather than asserted against main.

These tests parse the workflow YAML; they do not execute it. The executable
rehearsals that run the assert helper, the create-only freeze lease and the
early-freeze finalizer live in
``tests/unit/test_deploy_workflow_rehearsal.py``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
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

#: Preparation steps in the ``release-prepare`` job that must run after the
#: early freeze. The multi-architecture image build jobs and the final ``release``
#: job depend on ``release-prepare`` so the freeze precedes them.
_LONG_OR_PUBLISHING_STEP_IDS = ("schema-freshness",)

#: Build and finalization jobs that consume the window a cut must not spend
#: unfrozen. Each must depend on ``release-prepare`` so the early freeze
#: precedes every long build and publication step.
_PREPARED_JOBS = (
    "build-runner-image",
    "assemble-runner-image",
    "build-release-images",
    "assemble-release-images",
    "release",
)

#: Jobs that build, sign, package or publish the release. Each must run after the
#: final ``release`` job (which depends on ``release-prepare``), so the freeze
#: established in ``release-prepare`` precedes them.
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
    steps = _workflow()["jobs"]["release-prepare"]["steps"]
    assert isinstance(steps, list), "the release-prepare job has no step list"
    return steps


def _step_index(steps: list[dict[str, Any]], step_id: str) -> int:
    indexes = [index for index, step in enumerate(steps) if step.get("id") == step_id]
    assert len(indexes) == 1, f"expected exactly one step with id {step_id!r}, found {len(indexes)}"
    return indexes[0]


def _run_text(step: dict[str, Any]) -> str:
    run = step.get("run")
    assert isinstance(run, str), f"step {step.get('name')!r} has no shell run block"
    return run


#: A bare ``--force`` (not ``--force-with-lease``). The early freeze must be
#: create-only; a bare force push could fast-forward an existing marker.
_BARE_FORCE = re.compile(r"--force(?!-)")


def _assert_truthy_boolean_input(condition: str, input_name: str) -> None:
    """Assert a step condition tests a boolean input in its boolean form.

    GitHub preserves a ``workflow_dispatch`` ``type: boolean`` input as a
    boolean, and expression ``==`` coerces mismatched types (``true`` -> 1,
    ``'true'`` -> NaN), so ``inputs.foo == 'true'`` is always false and the step
    never runs. The condition must use the bare boolean (``inputs.foo``) or a
    boolean comparison (``inputs.foo == true``). This also rejects the inverse
    (``!inputs.foo`` / ``== false`` / ``!= true``) so a future inversion is
    caught rather than silently shipping a step that can never run.
    """
    expression = condition.strip()
    needle = re.escape(f"inputs.{input_name}")
    assert re.search(rf"(?<![\w.])inputs\.{re.escape(input_name)}\b", expression), f"{input_name} is not tested in condition: {condition!r}"
    assert re.search(rf"!\s*{needle}\b", expression) is None, f"{input_name} is negated, so the condition can never select the release: {condition!r}"
    assert re.search(rf"{needle}\s*(==|!=)\s*['\"]", expression) is None, f"{input_name} is compared to a string literal; a boolean input is preserved as a boolean, so this never matches: {condition!r}"
    assert re.search(rf"{needle}\s*==\s*false\b", expression) is None, f"{input_name} is compared to boolean false: {condition!r}"
    assert re.search(rf"{needle}\s*!=\s*true\b", expression) is None, f"{input_name} is negated with != true: {condition!r}"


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
    # A workflow_dispatch boolean input is preserved as a boolean, so the
    # string comparison ``inputs.freeze == 'true'`` never matches and the step
    # never runs. Require the boolean form and reject the bug and its inverse.
    _assert_truthy_boolean_input(freeze["if"], "freeze")

    freeze_run = _run_text(freeze)
    assert 'git branch -f release-freeze "$CUT_SHA"' in freeze_run
    assert "refs/heads/release-freeze:refs/heads/release-freeze" in freeze_run
    # Create-only: never a bare force push (which would fast-forward and
    # displace an existing marker), and the push asserts the ref was absent via
    # an empty expected lease value.
    assert "--force-with-lease=refs/heads/release-freeze:" in freeze_run
    assert _BARE_FORCE.search(freeze_run) is None, "the early freeze must be create-only, never a bare force push that could displace another release's freeze"
    # An existing freeze fails the cut loudly instead of being taken over.
    assert "refs/heads/release-freeze already exists" in freeze_run

    # It runs after the commit exists and before every long or publishing step
    # of the release-prepare job.
    assert _step_index(steps, CUT_COMMIT_STEP_ID) < freeze_index
    for step_id in _LONG_OR_PUBLISHING_STEP_IDS:
        assert freeze_index < _step_index(steps, step_id), f"{EARLY_FREEZE_STEP_ID} must precede {step_id}"

    # And every build or publication job starts only after the release-prepare
    # job's steps and the final release job complete, so the freeze cannot be
    # established after any of them.
    jobs = _workflow()["jobs"]
    for job_id in _PREPARED_JOBS:
        assert "release-prepare" in _transitive_needs(jobs, job_id), f"{job_id} must run after release-prepare"
    for job_id in _PUBLICATION_JOBS:
        assert "release" in _transitive_needs(jobs, job_id), f"{job_id} must run after the release job"


def test_a_failed_cut_before_tagging_does_not_strand_the_early_freeze() -> None:
    """The cut exports the commit it froze, and the finalizer clears exactly that one.

    Freezing before the long proof means a cut can fail before it tags, when no
    RC tag exists for the FAR-2316 finalizer to prove ownership from - so without
    this path a failed cut would pause every merge. The ``release-prepare`` job
    records the commit it froze, the final ``release`` job re-exports it, and the
    finalizer clears only that commit, still letting a published bundle win.
    """
    workflow = _workflow()
    outputs = workflow["jobs"]["release"]["outputs"]
    assert outputs["early_freeze_sha"] == "${{ needs.release-prepare.outputs.early_freeze_sha }}"
    prepare_outputs = workflow["jobs"]["release-prepare"]["outputs"]
    assert prepare_outputs["early_freeze_sha"] == "${{ steps.early-freeze.outputs.freeze_sha }}"

    assert "release-prepare" in workflow["jobs"]["freeze-cleanup"]["needs"]
    steps = workflow["jobs"]["freeze-cleanup"]["steps"]
    candidates = [step for step in steps if "early_freeze_sha" in str(step.get("if", ""))]
    assert len(candidates) == 1, "exactly one finalizer step must own the early freeze"
    step = candidates[0]
    assert "needs.release-prepare.outputs.early_freeze_sha" in step["if"]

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

    # The tag-time assert must be gated on a freeze being established. A cut or
    # recut dispatched with freeze=false establishes no freeze and cannot be
    # promoted, so main may legitimately advance during the long proof; the
    # assert must not abort that default dispatch (docs/release-process.md).
    freeze_gate = 'if [ "${{ inputs.freeze }}" = "true" ]; then'
    assert freeze_gate in cut_run
    assert cut_run.index(freeze_gate) < cut_run.index(MAIN_ASSERT_INVOCATION)

    recut_run = _run_text(steps[_step_index(steps, "recut")])
    recut_gate = 'if [ "${{ inputs.freeze }}" = "true" ] && [ "${TARGET_PINNED:-false}" != "true" ]; then'
    assert recut_gate in recut_run
    assert recut_run.index(recut_gate) < recut_run.index(MAIN_ASSERT_INVOCATION)


@pytest.mark.parametrize(
    ("condition", "accepted", "match"),
    [
        # Boolean form (bare and compared to boolean true) is accepted.
        (
            "inputs.mode == 'cut' && inputs.freeze && steps.cut-commit.outcome == 'success'",
            True,
            "",
        ),
        ("inputs.mode == 'cut' && inputs.freeze == true", True, ""),
        # The bug: a boolean input compared to the string form never matches.
        ("inputs.mode == 'cut' && inputs.freeze == 'true'", False, "compared to a string literal"),
        ('inputs.mode == "cut" && inputs.freeze != "true"', False, "compared to a string literal"),
        # Inversions must be caught rather than silently shipping a never-run step.
        ("inputs.mode == 'cut' && !inputs.freeze", False, "is negated"),
        ("inputs.mode == 'cut' && inputs.freeze == false", False, "compared to boolean false"),
        ("inputs.mode == 'cut' && inputs.freeze != true", False, "negated with"),
        # A condition that does not test the input at all is not coverage of it.
        ("inputs.mode == 'cut'", False, "is not tested"),
    ],
    ids=[
        "accepts-bare-boolean",
        "accepts-boolean-equals-true",
        "rejects-string-true",
        "rejects-string-not-true",
        "rejects-negated",
        "rejects-equals-false",
        "rejects-not-equals-true",
        "rejects-missing-input",
    ],
)
def test_boolean_input_guard_rejects_the_string_form_and_its_inverse(condition: str, accepted: bool, match: str) -> None:
    """Mutation-style check on the guard: the original defect and its inverse fail.

    This pins the CONTRACT (tests a boolean input in boolean form), not the
    current text of the workflow, so a regression fails here rather than only
    surfacing as a release step that never runs.
    """
    if accepted:
        _assert_truthy_boolean_input(condition, "freeze")
        return
    with pytest.raises(AssertionError, match=re.escape(match)):
        _assert_truthy_boolean_input(condition, "freeze")


def test_no_step_condition_compares_a_dispatch_input_to_a_string_boolean() -> None:
    """Systematic sweep: no step condition compares any input to 'true'/'false'.

    Every workflow_dispatch boolean input is preserved as a boolean, so such a
    comparison never matches regardless of which input it names.
    """
    string_boolean = re.compile(r"inputs\.[A-Za-z0-9_-]+\s*(?:==|!=)\s*[\"'](?:true|false)[\"']")
    offenders: list[str] = []
    for job_id, job in _workflow()["jobs"].items():
        job_condition = str(job.get("if", ""))
        if string_boolean.search(job_condition):
            offenders.append(f"{job_id} (job if): {job_condition}")
        for step in job.get("steps", []) or []:
            condition = str(step.get("if", ""))
            if string_boolean.search(condition):
                offenders.append(f"{job_id} / {step.get('name')}: {condition}")
    assert not offenders, "boolean inputs compared to the string form never match:\n" + "\n".join(offenders)


def test_recut_asserts_main_before_the_long_proof_and_before_tagging() -> None:
    """A recut closes the same window: main must equal the resolved target.

    The guard runs before the long schema proof (fail fast rather than after up
    to an hour) and again immediately before the RC tag, so a commit merged
    during the proof can never be tagged as an unpromotable RC.
    """
    steps = _release_steps()
    guard_index = _step_index(steps, "recut-target-guard")
    guard = steps[guard_index]

    assert "inputs.mode == 'recut'" in guard["if"]
    assert guard["env"]["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"
    guard_run = _run_text(guard)
    assert f'{MAIN_ASSERT_INVOCATION} "$TARGET_SHA"' in guard_run

    # Before the long proof and before the tag step.
    assert guard_index < _step_index(steps, "schema-freshness")
    assert guard_index < _step_index(steps, "recut")

    # And re-asserted immediately before the tag is created.
    recut_run = _run_text(steps[_step_index(steps, "recut")])
    assert f'{MAIN_ASSERT_INVOCATION} "$RC_SHA"' in recut_run
    assert recut_run.index(MAIN_ASSERT_INVOCATION) < recut_run.index('git tag -a "$RC_TAG"')


def test_recut_target_guard_never_rejects_a_valid_pinned_target() -> None:
    """A pinned recut must tag its validated target, not be rejected on main.

    ``resolve-target`` accepts a ``target_sha`` that is an ancestor of
    ``origin/main`` (the input advertises pinning), so a pinned target is an
    explicit, immutable commit that deliberately does not track main. The
    pre-proof guard must therefore skip the main-equality assert for a pin, and
    only assert an unpinned target when a freeze is being established (a
    ``freeze=false`` recut cannot be promoted and lets main advance during the
    proof). Both skips must precede the assert so neither case is aborted.
    """
    steps = _release_steps()
    guard = steps[_step_index(steps, "recut-target-guard")]

    assert guard["env"]["TARGET_PINNED"] == "${{ needs.resolve-target.outputs.target_pinned }}"
    guard_run = _run_text(guard)

    freeze_skip = 'if [ "${{ inputs.freeze }}" != "true" ]; then'
    pinned_skip = 'if [ "${TARGET_PINNED:-false}" = "true" ]; then'
    assert freeze_skip in guard_run
    assert pinned_skip in guard_run

    assert guard_run.index(freeze_skip) < guard_run.index(MAIN_ASSERT_INVOCATION)
    assert guard_run.index(pinned_skip) < guard_run.index(MAIN_ASSERT_INVOCATION)
    # The pinned skip exits before it can ever reach the main-equality assert,
    # so a pinned recut is tagged as resolved rather than rejected.
    pinned_block = guard_run[guard_run.index(pinned_skip) :]
    assert "exit 0" in pinned_block[: pinned_block.index(MAIN_ASSERT_INVOCATION)]
