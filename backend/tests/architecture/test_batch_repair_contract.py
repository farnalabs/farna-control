"""Architecture pins for bounded batch repair dispatch (FAR-3474).

The repair decision module is unit-tested in
``backend/tests/unit/scripts/test_batch_repair.py``. These static checks pin the
workflow wiring so a future edit cannot bypass the strict allow/deny gate,
dispatch without a recorded one-cycle marker, give the repair path merge/push
privileges, or stop forwarding the structured diagnostic context.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BATCH_REPAIR_YML = WORKFLOWS / "batch-repair.yml"
MERGE_DIAGNOSE_YML = WORKFLOWS / "merge-diagnose.yml"
MERGE_QUEUE_YML = WORKFLOWS / "merge-queue.yml"
SCRIPT = REPO_ROOT / ".github" / "scripts" / "batch_repair.py"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} did not parse to a mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _all_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(_steps(job))
    return steps


def test_batch_repair_script_is_stdlib_only_and_encodes_forbidden_contract() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    for forbidden_import in ("import requests", "import httpx", "import yaml", "import openai"):
        assert forbidden_import not in source
    for symbol in (
        "def decide(",
        "def build_dispatch_payload(",
        "def review_repair_output(",
        "def format_repair_marker(",
        "def parse_repair_markers(",
        'REPAIR_OUTPUT_MODE = "patch-only"',
        "merge-train-repair-dispatched:",
    ):
        assert symbol in source
    for forbidden_action in (
        "push",
        "commit",
        "approve",
        "merge",
        "weaken_gates",
        "disable_tests",
        "lower_coverage_thresholds",
        "remove_intended_functionality",
        "change_queue_enforcement",
    ):
        assert f'"{forbidden_action}"' in source


def test_merge_queue_forwards_structured_repair_context_to_diagnostics() -> None:
    queue = _load(MERGE_QUEUE_YML)
    step = next((candidate for candidate in _all_steps(queue) if candidate.get("name") == "Request bounded diagnostic reproduction of failing tests"), None)
    assert step is not None, "merge-queue.yml: bounded diagnostic reproduction step is missing"
    run = str(step.get("run") or "")
    violations: list[str] = []
    for fragment in (
        "-f batch_id=",
        "-f batch_prs=",
        "-f base_sha=",
        "-f composition_fingerprint=",
        "-f validation_result=",
        "-f triage_reliable=",
        "-f triage_conclusive=",
        "-f triage_reason=",
        "-f failed_jobs=",
        "-f triage_failing_files=",
        "-f source_run_url=",
    ):
        if fragment not in run:
            violations.append(f"  merge-queue.yml diagnostic step lost {fragment!r}")
    env = step.get("env") or {}
    for key in ("FINGERPRINT_INPUTS", "BATCH_ID", "SOURCE_RUN_URL", "VALIDATE_RESULT"):
        if key not in env:
            violations.append(f"  merge-queue.yml diagnostic step lost env {key!r}")
    assert not violations, "merge-queue.yml no longer forwards the bounded repair diagnostic context:\n" + "\n".join(violations)


def test_merge_diagnose_preserves_context_and_stays_read_only() -> None:
    diagnose = _load(MERGE_DIAGNOSE_YML)
    on = diagnose.get("on") or diagnose.get(True) or {}
    dispatch_inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    expected_inputs = (
        "batch_id",
        "batch_prs",
        "base_sha",
        "composition_fingerprint",
        "validation_result",
        "triage_reliable",
        "triage_conclusive",
        "triage_reason",
        "failed_jobs",
        "triage_failing_files",
        "source_run_url",
        "revalidation_blocked",
    )
    violations: list[str] = []
    for name in expected_inputs:
        if name not in dispatch_inputs:
            violations.append(f"  merge-diagnose.yml: missing repair-context input {name!r}")
    raw = MERGE_DIAGNOSE_YML.read_text(encoding="utf-8")
    if '"repair_context"' not in raw:
        violations.append("  merge-diagnose.yml: diagnostic subset does not record repair_context")
    if "composition_fingerprint" not in raw:
        violations.append("  merge-diagnose.yml: diagnostic subset does not bind the composition fingerprint")
    if (diagnose.get("permissions") or {}) != {"contents": "read"}:
        violations.append("  merge-diagnose.yml: must stay contents: read only")
    for forbidden in ("contents: write", "pull-requests: write", "issues: write", "gh pr merge", "gh pr comment"):
        if forbidden in raw:
            violations.append(f"  merge-diagnose.yml: gained a write surface {forbidden!r}")
    assert not violations, "merge-diagnose.yml no longer carries the bounded repair context:\n" + "\n".join(violations)


def test_batch_repair_workflow_is_bounded_fail_closed_and_patch_only() -> None:
    workflow = _load(BATCH_REPAIR_YML)
    violations: list[str] = []
    on = workflow.get("on") or workflow.get(True) or {}
    trigger = on.get("workflow_run")
    if not isinstance(trigger, dict):
        violations.append("  batch-repair.yml: must be driven by workflow_run on the diagnostic workflow")
    else:
        workflows = trigger.get("workflows") or []
        if "Merge train: diagnose" not in workflows:
            violations.append(f"  batch-repair.yml: workflow_run workflows must include 'Merge train: diagnose', got {workflows!r}")
        if "completed" not in (trigger.get("types") or []):
            violations.append("  batch-repair.yml: workflow_run must fire on completed")
    perms = workflow.get("permissions") or {}
    if str(perms.get("contents", "read")) != "read":
        violations.append("  batch-repair.yml: repair dispatch must not have contents: write (the agent/workflow cannot push)")
    if "statuses" in perms:
        violations.append("  batch-repair.yml: repair dispatch must not write commit statuses")
    raw = BATCH_REPAIR_YML.read_text(encoding="utf-8")
    for forbidden in ("gh pr merge", "git push", "git commit", "--admin", "gh pr review --approve"):
        if forbidden in raw:
            violations.append(f"  batch-repair.yml: carries forbidden write/merge surface {forbidden!r}")
    if "bash scripts/dispatch_with_retry.sh" not in raw:
        violations.append("  batch-repair.yml: dispatch must use the shared scripts/dispatch_with_retry.sh policy")
    steps = _all_steps(workflow)
    decide = next((step for step in steps if step.get("id") == "decide"), None)
    if decide is None:
        violations.append("  batch-repair.yml: no decide step")
    else:
        decide_run = str(decide.get("run") or "")
        for fragment in (
            ".github/scripts/batch_repair.py decide",
            "--batch-state",
            "--comments",
            "--current-main-sha",
            "--out /tmp/repair_decision.json",
        ):
            if fragment not in decide_run:
                violations.append(f"  batch-repair.yml/decide: missing {fragment!r}")
    dispatch = next((step for step in steps if step.get("name") == "Record the one-cycle marker and dispatch the bounded repair agent"), None)
    if dispatch is None:
        violations.append("  batch-repair.yml: no marker-and-dispatch step")
    else:
        if str(dispatch.get("if") or "") != "steps.decide.outputs.allow == 'true'":
            violations.append("  batch-repair.yml: dispatch is not gated on the strict allow verdict")
        dispatch_run = str(dispatch.get("run") or "")
        marker_index = dispatch_run.find("gh pr comment")
        dispatch_index = dispatch_run.find("scripts/dispatch_with_retry.sh")
        if marker_index < 0:
            violations.append("  batch-repair.yml: dispatch does not record the durable one-cycle marker")
        if dispatch_index < 0:
            violations.append("  batch-repair.yml: dispatch does not call the shared webhook script")
        if marker_index >= 0 and dispatch_index >= 0 and marker_index > dispatch_index:
            violations.append("  batch-repair.yml: dispatch occurs before the one-cycle marker is recorded")
        if "refusing to dispatch (fail closed)" not in dispatch_run:
            violations.append("  batch-repair.yml: missing marker post must refuse dispatch (fail closed)")
        if ".payload" not in dispatch_run:
            violations.append("  batch-repair.yml: dispatch does not send the patch-only payload built by batch_repair.py")
    summary = next((step for step in steps if step.get("name") == "Record the repair decision and failure reason"), None)
    if summary is None:
        violations.append("  batch-repair.yml: repair decision/failure reason summary step is missing")
    else:
        summary_run = str(summary.get("run") or "")
        if "failureReason" not in summary_run or "GITHUB_STEP_SUMMARY" not in summary_run:
            violations.append("  batch-repair.yml: failure reason is not recorded in the step summary")
    assert not violations, "batch-repair.yml lost its bounded fail-closed patch-only contract:\n" + "\n".join(violations)
