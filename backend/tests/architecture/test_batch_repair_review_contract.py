"""Architecture pins for independent repair review, restricted publication and revalidation (FAR-3475).

CI never executes ``.github/workflows/`` itself, so these static checks pin:

* the agent-facing repair dispatch (``batch-repair.yml``) keeps no write surface
  and the trusted publication workflow is separate, validates via the
  publication module, and never approves or merges;
* the independent review/revalidation workflow records the reviewer decision,
  calls the reusable full validation on the EXACT repaired head, and records
  the validation run bound to that head;
* merge-queue verifies repair evidence BEFORE authority transfer / protected
  promotion and fails closed when evidence is missing;
* the new modules stay stdlib-only and the review/publication modules expose no
  pr-merge or pr-approve surface.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
SCRIPTS = REPO_ROOT / ".github" / "scripts"
MERGE_QUEUE = WORKFLOWS / "merge-queue.yml"
BATCH_REPAIR = WORKFLOWS / "batch-repair.yml"
PUBLICATION = WORKFLOWS / "batch-repair-publication.yml"
REVIEW = WORKFLOWS / "batch-repair-review.yml"
PUBLICATION_SCRIPT = SCRIPTS / "batch_repair_publication.py"
REVIEW_SCRIPT = SCRIPTS / "batch_repair_review.py"
PROMOTION_SCRIPT = SCRIPTS / "batch_promotion.py"
STATE_SCRIPT = SCRIPTS / "batch_state.py"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _job_steps(workflow: dict[str, Any], job_id: str) -> list[dict[str, Any]]:
    job = workflow["jobs"][job_id]
    assert isinstance(job, dict)
    return _steps(job)


def _all_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(_steps(job))
    return steps


def _step_named(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    match = next((step for step in steps if step.get("name") == name), None)
    assert match is not None, f"missing step {name!r}"
    return match


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"missing step {name!r}")


def test_new_repair_modules_are_stdlib_only_and_expose_contract_symbols() -> None:
    for path in (PUBLICATION_SCRIPT, REVIEW_SCRIPT):
        source = path.read_text(encoding="utf-8")
        for forbidden_import in ("import requests", "import httpx", "import yaml", "import openai"):
            assert forbidden_import not in source
        assert "def main(" in source
    publication_source = PUBLICATION_SCRIPT.read_text(encoding="utf-8")
    for symbol in (
        "def validate_publication_request(",
        "def publish_repair(",
        "def apply_patch_commit(",
        "AGENT_AUTHORITY_KEYS",
        "FORBIDDEN_PATCH_PREFIXES",
        "batch_state.record_repair_publication(",
        "--force-with-lease=",
        "exact batch branch",
        "stale repair result",
    ):
        assert symbol in publication_source, f"batch_repair_publication.py is missing {symbol!r}"
    review_source = REVIEW_SCRIPT.read_text(encoding="utf-8")
    for symbol in (
        "def evaluate_reviewer_decision(",
        "def repair_evidence_problems(",
        "def repair_validation_problems(",
        "def landing_gate(",
        "def record_repair_review(",
        "def record_validation_run(",
        "source_authors",
        "repair_authors",
        "combined_diff_sha256",
        "self-approval refused",
        "missing repair proof",
        "missing independent reviewer decision",
        "missing full validation run bound to the repaired head",
    ):
        assert symbol in review_source, f"batch_repair_review.py is missing {symbol!r}"
    for path in (PUBLICATION_SCRIPT, REVIEW_SCRIPT):
        source = path.read_text(encoding="utf-8")
        for forbidden in ("gh pr merge", '"pr", "merge"', "--admin", "gh pr review --approve"):
            assert forbidden not in source, f"{path.name} carries forbidden surface {forbidden!r}"


def test_repair_publication_is_a_separate_trusted_workflow_never_merging_or_approving() -> None:
    workflow = _load(PUBLICATION)
    raw = PUBLICATION.read_text(encoding="utf-8")
    permissions = workflow.get("permissions") or {}
    assert permissions.get("contents") == "write"
    assert "pull-requests" not in permissions
    assert "statuses" not in permissions
    assert "issues" not in permissions
    for forbidden in ("gh pr merge", "gh pr review --approve", "--admin", "git push", "git commit", "git apply"):
        assert forbidden not in raw, f"batch-repair-publication.yml must delegate git operations to the module, found {forbidden!r}"
    assert ".github/scripts/batch_repair_publication.py publish" in raw
    steps = _all_steps(workflow)
    fetch = _step_named(steps, "Fetch the durable batch manifest")
    assert "batch_state.py fetch" in str(fetch.get("run") or "")
    publish = _step_named(steps, "Validate and publish the restricted patch as one fix commit")
    publish_run = str(publish.get("run") or "")
    for fragment in (
        "--state /tmp/batch_state.json",
        "--ref-file /tmp/batch_state.ref",
        "--batch-id",
        "--result",
        "--composition-fingerprint",
        "--candidate-sha",
        "--github-output",
    ):
        assert fragment in publish_run, f"publication step is missing {fragment!r}"
    upload = _step_named(steps, "Upload publication result for independent review and revalidation")
    assert (upload.get("with") or {}).get("name") == "repair-publication-result"
    assert "actions/upload-artifact@" in str(upload.get("uses") or "")
    revisits = yaml.safe_load(BATCH_REPAIR.read_text(encoding="utf-8"))
    assert str((revisits.get("permissions") or {}).get("contents", "read")) == "read"
    repair_raw = BATCH_REPAIR.read_text(encoding="utf-8")
    for forbidden in ("gh pr merge", "git push", "git commit", "--admin", "gh pr review --approve", "batch_repair_publication.py"):
        assert forbidden not in repair_raw, f"agent-facing batch-repair.yml gained forbidden surface {forbidden!r}"


def test_review_and_revalidation_workflow_records_review_then_validates_exact_repaired_head() -> None:
    workflow = _load(REVIEW)
    raw = REVIEW.read_text(encoding="utf-8")
    jobs = workflow["jobs"]
    assert {"review", "validate", "record-validation"} <= set(jobs)
    for forbidden in ("gh pr merge", "gh pr review --approve", "--admin"):
        assert forbidden not in raw, f"batch-repair-review.yml carries forbidden surface {forbidden!r}"
    review_steps = _job_steps(workflow, "review")
    record_review = _step_named(review_steps, "Verify and record the independent reviewer decision")
    record_run = str(record_review.get("run") or "")
    assert ".github/scripts/batch_repair_review.py record-review" in record_run
    for fragment in ("--repo", "--reviewer", "--decision", "--reviewed-combined-diff-sha256", "--batch-id"):
        assert fragment in record_run, f"review step is missing {fragment!r}"
    assert "REVIEWER" in (record_review.get("env") or {})
    assert "DECISION" in (record_review.get("env") or {})
    validate_job = jobs["validate"]
    assert validate_job.get("needs") == "review"
    assert validate_job.get("uses") == "./.github/workflows/merge-validate.yml"
    with_block = validate_job.get("with") or {}
    assert with_block.get("ref") == "${{ needs.review.outputs.repaired_head }}"
    assert with_block.get("base_ref") == "main"
    assert with_block.get("full") is True
    assert "secrets" in validate_job
    record_validation_steps = _job_steps(workflow, "record-validation")
    record_validation = _step_named(record_validation_steps, "Record the validation run bound to the repaired head")
    validation_run = str(record_validation.get("run") or "")
    assert ".github/scripts/batch_repair_review.py record-validation" in validation_run
    for fragment in ("--head-sha", "--repair-commit", "--composition-fingerprint", "--run-id", "--run-url", "--outcome", "--failed-jobs"):
        assert fragment in validation_run, f"record-validation step is missing {fragment!r}"
    env = record_validation.get("env") or {}
    assert env.get("REPAIRED_HEAD") == "${{ needs.review.outputs.repaired_head }}"
    assert env.get("REPAIR_COMMIT") == "${{ needs.review.outputs.repair_commit }}"
    assert env.get("COMPOSITION") == "${{ needs.review.outputs.composition_fingerprint }}"
    assert env.get("VALIDATE_RESULT") == "${{ needs.validate.result }}"
    assert jobs["record-validation"].get("needs") == ["review", "validate"]
    assert "always()" in str(jobs["record-validation"].get("if") or "")
    # The publication workflow triggers this review/revalidation workflow.
    on = workflow.get("on") or workflow.get(True) or {}
    workflow_run = on.get("workflow_run") or {}
    assert "Merge train: batch repair publication" in (workflow_run.get("workflows") or [])
    assert "completed" in (workflow_run.get("types") or [])
    # A failed validation is revalidated on the same repaired head by
    # dispatching this workflow with the exact repaired-head evidence.
    dispatch_inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    for name in ("batch_id", "repaired_head", "repair_commit", "composition_fingerprint", "reviewer", "reviewer_decision"):
        assert name in dispatch_inputs, f"batch-repair-review.yml cannot revalidate without dispatch input {name!r}"


def test_merge_queue_verifies_repair_evidence_before_transfer_and_promotion() -> None:
    queue = _load(MERGE_QUEUE)
    merge_steps = _job_steps(queue, "merge")
    evidence_index = _step_index(merge_steps, "Verify repair evidence before landing")
    transfer_index = _step_index(merge_steps, "Record authority transfer for the validated batch")
    promote_index = _step_index(merge_steps, "Promote the validated batch via protected batch promotion")
    assert evidence_index < transfer_index < promote_index
    evidence = merge_steps[evidence_index]
    assert evidence.get("id") == "repair_evidence"
    run = str(evidence.get("run") or "")
    assert ".github/scripts/batch_repair_review.py gate" in run
    for fragment in (
        "--state /tmp/batch_state.json",
        "--ref-file /tmp/batch_state.ref",
        "--state-branch merge-train-state",
        '--batch-id "$MERGE_BATCH_ID"',
        '--repo "${{ github.repository }}"',
        "--github-output",
    ):
        assert fragment in run, f"repair evidence step is missing {fragment!r}"
    evidence_if = str(evidence.get("if") or "")
    for token in ("needs.build.result == 'success'", "needs.validate.result == 'success'", "steps.tree_gate.outputs.equal == 'true'"):
        assert token in evidence_if
    for step_name in ("Record authority transfer for the validated batch", "Promote the validated batch via protected batch promotion"):
        condition = str(_step_named(merge_steps, step_name).get("if") or "")
        assert "steps.repair_evidence.outputs.repair_evidence != 'missing'" in condition


def test_durable_state_and_promotion_carry_repair_evidence_contract() -> None:
    state_source = STATE_SCRIPT.read_text(encoding="utf-8")
    for fragment in (
        "REPAIR_PROOF_KEYS",
        "REVIEWER_DECISION_KEYS",
        "REPAIR_VALIDATION_KEYS",
        "def record_repair_publication(",
        "def record_reviewer_decision(",
        "def record_repair_validation(",
        "repair_proof",
        "reviewer_decision",
        "repair_validation",
        "self-approval refused",
        "every original source PR requirement",
    ):
        assert fragment in state_source, f"batch_state.py is missing {fragment!r}"
    promotion_source = PROMOTION_SCRIPT.read_text(encoding="utf-8")
    assert "repair_review.repair_evidence_problems(" in promotion_source
    assert "repair evidence gate failed" in promotion_source
    assert "expected_batch_head=batch_head" in promotion_source
    assert "source_authors=source_authors" in promotion_source
    assert "repair_authors=repair_authors" in promotion_source
