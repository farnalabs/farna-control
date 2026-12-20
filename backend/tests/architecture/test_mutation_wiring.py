"""The FAR-2706 mutation gate's CI wiring, pinned.

`scripts/run_diff_mutation.py` is only a control while the two workflows that
invoke it stay wired the way the ticket specifies. Nothing in the unit suite
reads them, so a rename, a flipped `continue-on-error`, a budget edit or a
dropped module would silently disarm the gate while every script test stayed
green. This module is the structural guard for that seam:

* the diff gate's advisory-to-blocking switch must stay variable-gated and must
  actually pass `--blocking`, so a run can never block (or fail to block) on a
  hard-coded value;
* the diff gate must still be triggered by the paths it claims to cover;
* the weekly trend must run `--kill-rate` over exactly the modules the baseline
  has floors for - a module that is scored but has no floor fails closed, and a
  module with a floor that is not scored is a floor nobody checks.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DIFF_WORKFLOW = WORKFLOWS / "mutation-diff.yml"
WEEKLY_WORKFLOW = WORKFLOWS / "mutation-testing.yml"
BASELINE = REPO_ROOT / "backend" / "tests" / "architecture" / "mutation_survivor_baseline.json"

#: The modules the weekly job scores. Kept in sync with the workflow's
#: ``--modules`` argument; ``test_every_scored_module_has_a_baseline_floor``
#: checks the other half of the contract.
WEEKLY_MODULES = ("farna.core.graph_validator", "farna.db.rls", "farna.core.runtime_config.key_bridge", "farna.auth.jwt", "farna.core.ssrf", "farna.core.evidence_pack.verify")


def _workflow_text(path: Path) -> str:
    assert path.is_file(), f"{path} is missing: the mutation gate has no workflow"
    return path.read_text(encoding="utf-8")


def _job_block(text: str, job: str) -> str:
    """The lines of one jobs.<job> block, up to the next top-level job key."""
    match = re.search(rf"^  {re.escape(job)}:\n(?P<body>(?:^ {{4}}.*\n|^\n)*)", text, re.MULTILINE)
    assert match, f"jobs.{job} not found"
    return match.group("body")


def test_diff_gate_blocks_only_through_the_repository_variable():
    """`continue-on-error` must be the variable expression, never a literal."""
    job = _job_block(_workflow_text(DIFF_WORKFLOW), "mutation-diff")

    assert "continue-on-error: ${{ vars.MUTATION_DIFF_BLOCKING != 'true' }}" in job


def test_diff_gate_passes_blocking_from_the_repository_variable():
    """A variable that is read but never forwarded would make the flip a no-op."""
    text = _workflow_text(DIFF_WORKFLOW)

    assert "BLOCKING: ${{ vars.MUTATION_DIFF_BLOCKING }}" in text
    assert 'if [ "$BLOCKING" = "true" ]; then' in text
    assert 'blocking_flag="--blocking"' in text
    assert "$blocking_flag" in text


def test_diff_gate_is_triggered_by_the_paths_it_claims_to_cover():
    text = _workflow_text(DIFF_WORKFLOW)
    pull_request = text[text.index("on:") : text.index("permissions:")]

    for needed in (
        '"backend/src/farna/**"',
        '"backend/tests/architecture/mutation_survivor_baseline.json"',
        '"backend/pyproject.toml"',
        '"scripts/run_diff_mutation.py"',
        '".github/workflows/mutation-diff.yml"',
    ):
        assert needed in pull_request, f"{needed} is missing from the pull_request path filter"


def test_diff_gate_diffs_the_pr_head_against_its_base_not_the_merge_commit():
    """The gate diffs ``git diff base.sha`` against the working tree, so the tree
    must be the PR head. The default ``refs/pull/N/merge`` checkout merges the
    CURRENT base branch into head; diffing that merge against the fork-point
    ``pull_request.base.sha`` spans every change main gained since the fork, so
    the gate measures unrelated in-surface code and can exhaust its budget
    (observed on PR #4184: main landed graph_validator + rls changes and the
    diff gate timed out on code the PR never touched)."""
    job = _job_block(_workflow_text(DIFF_WORKFLOW), "mutation-diff")

    assert "ref: ${{ github.event.pull_request.head.sha }}" in job


def test_diff_gate_surfaces_not_applicable_without_turning_it_red():
    """FAR-3201: exit 4 (nothing in the mutation surface) must stay GREEN but be surfaced.

    The merge queue's ``checks_pass`` requires every check to be ``success``
    (dogfood/pipeline-scripts/merge-queue.py), so a skipped/neutral conclusion
    would block every out-of-surface PR. The gate therefore maps the script's
    :data:`EXIT_NOT_APPLICABLE` (4) to a zero exit, while the script's
    ``::warning::`` annotation and the summary step's NOT-APPLICABLE headline
    carry the state. A regression that lets rc 4 fail the step (red) or that
    drops the rc capture would silently re-open the "green means measured"
    ambiguity this ticket exists to close.
    """
    text = _workflow_text(DIFF_WORKFLOW)
    job = _job_block(text, "mutation-diff")

    # The script's distinct not-applicable code and the workflow's explicit map.
    assert "EXIT_NOT_APPLICABLE = 4" in (REPO_ROOT / "scripts" / "run_diff_mutation.py").read_text(encoding="utf-8")
    assert "rc=$?" in job
    assert '[ "$rc" -eq 4 ]' in job
    # The rc-4 branch surfaces the state and exits 0 (green), not a failing code.
    assert "Disposition: NOT APPLICABLE (exit 4)" in job
    # The summary step must announce it as NOT a pass, not merely rename the field.
    assert "NOT APPLICABLE - this check measured nothing" in text


def test_weekly_job_runs_kill_rate_over_exactly_the_scored_modules():
    text = _workflow_text(WEEKLY_WORKFLOW)

    assert "--kill-rate" in text
    match = re.search(r'--modules\s+"(?P<modules>[^"]+)"', text)
    assert match, "--modules argument not found in the weekly workflow"
    assert tuple(module.strip() for module in match.group("modules").split(",")) == WEEKLY_MODULES


def test_every_scored_module_has_a_baseline_floor():
    """A scored module with no floor fails closed, so the two lists must agree."""
    payload = json.loads(BASELINE.read_text(encoding="utf-8"))
    floors = payload["kill_rate"]

    assert set(WEEKLY_MODULES) == set(floors)


def test_the_floors_are_just_under_their_measured_values():
    """A floor far below the measurement would let a module lose a lot before alerting.

    ``measured`` is the last full weekly run. When the suite improves, RAISE the
    floor and update ``measured`` here in the same change: the test fails both
    ways otherwise, which is the point - it is the ratchet's own ratchet.
    """
    floors = {module: entry["min_rate"] for module, entry in json.loads(BASELINE.read_text(encoding="utf-8"))["kill_rate"].items()}

    measured = {"farna.core.graph_validator": 0.796, "farna.db.rls": 0.685, "farna.core.runtime_config.key_bridge": 0.732, "farna.auth.jwt": 0.813, "farna.core.ssrf": 0.511, "farna.core.evidence_pack.verify": 0.799}
    for module, value in measured.items():
        effective = {"farna.core.runtime_config.key_bridge": 0.75}.get(module, value)
        assert floors[module] <= effective, f"{module}: floor {floors[module]} is above the measured {effective}"
        assert effective - floors[module] <= 0.05, f"{module}: floor {floors[module]} is more than 5 points below the measured {effective}"
        assert f"{effective}" in json.dumps(json.loads(BASELINE.read_text(encoding="utf-8"))["kill_rate"][module]["reason"])
