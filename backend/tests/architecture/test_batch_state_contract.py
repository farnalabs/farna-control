"""Architecture pins for the durable merge-train batch manifest (FAR-3470).

CI never executes ``.github/workflows/`` itself, so these static checks pin the
wiring that makes source reservation real:

* eligibility and admission both receive the durable state and exclude
  reserved / landed-revision / batch-artefact PRs through the same module;
* admission reconciles under the workflow lock, then reserves the admitted
  sources BEFORE build/validation can run;
* the build records the composed batch head and validation start, and the merge
  job records the landing commit or a confirmed abort;
* the durable state lives on a dedicated single-writer branch updated with a
  lease (the workflow-level ``merge-queue`` concurrency lock remains the only
  train serialisation).

The executable behaviour of the state machine itself lives in
``backend/tests/unit/scripts/test_batch_state.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"
BATCH_STATE = REPO_ROOT / ".github" / "scripts" / "batch_state.py"
ADMIT = REPO_ROOT / ".github" / "scripts" / "merge_train_admit.py"
ELIGIBILITY = REPO_ROOT / ".github" / "scripts" / "merge_train_eligibility.py"


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _job_steps(name: str) -> list[dict[str, Any]]:
    job = _workflow().get("jobs", {}).get(name)
    assert isinstance(job, dict), f"merge-queue.yml has no {name!r} job"
    steps = job.get("steps") or []
    return [step for step in steps if isinstance(step, dict)]


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def _step_named(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return steps[_step_index(steps, name)]


def test_eligibility_reads_and_excludes_from_durable_batch_state() -> None:
    steps = _job_steps("eligibility-gate")
    fetch = _step_named(steps, "Fetch the durable batch state")
    assert "batch_state.py fetch" in str(fetch.get("run") or "")
    check = _step_named(steps, "Decide whether any open PR is eligible for the merge train")
    env = check.get("env") or {}
    assert env.get("BATCH_STATE_PATH") == "/tmp/batch_state.json"
    assert _step_index(steps, "Fetch the durable batch state") < _step_index(steps, "Decide whether any open PR is eligible for the merge train")
    source = ELIGIBILITY.read_text(encoding="utf-8")
    assert "BATCH_STATE_PATH" in source
    assert "batch_state.exclusion_reason" in source or "module.exclusion_reason" in source
    assert "eligible_pr_numbers(prs, state=state)" in source
    assert "has_unresolved_batches(state)" in source


def test_admit_reconciles_then_excludes_then_reserves_before_build() -> None:
    workflow = _workflow()
    batch_id = workflow.get("env", {}).get("MERGE_BATCH_ID")
    assert batch_id == "merge-train-${{ github.run_id }}"
    assert "run_attempt" not in str(batch_id)
    on_block = workflow.get("on") if isinstance(workflow.get("on"), dict) else workflow.get(True)
    dispatch_inputs = ((on_block or {}).get("workflow_dispatch") or {}).get("inputs") or {}
    assert "abort_batch_id" in dispatch_inputs
    admit_job = workflow["jobs"]["admit"]
    assert "contents" in (admit_job.get("permissions") or {})
    assert (admit_job.get("permissions") or {}).get("contents") == "write"
    steps = _job_steps("admit")
    checkout = _step_named(steps, "Checkout repository")
    assert (checkout.get("with") or {}).get("fetch-depth") == 0
    abort_index = _step_index(steps, "Confirm-abort an operator-nominated batch")
    abort_step = _step_named(steps, "Confirm-abort an operator-nominated batch")
    abort_condition = str(abort_step.get("if") or "")
    assert "workflow_dispatch" in abort_condition
    assert "abort_batch_id" in abort_condition
    assert "batch_state.py abort" in str(abort_step.get("run") or "")
    assert "--confirmed" in str(abort_step.get("run") or "")
    reconcile_index = _step_index(steps, "Reconcile the durable batch state before admitting")
    surface_index = _step_index(steps, "Surface uncertain batch reservations and the recovery path")
    admit_index = _step_index(steps, "Admit a batch of PRs onto the train manifest")
    reserve_index = _step_index(steps, "Reserve admitted sources in the durable batch manifest")
    assert abort_index < reconcile_index < surface_index < admit_index < reserve_index
    reconcile_run = str(steps[reconcile_index].get("run") or "")
    assert "batch_state.py reconcile" in reconcile_run
    assert "--main-ref origin/main" in reconcile_run
    assert '--live-batch "$MERGE_BATCH_ID"' in reconcile_run
    assert '--github-output "$GITHUB_OUTPUT"' in reconcile_run
    surface = steps[surface_index]
    assert (surface.get("env") or {}).get("UNCERTAIN_BATCHES") == "${{ steps.batch_state.outputs.uncertain_batches }}"
    surface_run = str(surface.get("run") or "")
    assert "::warning::" in surface_run
    assert "GITHUB_STEP_SUMMARY" in surface_run
    assert "abort_batch_id" in surface_run
    admit_env = steps[admit_index].get("env") or {}
    assert admit_env.get("BATCH_STATE_PATH") == "/tmp/batch_state.json"
    reserve_run = str(steps[reserve_index].get("run") or "")
    assert "batch_state.py reserve" in reserve_run
    assert "--manifest /tmp/train_manifest.json" in reserve_run
    assert "--branch merge-train-state" in reserve_run
    build_job = workflow["jobs"]["build"]
    assert "admit" in (build_job.get("needs") or [])
    source = ADMIT.read_text(encoding="utf-8")
    assert "batch_state.load_manifest(args.state)" in source
    assert "batch_state.exclusion_reason(" in source
    assert "BATCH_STATE_PATH" in source


def test_build_and_merge_record_the_durable_batch_lifecycle() -> None:
    build_steps = _job_steps("build")
    push_index = _step_index(build_steps, "Push the train branch")
    record_build_index = _step_index(build_steps, "Record the composed batch in the durable batch manifest")
    assert push_index < record_build_index
    record_run = str(build_steps[record_build_index].get("run") or "")
    assert "batch_state.py record-build" in record_run
    assert "--train-state /tmp/train_state.json" in record_run

    merge_steps = _job_steps("merge")
    outcome = _step_named(merge_steps, "Record the durable batch outcome")
    outcome_env = outcome.get("env") or {}
    assert outcome_env.get("GHMERGE_OUTCOME") == "${{ steps.ghmerge.outcome }}"
    outcome_run = str(outcome.get("run") or "")
    assert "batch_state.py record-landing" in outcome_run
    assert "batch_state.py abort" in outcome_run
    assert "--confirmed" in outcome_run
    assert "--merged-prs" in outcome_run
    # Any observed merged PRs are recorded (full or partial landing) even when
    # the tree verification did not certify them; the confirmed abort is gated
    # on ghmerge having succeeded/skipped (it can never run when ghmerge failed
    # after a partial merge, which leaves the batch active for reconciliation).
    assert 'if [ -n "$MERGED_PRS" ]' in outcome_run
    assert 'elif [ "$GHMERGE_OUTCOME" = "success" ] || [ "$GHMERGE_OUTCOME" = "skipped" ]' in outcome_run
    assert outcome_run.index("record-landing") < outcome_run.index("batch_state.py abort")
    assert outcome_run.count("batch_state.py abort") == 1
    assert outcome_run.index('elif [ "$GHMERGE_OUTCOME"') < outcome_run.index("batch_state.py abort")
    assert "leaving durable batch" in outcome_run
    assert outcome_run.index("leaving durable batch") > outcome_run.index("batch_state.py abort")
    condition = str(outcome.get("if") or "")
    assert "always()" in condition


def test_batch_state_module_is_stdlib_only_and_bounds_sources() -> None:
    source = BATCH_STATE.read_text(encoding="utf-8")
    assert "MAX_SOURCES = 8" in source
    assert "SCHEMA_VERSION = 1" in source
    assert "MAX_RETAINED_TERMINAL_BATCHES" in source
    assert "patch-id" in source
    assert "def _squash_landings_by_pr" not in source
    for forbidden in ("import requests", "import httpx", "import yaml", "import openai"):
        assert forbidden not in source
    # The exclusion predicate and reconciliation are independently testable
    # module functions (not shell logic).
    for symbol in ("def reserve_sources(", "def reconcile_state(", "def exclusion_reason(", "def record_landing(", "def abort_batch("):
        assert symbol in source
    # Only the wired CLI surface remains (no speculative CLI commands). The
    # FAR-3474/3475/3476 repair and isolation features extend the state model
    # with wired helpers called by the repair and isolation scripts; the legacy
    # speculative CLI commands remain absent.
    for removed in (
        "record-approval",
        "record-repair",
        "register-artefact",
        "abandon-artefact",
        "mark-parked",
    ):
        assert removed not in source
    for wired in ("def _cmd_fetch", "def _cmd_reconcile", "def _cmd_reserve", "def _cmd_record_build", "def _cmd_record_landing", "def _cmd_abort"):
        assert wired in source
    for wired_helper in (
        "def record_approval(",
        "def register_artefact(",
        "def abandon_artefact(",
        "def record_authority_transfer(",
        "def record_late_events(",
        "def record_repair(",
        "def record_repair_publication(",
        "def record_reviewer_decision(",
        "def record_repair_validation(",
        "def record_batch_isolation(",
        "def mark_parked(",
    ):
        assert wired_helper in source
    scripts = REPO_ROOT / ".github" / "scripts"
    batch_pr_source = (scripts / "batch_pr.py").read_text(encoding="utf-8")
    promotion_source = (scripts / "batch_promotion.py").read_text(encoding="utf-8")
    assert "batch_state.register_artefact(" in batch_pr_source
    assert "batch_state.abandon_artefact(" in batch_pr_source
    assert "batch_state.record_approval(" in promotion_source
    assert "batch_state.record_authority_transfer(" in promotion_source
    assert "batch_state.record_late_events(" in promotion_source


def test_admit_evaluate_accepts_durable_batch_state() -> None:
    tree = ast.parse(ADMIT.read_text(encoding="utf-8"))
    evaluate_def = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "evaluate")
    arg_names = [argument.arg for argument in [*evaluate_def.args.args, *evaluate_def.args.kwonlyargs]]
    assert "state" in arg_names
    assert "exclusion_reason" in ADMIT.read_text(encoding="utf-8")
