"""Architecture pins for bounded targeted failure isolation and healthy recomposition (FAR-3476).

CI never executes ``.github/workflows/`` itself, so these static checks pin:

* ``batch_isolation.py`` is standard-library only, provides the budget hook
  contract (including an optional rolling cost-ledger adapter that is absent
  when the separate cost module is not present), and records its partition
  through the durable ``batch_state`` manifest (no duplicate state store);
* the durable selector treats partitioned/isolated batches as terminal for
  landing and excludes parked revisions at the same head SHA only;
* merge-queue requests bounded isolation only after the repeat failure
  (``halved``) and passes the exact batch/base/head/fingerprint/evidence;
* the isolation workflow runs targeted tests through the bounded runner,
  records the partition before cleanup, never merges/approves/writes statuses,
  and keeps the single git-credential mechanism.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SCRIPTS = REPO_ROOT / ".github" / "scripts"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
ISOLATION_WORKFLOW = WORKFLOWS / "batch-isolation.yml"
ISOLATION_SCRIPT = SCRIPTS / "batch_isolation.py"
RUNNER_SCRIPT = SCRIPTS / "batch_isolation_runner.py"
STATE_SCRIPT = SCRIPTS / "batch_state.py"
BATCH_PR_SCRIPT = SCRIPTS / "batch_pr.py"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _merge_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return _steps(workflow["jobs"]["merge"])


def _step_named(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}, found {len(matches)}"
    return matches[0]


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"missing step {name!r}")


def test_isolation_module_is_stdlib_only_and_owns_budget_contract() -> None:
    source = ISOLATION_SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("import requests", "import httpx", "import yaml", "import openai", "import anthropic"):
        assert forbidden not in source
    for symbol in (
        "class IsolationBudget:",
        "class BudgetExhaustedError(",
        "def call_budget_hook(",
        "def make_rolling_cost_ledger_hook(",
        "def validate_failing_evidence(",
        "def build_targeted_test_plan(",
        "def split_halves(",
        "def run_isolation(",
        "def isolation_record(",
        "def record_isolation(",
        "batch_state.record_batch_isolation(",
        "OUTCOME_INDETERMINATE",
        "CLASSIFICATION_INTERACTION",
        "CLASSIFICATION_BUDGET_EXHAUSTED",
    ):
        assert symbol in source, f"batch_isolation.py is missing {symbol!r}"
    assert "import merge_cost_ledger" not in source
    assert "from merge_cost_ledger" not in source
    for forbidden_surface in ("gh pr merge", '"pr", "merge"', "--admin", "gh pr review --approve", "gh pr comment"):
        assert forbidden_surface not in source


def test_targeted_plan_is_bounded_and_runs_only_failing_files() -> None:
    source = ISOLATION_SCRIPT.read_text(encoding="utf-8")
    assert "MAX_FAILING_FILES = 20" in source
    assert '"full_suite": False' in source
    assert '"--maxfail=20"' in source
    assert '"--bail=20"' in source
    for fragment in ("failing_files", "failing_tests", "backend/tests/", "frontend/"):
        assert fragment in source


def test_runner_composes_subsets_without_push_commit_or_merge_surface() -> None:
    source = RUNNER_SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("import requests", "import httpx", "import openai", "gh pr merge", "--admin", "git push", "git commit"):
        assert forbidden not in source
    for symbol in (
        "def execute_request(",
        "def _compose_subset(",
        "cherry-pick",
        "--no-commit",
        "worktree",
        "targeted",
        '"outcome"',
        "indeterminate",
    ):
        assert symbol in source, f"batch_isolation_runner.py is missing {symbol!r}"


def test_durable_state_owns_isolation_partition_and_parked_exclusion() -> None:
    source = STATE_SCRIPT.read_text(encoding="utf-8")
    for fragment in (
        'BATCH_PARTITIONED = "partitioned"',
        "def _validate_isolation(",
        "def record_batch_isolation(",
        "def parked_revision_reason(",
        "ISOLATION_KEYS",
        "a partitioned batch must not carry a landing_commit",
        "unresolved parked revision is never re-admitted unchanged",
    ):
        assert fragment in source, f"batch_state.py is missing {fragment!r}"
    assert "was partitioned by failure isolation" in source
    batch_pr = BATCH_PR_SCRIPT.read_text(encoding="utf-8")
    assert "batch_state.BATCH_PARTITIONED" in batch_pr
    assert "isolation_terminal" in batch_pr


def test_merge_queue_requests_isolation_only_after_repeat_repair_failure() -> None:
    workflow = _load(MERGE_QUEUE)
    steps = _merge_steps(workflow)
    triage_index = _step_index(steps, "Triage build/validation failure")
    isolation_index = _step_index(steps, "Request bounded failure isolation after repair did not succeed")
    assert triage_index < isolation_index
    step = _step_named(steps, "Request bounded failure isolation after repair did not succeed")
    condition = str(step.get("if") or "")
    assert "steps.triage_failure.outputs.halved == 'true'" in condition
    assert "needs.validate.result == 'failure'" in condition
    assert "needs.build.outputs.revalidation_blocked != 'true'" in condition
    run = str(step.get("run") or "")
    for fragment in (
        "gh workflow run batch-isolation.yml",
        '-f batch_id="$BATCH_ID"',
        '-f branch_ref="$TRAIN_BRANCH"',
        '-f base_sha="$BASE_SHA"',
        '-f batch_head="$BATCH_HEAD"',
        '-f composition_fingerprint="$FINGERPRINT_INPUTS"',
        '-f failing_tests="$FILES"',
        '-f max_split_runs="$MAX_SPLIT_RUNS"',
    ):
        assert fragment in run, f"merge-queue isolation request is missing {fragment!r}"


def test_isolation_workflow_is_bounded_records_before_cleanup_and_never_merges() -> None:
    workflow = _load(ISOLATION_WORKFLOW)
    raw = ISOLATION_WORKFLOW.read_text(encoding="utf-8")
    on = workflow.get("on") or workflow.get(True) or {}
    inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    for name in (
        "batch_id",
        "branch_ref",
        "base_sha",
        "batch_head",
        "composition_fingerprint",
        "failing_tests",
        "max_split_runs",
    ):
        assert name in inputs, f"batch-isolation.yml missing input {name!r}"
    for forbidden in (
        "gh pr merge",
        "gh pr review --approve",
        "--admin",
        "statuses/",
        "merge-gate/verified",
        "gh pr comment",
    ):
        assert forbidden not in raw, f"batch-isolation.yml carries forbidden surface {forbidden!r}"
    job = workflow["jobs"]["isolate"]
    steps = _steps(job)
    validate_index = _step_index(steps, "Validate the bounded failing-test evidence")
    resolve_index = _step_index(steps, "Resolve the frozen failed batch and its pinned source revisions")
    run_index = _step_index(steps, "Run bounded targeted split isolation")
    record_index = _step_index(steps, "Record the isolation partition in the durable batch manifest")
    cleanup_index = _step_index(steps, "Clean up the original temporary batch PR and branch")
    assert validate_index < resolve_index < run_index < record_index < cleanup_index
    run = str(steps[run_index].get("run") or "")
    for fragment in (
        ".github/scripts/batch_isolation.py run",
        '--runner-cmd "python3 .github/scripts/batch_isolation_runner.py"',
        "--max-split-runs",
        "--out /tmp/isolation_result.json",
    ):
        assert fragment in run, f"isolation run step is missing {fragment!r}"
    resolve = str(steps[resolve_index].get("run") or "")
    assert "module.included_sources(batch)" in resolve
    assert 'for source in batch["sources"]:' not in resolve
    assert "has no included sources to isolate" in resolve
    record = str(steps[record_index].get("run") or "")
    for fragment in (
        ".github/scripts/batch_isolation.py record",
        "--state /tmp/batch_state.json",
        "--ref-file /tmp/batch_state.ref",
        '--batch-id "$BATCH_ID"',
        "--result /tmp/isolation_result.json",
    ):
        assert fragment in record, f"isolation record step is missing {fragment!r}"
    assert (steps[record_index].get("env") or {}).get("BATCH_ID") == "${{ inputs.batch_id }}"
    cleanup = str(steps[cleanup_index].get("run") or "")
    assert ".github/scripts/batch_pr.py cleanup" in cleanup
    assert '--batch-id "$BATCH_ID"' in cleanup
    assert (steps[cleanup_index].get("env") or {}).get("BATCH_ID") == "${{ inputs.batch_id }}"
    assert "${{ inputs.batch_id }}" not in record
    assert "${{ inputs.batch_id }}" not in cleanup
    env = workflow.get("env") or {}
    assert str(env.get("GIT_CONFIG_COUNT")) == "1"
    assert "insteadOf" in str(env.get("GIT_CONFIG_KEY_0") or "")
    for forbid_extra in ("http.https://github.com/.extraheader", "extraheader"):
        assert forbid_extra not in raw


def _isolation_resolver_code() -> str:
    workflow = _load(ISOLATION_WORKFLOW)
    steps = _steps(workflow["jobs"]["isolate"])
    resolve = str(_step_named(steps, "Resolve the frozen failed batch and its pinned source revisions").get("run") or "")
    match = re.search(r"RESOLVED=\$\(python3 - <<'PY'\n(?P<code>.*?)\n\s*PY\n\)", resolve, re.DOTALL)
    assert match is not None, "could not extract the isolation resolver Python block"
    return textwrap.dedent(match.group("code"))


def _isolation_resolver_manifest(*, excluded_squash: str | None = None, include_squash: bool = True) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": 1,
        "batches": {
            "batch-1": {
                "batch_id": "batch-1",
                "status": "active",
                "base_sha": "b" * 40,
                "sources": [
                    {
                        "number": 101,
                        "head_sha": "1" * 40,
                        "squash_commit": "c" * 40 if include_squash else None,
                        "state": "validating",
                    },
                    {
                        "number": 102,
                        "head_sha": "2" * 40,
                        "squash_commit": "d" * 40,
                        "state": "validating",
                    },
                    {
                        "number": 103,
                        "head_sha": "3" * 40,
                        "squash_commit": excluded_squash,
                        "state": "released",
                    },
                ],
                "batch_head": "9" * 40,
                "validation_attempts": [{"attempt_key": "run-1-attempt-1", "head_sha": "9" * 40, "outcome": "started"}],
                "approval": None,
                "landing_commit": None,
                "reason": "",
                "created_revision": 1,
            }
        },
        "artefacts": {},
    }


def test_isolation_workflow_resolver_skips_released_excluded_source_and_requires_included_squash(tmp_path: Path) -> None:
    code = _isolation_resolver_code()
    state_path = tmp_path / "batch_state.json"
    out_path = tmp_path / "isolation_sources.json"
    state_path.write_text(json.dumps(_isolation_resolver_manifest()), encoding="utf-8")
    prepared = code.replace('"/tmp/batch_state.json"', json.dumps(str(state_path))).replace('"/tmp/isolation_sources.json"', json.dumps(str(out_path)))
    env = {**os.environ, "BATCH_ID": "batch-1", "BASE_SHA": "", "BATCH_HEAD": "", "BRANCH_REF": ""}
    proc = subprocess.run(  # noqa: S603 - fixed interpreter argv against the checked-in resolver block
        [sys.executable, "-c", prepared],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "skip=false" in proc.stdout
    resolved = json.loads(out_path.read_text(encoding="utf-8"))
    assert [source["number"] for source in resolved] == [101, 102]

    missing_squash = _isolation_resolver_manifest(include_squash=False)
    state_path.write_text(json.dumps(missing_squash), encoding="utf-8")
    out_path.unlink()
    failed = subprocess.run(  # noqa: S603 - fixed interpreter argv against the checked-in resolver block
        [sys.executable, "-c", prepared],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert failed.returncode == 1
    assert "source PR #101 has no recorded squash commit; refusing isolation" in failed.stderr
    assert not out_path.exists()
