"""Architecture pins for the rolling merge-queue cost ledger (FAR-3478).

CI never executes ``.github/workflows/`` itself, so these static checks pin the
wiring that makes spend control real:

* full validation spend is reserved in the build job BEFORE the validate job
  can run; repair spend is reserved before the Branch Fixer dispatch; diagnostic
  spend is reserved before the bounded diagnostic workflow dispatch;
* admission reconciles the ledger before admitting new work, and the merge job
  settles reservations from GitHub records;
* the ledger and report modules are stdlib-only, perform no direct network or
  paid-provider egress, and keep the durable single-writer lease store;
* the shipped config declares the budget and worst-case profiles;
* the queue reporting steps exist and are advisory (never a merge gate).

Executable behaviour is covered by ``tests/unit/scripts/test_merge_cost_ledger.py``
and ``tests/unit/scripts/test_merge_cost_report.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"
LEDGER = REPO_ROOT / ".github" / "scripts" / "merge_cost_ledger.py"
REPORT = REPO_ROOT / ".github" / "scripts" / "merge_cost_report.py"
CONFIG = REPO_ROOT / ".github" / "scripts" / "merge_cost_ledger_config.json"


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(job_name: str) -> list[dict[str, Any]]:
    job = _workflow()["jobs"][job_name]
    assert isinstance(job, dict)
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"merge-queue.yml is missing step {name!r}")


def _step_named(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return steps[_step_index(steps, name)]


def test_validation_spend_is_reserved_before_validate_job_can_run() -> None:
    workflow = _workflow()
    build_steps = _steps("build")
    reserve_index = _step_index(build_steps, "Reserve worst-case validation spend in the merge-cost ledger")
    reserve = build_steps[reserve_index]
    run = str(reserve.get("run") or "")
    for fragment in (
        ".github/scripts/merge_cost_ledger.py reserve",
        '--reservation-id "$MERGE_COST_VALIDATION_RESERVATION"',
        "--kind validation",
        '--config "$MERGE_COST_LEDGER_CONFIG"',
        "--branch merge-cost-ledger",
    ):
        assert fragment in run, f"validation reserve step is missing {fragment!r}"
    assert reserve_index < _step_index(build_steps, "Push the train branch")
    build_job = workflow["jobs"]["build"]
    assert (build_job.get("outputs") or {}).get("cost_validation_reserved") == "${{ steps.cost_reserve.outputs.reserved }}"
    validate_job = workflow["jobs"]["validate"]
    assert "build" in (validate_job.get("needs") or [])
    assert "preflight" in (validate_job.get("needs") or [])
    assert "reserve-validation" in (validate_job.get("needs") or [])
    assert "merge-validate.yml" in str(validate_job.get("uses") or "")
    condition = str(reserve.get("if") or "")
    assert "steps.build.outputs.should_validate == 'true'" in condition
    assert "steps.fingerprint_guard.outputs.blocked != 'true'" in condition
    # Preflight-before-cost: build defers the full-validation reservation when
    # the targeted preflight job will actually run (required AND selection).
    assert "steps.preflight_plan.outputs.preflight_required != 'true'" in condition
    assert "steps.preflight_plan.outputs.preflight_selection == ''" in condition

    reserve_job = workflow["jobs"]["reserve-validation"]
    assert "build" in (reserve_job.get("needs") or [])
    assert "preflight" in (reserve_job.get("needs") or [])
    assert (reserve_job.get("outputs") or {}).get("reserved") == "${{ steps.cost_reserve.outputs.reserved }}"
    reserve_job_if = str(reserve_job.get("if") or "")
    for fragment in (
        "needs.build.result == 'success'",
        "needs.build.outputs.should_validate == 'true'",
        "needs.build.outputs.revalidation_blocked != 'true'",
        "needs.build.outputs.cost_validation_reserved != 'true'",
        "needs.build.outputs.preflight_required == 'true'",
        "needs.build.outputs.preflight_selection != ''",
        "needs.preflight.outputs.preflight_fast_fail != 'true'",
    ):
        assert fragment in reserve_job_if, f"reserve-validation condition is missing {fragment!r}"
    post_reserve_steps = _steps("reserve-validation")
    post_reserve_step = next(step for step in post_reserve_steps if step.get("id") == "cost_reserve")
    post_reserve_run = str(post_reserve_step.get("run") or "")
    for fragment in (
        ".github/scripts/merge_cost_ledger.py reserve",
        '--reservation-id "$MERGE_COST_VALIDATION_RESERVATION"',
        "--kind validation",
        '--config "$MERGE_COST_LEDGER_CONFIG"',
        "--branch merge-cost-ledger",
    ):
        assert fragment in post_reserve_run, f"post-preflight validation reserve is missing {fragment!r}"
    validate_condition = str(validate_job.get("if") or "")
    assert "needs.build.outputs.cost_validation_reserved == 'true'" in validate_condition
    assert "needs.reserve-validation.outputs.reserved == 'true'" in validate_condition


def test_repair_and_diagnostic_spend_is_reserved_before_dispatch() -> None:
    merge_steps = _steps("merge")
    triage = _step_named(merge_steps, "Triage build/validation failure")
    triage_run = str(triage.get("run") or "")
    reserve_index = triage_run.find(".github/scripts/merge_cost_ledger.py reserve")
    dispatch_index = triage_run.find("bash scripts/dispatch_with_retry.sh")
    assert reserve_index != -1, "repair dispatch has no ledger reservation"
    assert dispatch_index != -1, "repair dispatch call moved or was removed"
    assert reserve_index < dispatch_index, "repair spend is reserved after the Branch Fixer dispatch"
    assert "--kind repair" in triage_run
    assert '--reservation-id "$MERGE_COST_REPAIR_RESERVATION"' in triage_run
    assert triage_run.count("bash scripts/dispatch_with_retry.sh") == 1

    diagnostic = _step_named(merge_steps, "Request bounded diagnostic reproduction of failing tests")
    diagnostic_run = str(diagnostic.get("run") or "")
    diag_reserve = diagnostic_run.find(".github/scripts/merge_cost_ledger.py reserve")
    diag_dispatch = diagnostic_run.find("gh workflow run merge-diagnose.yml")
    assert diag_reserve != -1, "diagnostic dispatch has no ledger reservation"
    assert diag_dispatch != -1, "bounded diagnostic dispatch moved or was removed"
    assert diag_reserve < diag_dispatch, "diagnostic spend is reserved after the diagnostic workflow dispatch"
    assert "--kind diagnostic" in diagnostic_run
    assert '--reservation-id "$MERGE_COST_DIAGNOSTIC_RESERVATION"' in diagnostic_run


def test_admit_reconciles_and_merge_settles_before_reporting() -> None:
    admit_steps = _steps("admit")
    reconcile_index = _step_index(admit_steps, "Reconcile the merge-cost ledger before admitting")
    admit_index = _step_index(admit_steps, "Admit a batch of PRs onto the train manifest")
    source_reserve_index = _step_index(admit_steps, "Reserve admitted sources in the durable batch manifest")
    assert reconcile_index < admit_index
    assert reconcile_index < source_reserve_index
    reconcile_run = str(admit_steps[reconcile_index].get("run") or "")
    assert ".github/scripts/merge_cost_ledger.py reconcile" in reconcile_run
    assert '--config "$MERGE_COST_LEDGER_CONFIG"' in reconcile_run

    merge_steps = _steps("merge")
    settle_index = _step_index(merge_steps, "Settle merge-cost ledger reservations from GitHub records")
    outcome_index = _step_index(merge_steps, "Record the durable batch outcome")
    collect_index = _step_index(merge_steps, "Collect merge-queue records for the cost report")
    report_index = _step_index(merge_steps, "Report merge-queue cost ledger and queue metrics")
    assert outcome_index < settle_index
    assert settle_index < collect_index
    assert collect_index < report_index
    settle = merge_steps[settle_index]
    settle_run = str(settle.get("run") or "")
    for fragment in (
        ".github/scripts/merge_cost_ledger.py build-records",
        ".github/scripts/merge_cost_ledger.py reconcile",
        "--records /tmp/merge_cost_observations.json",
        '--config "$MERGE_COST_LEDGER_CONFIG"',
    ):
        assert fragment in settle_run, f"settlement step is missing {fragment!r}"
    assert "always()" in str(settle.get("if") or "")
    report = merge_steps[report_index]
    report_run = str(report.get("run") or "")
    assert "merge_cost_report.py report" in report_run
    assert '--step-summary "$GITHUB_STEP_SUMMARY"' in report_run
    upload = _step_named(merge_steps, "Upload merge-queue cost report")
    assert (upload.get("with") or {}).get("name") == "merge-cost-report"
    env = _workflow().get("env") or {}
    for key in (
        "MERGE_COST_LEDGER_CONFIG",
        "MERGE_COST_VALIDATION_RESERVATION",
        "MERGE_COST_REPAIR_RESERVATION",
        "MERGE_COST_DIAGNOSTIC_RESERVATION",
    ):
        assert key in env, f"merge-queue.yml env is missing {key}"


def test_ledger_and_report_modules_are_stdlib_only_with_no_paid_egress() -> None:
    ledger_source = LEDGER.read_text(encoding="utf-8")
    report_source = REPORT.read_text(encoding="utf-8")
    for forbidden in (
        "import requests",
        "import httpx",
        "import openai",
        "import anthropic",
        "import stripe",
        "import boto3",
        "urllib.request",
        "http.client",
        "socket.",
    ):
        assert forbidden not in ledger_source, f"merge_cost_ledger.py imports forbidden network surface {forbidden!r}"
        assert forbidden not in report_source, f"merge_cost_report.py imports forbidden network surface {forbidden!r}"
    for symbol in (
        "def reserve_cost(",
        "def settle_reservation(",
        "def reconcile_ledger(",
        "def evaluate_budget(",
        "def strictest_verdict(",
        "def accounting_state_problems(",
        "def build_run_observations(",
        "def apply_state_transition(",
        "class FileLock:",
        '"--force-with-lease=',
        "def _atomic_write_bytes(",
    ):
        assert symbol in ledger_source, f"merge_cost_ledger.py is missing {symbol!r}"
    for symbol in ("def compute_report(", "def collect_queue_records(", "def render_summary("):
        assert symbol in report_source, f"merge_cost_report.py is missing {symbol!r}"
    assert '"api", query' in report_source
    assert "POST" not in report_source
    assert "PATCH" not in report_source
    assert "DELETE" not in report_source


def test_merge_cost_ledger_config_declares_budget_and_worst_case_profiles() -> None:
    """Runner-minute caps mirror the dollar caps; strictest verdict wins.

    Precedence is unknown > block > warn > ok. A projection between the warn and
    max thresholds reserves with a warning; exceeding either max refuses.
    """
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert raw["window_hours"] > 0
    assert raw["max_runner_minutes"] > 0
    assert raw["warn_runner_minutes"] <= raw["max_runner_minutes"]
    assert raw["max_cost_usd"] > 0
    assert raw["warn_cost_usd"] <= raw["max_cost_usd"]
    assert raw["runner_usd_per_minute"] > 0
    assert raw["orphan_after_minutes"] > 0
    rate = raw["runner_usd_per_minute"]
    assert raw["max_runner_minutes"] * rate == pytest.approx(raw["max_cost_usd"])
    assert raw["warn_runner_minutes"] * rate == pytest.approx(raw["warn_cost_usd"])
    assert sorted(raw["worst_case"]) == ["diagnostic", "repair", "validation"]
    for profile in raw["worst_case"].values():
        total = profile["runner_minutes"] + profile["sandbox_usd"] + profile["model_usd"]
        assert total > 0
