"""Executable tests for .github/scripts/merge_cost_report.py (FAR-3478).

Covers queue metric computation (runner minutes per delivered PR, queue success
rate, creation/approval-to-merge medians, repeated-validation avoidance,
consecutive failures, repair cost vs the 15-17 Dec baseline), the strict
monetary-baseline requirement (actual provider billing required before any
no-net-increase claim), GitHub record normalization and the shipped config.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

import pytest


def _load(script_name: str) -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    spec = spec_from_loader(module_name, loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


report_mod = _load("merge_cost_report.py")
ledger = _load("merge_cost_ledger.py")

NOW = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)
CONFIG_PATH = Path(__file__).resolve().parents[4] / ".github" / "scripts" / "merge_cost_ledger_config.json"


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "window_hours": 48,
        "max_runner_minutes": 3750.0,
        "warn_runner_minutes": 3000.0,
        "max_cost_usd": 30.0,
        "warn_cost_usd": 24.0,
        "validation_warn_runner_minutes": 3750.0,
        "validation_warn_cost_usd": 30.0,
        "validation_max_runner_minutes": 7500.0,
        "validation_max_cost_usd": 60.0,
        "runner_usd_per_minute": 0.008,
        "orphan_after_minutes": 120.0,
        "orphan_release_after_minutes": 240.0,
        "worst_case": {
            "validation": {"runner_minutes": 535.0, "sandbox_usd": 0.0, "model_usd": 0.0},
            "repair": {"runner_minutes": 20.0, "sandbox_usd": 2.0, "model_usd": 1.0},
            "diagnostic": {"runner_minutes": 50.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        },
    }


def _run(
    run_id: str,
    created: datetime,
    conclusion: str,
    runner_minutes: float,
    *,
    active: bool = True,
    validation_ran: bool = True,
    revalidation_blocked: bool = False,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "created_at": _iso(created),
        "conclusion": conclusion,
        "runner_minutes": runner_minutes,
        "active": active,
        "validation_ran": validation_ran,
        "revalidation_blocked": revalidation_blocked,
    }


def _pr(
    number: int,
    created: datetime,
    approved: datetime | None,
    merged: datetime,
    *,
    delivered: bool = True,
) -> dict[str, Any]:
    return {
        "number": number,
        "created_at": _iso(created),
        "approved_at": _iso(approved) if approved else None,
        "merged_at": _iso(merged),
        "delivered": delivered,
    }


def _ledger_state() -> dict[str, Any]:
    state = ledger.initial_ledger()
    config = ledger.validate_config(_config())
    reserved_at = NOW - timedelta(hours=2)
    ledger.reserve_cost(state, "repair-settled", ledger.KIND_REPAIR, _vector_repair(), now=reserved_at, config=config)
    ledger.settle_reservation(
        state,
        "repair-settled",
        {
            "source": ledger.SOURCE_PROVIDER,
            "reference": "provider/repair-1",
            "observed_at": _iso(NOW - timedelta(hours=1)),
            "observed_state": ledger.OBS_COMPLETE,
            "terminal": True,
            "runner_minutes": 15.0,
            "sandbox_usd": 0.5,
            "model_usd": 0.25,
            "confirmed": False,
        },
    )
    ledger.reserve_cost(state, "repair-held", ledger.KIND_REPAIR, _vector_repair(), now=NOW - timedelta(minutes=30), config=config)
    return cast("dict[str, Any]", state)


def _vector_repair() -> dict[str, float]:
    return {"runner_minutes": 20.0, "sandbox_usd": 2.0, "model_usd": 1.0}


def _records(provider_billing: dict[str, Any] | None = None) -> dict[str, Any]:
    records: dict[str, Any] = {
        "schema_version": 1,
        "runs": [
            _run("r1", datetime(2026, 12, 20, 9, 0, tzinfo=UTC), "failure", 180.0),
            _run(
                "r2",
                datetime(2026, 12, 20, 10, 0, tzinfo=UTC),
                "failure",
                120.0,
                validation_ran=False,
                revalidation_blocked=True,
            ),
            _run("r3", datetime(2026, 12, 20, 11, 0, tzinfo=UTC), "success", 60.0),
            _run("r4", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), "cancelled", 40.0, validation_ran=False),
            # Outside the 48h window (and would distort every total if counted).
            _run("old", datetime(2026, 12, 17, 12, 0, tzinfo=UTC), "success", 9999.0),
        ],
        "pull_requests": [
            _pr(
                101,
                datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
                datetime(2026, 12, 20, 10, 0, tzinfo=UTC),
                datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            ),
            _pr(
                102,
                datetime(2026, 12, 20, 11, 0, tzinfo=UTC),
                None,
                datetime(2026, 12, 20, 13, 0, tzinfo=UTC),
            ),
            _pr(
                103,
                datetime(2026, 12, 19, 9, 0, tzinfo=UTC),
                datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
                datetime(2026, 12, 19, 11, 0, tzinfo=UTC),
                delivered=False,
            ),
        ],
    }
    if provider_billing is not None:
        records["provider_billing"] = provider_billing
    return records


def test_compute_report_metrics_match_window_and_baseline_comparisons() -> None:
    config = ledger.validate_config(_config())
    report = report_mod.compute_report(_records(), _ledger_state(), config, now=NOW)
    metrics = report["metrics"]
    assert metrics["delivered_prs"] == 2
    assert metrics["runner_minutes_total"] == 400.0
    per_pr = metrics["runner_minutes_per_delivered_pr"]
    assert per_pr["value"] == 200.0
    assert per_pr["baseline"] == 165.0
    assert per_pr["delta"] == 35.0
    assert per_pr["better"] is False
    assert per_pr["denominator"] == 2.0
    assert per_pr["denominator_label"] == "delivered PRs (merged or batch-landed in window)"

    queue = metrics["queue"]
    assert queue["runs_total"] == 4
    assert queue["success"] == 1
    assert queue["failure"] == 2
    assert queue["cancelled"] == 1
    assert queue["excluded_cancelled"] == 1
    success = metrics["queue_success_rate"]
    assert success["value"] == pytest.approx(0.333)
    assert success["baseline"] == pytest.approx(0.4)
    assert success["denominator"] == 3.0
    assert success["numerator"] == 1.0
    assert success["better"] is False

    creation = metrics["creation_to_merge_median_minutes"]
    assert creation["value"] == 150.0
    assert creation["sample"] == 2
    assert creation["unknown"] == 0
    approval = metrics["approval_to_merge_median_minutes"]
    assert approval["value"] == 120.0
    assert approval["sample"] == 1
    assert approval["unknown"] == 1

    avoidance = metrics["repeated_validation_avoidance"]
    assert avoidance["validation_runs"] == 2
    assert avoidance["revalidation_blocked"] == 1
    assert avoidance["avoidance_rate"] == pytest.approx(0.333)
    assert avoidance["validations_per_delivered_pr"] == 1.0
    assert metrics["consecutive_failures_max"]["value"] == 2
    assert metrics["consecutive_failures_max"]["baseline"] == 15
    assert metrics["consecutive_failures_max"]["better"] is True

    repair = metrics["repair_cost"]
    assert repair["reservations"] == 2
    assert repair["settled"] == 1
    assert repair["reserved"] == 1
    assert repair["runner_minutes"] == 15.0
    assert repair["sandbox_usd"] == 0.5
    assert repair["model_usd"] == 0.25
    assert repair["cost_usd"] == pytest.approx(0.87)
    assert repair["held_runner_minutes"] == 20.0
    assert repair["baseline_runner_minutes"] == 2354.0
    assert repair["better"] is True

    total_vs = metrics["total_runner_minutes_vs_baseline"]
    assert total_vs["value"] == 400.0
    assert total_vs["baseline"] == 11220.0
    assert total_vs["better"] is True


def test_monetary_baseline_requires_actual_provider_billing_before_claiming_no_increase() -> None:
    config = ledger.validate_config(_config())
    report = report_mod.compute_report(_records(), _ledger_state(), config, now=NOW)
    monetary = report["monetary"]
    assert monetary["runner_usd_per_minute"] == pytest.approx(0.008)
    assert monetary["current"]["runner_cost_usd"] == pytest.approx(3.2)
    assert monetary["current"]["sandbox_usd"] == 0.5
    assert monetary["current"]["model_usd"] == 0.25
    assert monetary["current"]["total_usd"] == pytest.approx(3.95)
    assert monetary["baseline"]["status"] == "unknown"
    assert monetary["baseline"]["total_usd"] is None
    assert monetary["comparison"]["status"] == "provider_billing_required"
    assert monetary["comparison"]["no_net_increase_claimable"] is False
    assert not report["quality"]["complete"]

    billed = report_mod.compute_report(
        _records(
            {
                "current_sandbox_usd": 0.5,
                "current_model_usd": 0.25,
                "baseline_sandbox_usd": 4.0,
                "baseline_model_usd": 3.0,
            }
        ),
        _ledger_state(),
        config,
        now=NOW,
    )
    billed_monetary = billed["monetary"]
    assert billed_monetary["baseline"]["status"] == "known"
    assert billed_monetary["baseline"]["runner_cost_usd"] == pytest.approx(89.76)
    assert billed_monetary["baseline"]["total_usd"] == pytest.approx(96.76)
    assert billed_monetary["comparison"]["status"] == "no_net_increase"
    assert billed_monetary["comparison"]["no_net_increase_claimable"] is True
    assert billed_monetary["comparison"]["delta_usd"] == round(3.95 - 96.76, 3)

    higher = report_mod.compute_report(
        _records(
            {
                "current_sandbox_usd": 50.0,
                "current_model_usd": 50.0,
                "baseline_sandbox_usd": 1.0,
                "baseline_model_usd": 1.0,
            }
        ),
        _ledger_state(),
        config,
        now=NOW,
    )
    assert higher["monetary"]["comparison"]["status"] == "net_increase"
    assert higher["monetary"]["comparison"]["no_net_increase_claimable"] is False


def test_report_marks_missing_records_and_ledger_partial_without_crashing() -> None:
    config = ledger.validate_config(_config())
    report = report_mod.compute_report(None, None, config, now=NOW)
    assert report["metrics"]["delivered_prs"] == 0
    assert report["metrics"]["runner_minutes_per_delivered_pr"]["value"] is None
    assert report["metrics"]["queue_success_rate"]["value"] is None
    assert report["metrics"]["repair_cost"]["runner_minutes"] is None
    assert report["monetary"]["comparison"]["no_net_increase_claimable"] is False
    assert not report["quality"]["complete"]
    summary = report_mod.render_summary(report)
    assert "Merge-queue cost ledger and performance report" in summary
    assert "No-net-increase claim: provider_billing_required" in summary


def test_report_discloses_unresolved_and_reimbursed_orphan_holds_without_hiding_unknown_actuals() -> None:
    config = ledger.validate_config(_config())
    state = ledger.initial_ledger()
    ledger.reserve_cost(state, "repair-released", ledger.KIND_REPAIR, _vector_repair(), now=NOW - timedelta(hours=4), config=config)
    ledger.reconcile_ledger(state, records=[], now=NOW - timedelta(hours=3), config=config)
    ledger.reconcile_ledger(state, records=[], now=NOW, config=config)
    ledger.reserve_cost(
        state,
        "validation-still-orphan",
        ledger.KIND_VALIDATION,
        {"runner_minutes": 535.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        now=NOW - timedelta(minutes=150),
        config=config,
    )
    ledger.reconcile_ledger(state, records=[], now=NOW, config=config)
    ledger.reserve_cost(state, "repair-active", ledger.KIND_REPAIR, _vector_repair(), now=NOW - timedelta(minutes=10), config=config)

    report = report_mod.compute_report(_records(), state, config, now=NOW)
    orphan = report["metrics"]["orphan_reconciliation"]
    assert orphan["available"] is True
    assert orphan["reserved_count"] == 1
    assert orphan["unresolved_orphan_count"] == 1
    assert orphan["unresolved_orphan_runner_minutes"] == 535.0
    assert orphan["reimbursed_orphan_count"] == 1
    assert orphan["reimbursed_orphan_runner_minutes"] == 20.0
    assert orphan["reimbursed_actual_usage"] == "unknown"
    assert orphan["reimbursed_orphans"][0]["reservation_id"] == "repair-released"
    assert orphan["reimbursed_orphans"][0]["actual"] is None
    assert orphan["unresolved_orphans"][0]["reservation_id"] == "validation-still-orphan"
    assert orphan["unresolved_orphans"][0]["actual"] is None
    notes = "; ".join(report["quality"]["notes"])
    assert "unresolved orphan hold" in notes
    assert "actual usage remains unknown" in notes
    repair = report["metrics"]["repair_cost"]
    assert repair["released"] == 1
    assert repair["reimbursed_runner_minutes"] == 20.0
    assert repair["held_runner_minutes"] == 20.0
    summary = report_mod.render_summary(report)
    assert "Orphan reconciliation: unresolved holds 1" in summary
    assert "reimbursed holds 1" in summary
    assert "actual unknown" in summary


def test_report_marks_unavailable_orphan_reconciliation_when_ledger_missing() -> None:
    config = ledger.validate_config(_config())
    report = report_mod.compute_report(None, None, config, now=NOW)
    orphan = report["metrics"]["orphan_reconciliation"]
    assert orphan["available"] is False
    assert orphan["unresolved_orphan_count"] is None
    assert orphan["reimbursed_orphan_count"] is None


def test_records_validation_rejects_unknown_shapes() -> None:
    bad_extra = _records()
    bad_extra["unexpected"] = 1
    with pytest.raises(report_mod.ReportError):
        report_mod.validate_records(bad_extra)
    bad_run = _records()
    bad_run["runs"][0]["extra"] = True
    with pytest.raises(report_mod.ReportError):
        report_mod.validate_records(bad_run)
    bad_bool = _records()
    bad_bool["runs"][0]["active"] = "yes"
    with pytest.raises(report_mod.ReportError):
        report_mod.validate_records(bad_bool)


def test_normalize_run_record_classifies_validation_and_revalidation_block() -> None:
    run = {
        "id": 77,
        "created_at": "2026-12-20T10:00:00Z",
        "conclusion": "failure",
    }
    jobs = [
        {
            "name": "Merge train: build",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-20T10:00:00Z",
            "completed_at": "2026-12-20T10:02:00Z",
        },
        {
            "name": "Merge train: merge",
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-12-20T10:02:00Z",
            "completed_at": "2026-12-20T10:03:00Z",
        },
    ]
    record, missing = report_mod.normalize_run_record(run, jobs)
    assert record["active"] is True
    assert record["validation_ran"] is False
    assert record["revalidation_blocked"] is True
    assert record["runner_minutes"] == 3.0
    assert missing == 0

    revalidated, missing2 = report_mod.normalize_run_record(
        {**run, "id": 78, "conclusion": "success"},
        [
            jobs[0],
            {
                "name": "Validation: backend-unit",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-20T10:02:00Z",
                "completed_at": "2026-12-20T10:12:00Z",
            },
            jobs[1],
        ],
    )
    assert revalidated["validation_ran"] is True
    assert revalidated["revalidation_blocked"] is False
    assert revalidated["runner_minutes"] == 13.0
    assert missing2 == 0


def test_collect_queue_records_filters_batch_prs_and_uses_approval_before_merge() -> None:
    calls: list[str] = []

    def fake_runner(args: Sequence[str]) -> str:
        url = args[1]
        calls.append(url)
        if "/actions/workflows/merge-queue.yml/runs" in url:
            return json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 501,
                            "run_attempt": 1,
                            "created_at": "2026-12-20T10:00:00Z",
                            "conclusion": "success",
                        }
                    ]
                }
            )
        if "/actions/runs/501/attempts/1/jobs" in url:
            return json.dumps(
                {
                    "jobs": [
                        {
                            "name": "Merge train: build",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-12-20T10:00:00Z",
                            "completed_at": "2026-12-20T10:02:00Z",
                        },
                        {
                            "name": "Validation: backend-unit",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-12-20T10:02:00Z",
                            "completed_at": "2026-12-20T10:12:00Z",
                        },
                    ]
                }
            )
        if "/pulls?" in url:
            return json.dumps(
                [
                    {
                        "number": 900,
                        "created_at": "2026-12-20T08:00:00Z",
                        "merged_at": "2026-12-20T11:00:00Z",
                        "head": {"ref": "merge-train-abc"},
                    },
                    {
                        "number": 901,
                        "created_at": "2026-12-20T08:00:00Z",
                        "merged_at": "2026-12-20T11:00:00Z",
                        "head": {"ref": "feat/demo"},
                    },
                ]
            )
        if "/pulls/901/reviews" in url:
            return json.dumps(
                [
                    {"state": "APPROVED", "submitted_at": "2026-12-20T09:00:00Z"},
                    {"state": "CHANGES_REQUESTED", "submitted_at": "2026-12-20T09:30:00Z"},
                    {"state": "APPROVED", "submitted_at": "2026-12-20T10:00:00Z"},
                ]
            )
        raise AssertionError(f"unexpected URL {url}")

    records = report_mod.collect_queue_records("farnalabs/farna-control", days=2, now=NOW, runner=fake_runner)
    assert len(records["runs"]) == 1
    assert records["runs"][0]["runner_minutes"] == 12.0
    assert len(records["pull_requests"]) == 1
    assert records["pull_requests"][0]["number"] == 901
    assert records["pull_requests"][0]["approved_at"] == "2026-12-20T10:00:00Z"
    assert all("repos/farnalabs/farna-control/" in url for url in calls)
    assert all("merge-train-" not in url for url in calls)


def test_collect_queue_records_counts_batch_delivered_sources_and_ignores_unlanded_closed() -> None:
    calls: list[str] = []

    def fake_runner(args: Sequence[str]) -> str:
        url = args[1]
        calls.append(url)
        if "/actions/workflows/merge-queue.yml/runs" in url:
            return json.dumps({"workflow_runs": []})
        if "/pulls?" in url:
            return json.dumps(
                [
                    {
                        "number": 910,
                        "created_at": "2026-12-20T08:00:00Z",
                        "merged_at": None,
                        "closed_at": "2026-12-20T11:30:00Z",
                        "labels": [{"name": "landed-via-batch"}],
                        "head": {"ref": "feat/batch-delivered"},
                    },
                    {
                        "number": 911,
                        "created_at": "2026-12-20T08:00:00Z",
                        "merged_at": None,
                        "closed_at": "2026-12-20T11:45:00Z",
                        "labels": [],
                        "head": {"ref": "feat/partial-released-source"},
                    },
                    {
                        "number": 912,
                        "created_at": "2026-12-17T08:00:00Z",
                        "merged_at": None,
                        "closed_at": "2026-12-17T11:30:00Z",
                        "labels": [{"name": "landed-via-batch"}],
                        "head": {"ref": "feat/old-batch-delivered"},
                    },
                ]
            )
        if "/pulls/910/reviews" in url:
            return json.dumps([{"state": "APPROVED", "submitted_at": "2026-12-20T10:00:00Z"}])
        raise AssertionError(f"unexpected URL {url}")

    records = report_mod.collect_queue_records("farnalabs/farna-control", days=2, now=NOW, runner=fake_runner)
    assert not records["runs"]
    assert len(records["pull_requests"]) == 1
    delivered = records["pull_requests"][0]
    assert delivered["number"] == 910
    assert delivered["merged_at"] == "2026-12-20T11:30:00Z"
    assert delivered["approved_at"] == "2026-12-20T10:00:00Z"
    assert delivered["delivered"] is True
    assert not any("/pulls/911/" in url or "/pulls/912/" in url for url in calls)


def test_job_duration_treats_inverted_timestamps_as_missing_timing() -> None:
    normal = {
        "name": "Merge train: build",
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-20T10:00:00Z",
        "completed_at": "2026-12-20T10:02:00Z",
    }
    duration, missing = report_mod._job_duration_minutes(normal)
    assert duration == pytest.approx(2.0)
    assert missing is False

    inverted = {
        "name": "Merge train: cleanup",
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-20T10:05:00Z",
        "completed_at": "2026-12-20T10:02:00Z",
    }
    duration, missing = report_mod._job_duration_minutes(inverted)
    assert duration == 0.0
    assert missing is True


def test_job_duration_handles_skipped_and_unstarted_jobs() -> None:
    skipped = {
        "name": "Validation: skipped",
        "status": "completed",
        "conclusion": "skipped",
        "started_at": "2026-12-20T10:05:00Z",
        "completed_at": "2026-12-20T10:02:00Z",
    }
    duration, missing = report_mod._job_duration_minutes(skipped)
    assert duration == 0.0
    assert missing is False

    unstarted = {
        "name": "Merge train: merge",
        "status": "queued",
        "conclusion": None,
        "started_at": None,
        "completed_at": None,
    }
    duration, missing = report_mod._job_duration_minutes(unstarted)
    assert duration == 0.0
    assert missing is True


def test_job_duration_still_rejects_malformed_timestamps() -> None:
    malformed = {
        "name": "Merge train: build",
        "status": "completed",
        "conclusion": "success",
        "started_at": "not-a-timestamp",
        "completed_at": "2026-12-20T10:02:00Z",
    }
    with pytest.raises(report_mod.ReportError):
        report_mod._job_duration_minutes(malformed)


def test_collect_queue_records_counts_inverted_job_timing_as_missing(capsys: pytest.CaptureFixture[str]) -> None:
    def fake_runner(args: Sequence[str]) -> str:
        url = args[1]
        if "/actions/workflows/merge-queue.yml/runs" in url:
            return json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 601,
                            "run_attempt": 1,
                            "created_at": "2026-12-20T10:00:00Z",
                            "conclusion": "success",
                        }
                    ]
                }
            )
        if "/actions/runs/601/attempts/1/jobs" in url:
            return json.dumps(
                {
                    "jobs": [
                        {
                            "name": "Merge train: cleanup",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-12-20T10:05:00Z",
                            "completed_at": "2026-12-20T10:02:00Z",
                        }
                    ]
                }
            )
        if "/pulls?" in url:
            return json.dumps([])
        raise AssertionError(f"unexpected URL {url}")

    records = report_mod.collect_queue_records("farnalabs/farna-control", days=2, now=NOW, runner=fake_runner)
    assert records["runs"][0]["runner_minutes"] == 0.0
    assert "missing_timing_jobs=1" in capsys.readouterr().err


def test_shipped_config_is_valid_and_matches_budget_shape() -> None:
    config = ledger.load_config(CONFIG_PATH)
    assert config["window_hours"] == 48.0
    assert config["max_runner_minutes"] == 3750.0
    assert config["warn_runner_minutes"] == 3000.0
    assert config["max_cost_usd"] == 30.0
    assert config["warn_cost_usd"] == 24.0
    assert config["validation_warn_runner_minutes"] == 3750.0
    assert config["validation_warn_cost_usd"] == 30.0
    assert config["validation_max_runner_minutes"] == 7500.0
    assert config["validation_max_cost_usd"] == 60.0
    assert config["runner_usd_per_minute"] == pytest.approx(0.008)
    assert config["orphan_after_minutes"] == 120.0
    assert config["orphan_release_after_minutes"] == 240.0
    assert config["orphan_release_after_minutes"] >= config["orphan_after_minutes"]
    for runner_key, cost_key in (
        ("max_runner_minutes", "max_cost_usd"),
        ("warn_runner_minutes", "warn_cost_usd"),
        ("validation_warn_runner_minutes", "validation_warn_cost_usd"),
        ("validation_max_runner_minutes", "validation_max_cost_usd"),
    ):
        assert config[runner_key] * config["runner_usd_per_minute"] == pytest.approx(config[cost_key])
    assert config["worst_case"]["validation"]["runner_minutes"] == 535.0


def test_shipped_config_validation_warns_and_reserves_between_limits_then_refuses_above_ceiling() -> None:
    config = ledger.load_config(CONFIG_PATH)
    state = ledger.initial_ledger()
    # $31 and 3875 minutes: above validation warn ($30 / 3750) but below $60 / 7500.
    result = ledger.reserve_cost(
        state,
        "validation-warning-projection",
        ledger.KIND_VALIDATION,
        {"runner_minutes": 3875.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        now=NOW,
        config=config,
    )
    assert result["verdict"] == ledger.VERDICT_WARN
    assert result["changed"] is True
    assert result["budget"] == "validation"
    assert result["projected"]["runner_minutes"] == pytest.approx(3875.0)
    assert result["projected"]["cost_usd"] == pytest.approx(31.0)
    assert any("reached warn threshold" in reason for reason in result["reasons"])
    assert state["reservations"]["validation-warning-projection"]["status"] == ledger.STATUS_RESERVED

    # Exactly at the hard ceiling warns and reserves.
    at_ceiling = ledger.reserve_cost(
        ledger.initial_ledger(),
        "validation-at-ceiling",
        ledger.KIND_VALIDATION,
        {"runner_minutes": 7500.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        now=NOW,
        config=config,
    )
    assert at_ceiling["verdict"] == ledger.VERDICT_WARN
    assert at_ceiling["projected"]["cost_usd"] == pytest.approx(60.0)

    # Above validation max runner minutes refuses.
    over_runner = ledger.initial_ledger()
    with pytest.raises(ledger.LedgerBudgetError):
        ledger.reserve_cost(
            over_runner,
            "validation-over-runner-max",
            ledger.KIND_VALIDATION,
            {"runner_minutes": 7501.0, "sandbox_usd": 0.0, "model_usd": 0.0},
            now=NOW,
            config=config,
        )
    assert not over_runner["reservations"]

    # Above validation max cost refuses ($60.01).
    over_dollar = ledger.initial_ledger()
    with pytest.raises(ledger.LedgerBudgetError):
        ledger.reserve_cost(
            over_dollar,
            "validation-over-dollar-max",
            ledger.KIND_VALIDATION,
            {"runner_minutes": 3750.0, "sandbox_usd": 30.01, "model_usd": 0.0},
            now=NOW,
            config=config,
        )
    assert not over_dollar["reservations"]

    # Exactly at the validation warn threshold also warns (not blocks).
    at_warn = ledger.reserve_cost(
        ledger.initial_ledger(),
        "validation-at-warn",
        ledger.KIND_VALIDATION,
        {"runner_minutes": 3750.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        now=NOW,
        config=config,
    )
    assert at_warn["verdict"] == ledger.VERDICT_WARN


def test_shipped_config_optional_repair_and_diagnostic_still_refuse_above_optional_max() -> None:
    config = ledger.load_config(CONFIG_PATH)
    # Repair and diagnostic above $30 / 3750 minutes refuse.
    for kind, vector in (
        (ledger.KIND_REPAIR, {"runner_minutes": 3751.0, "sandbox_usd": 0.0, "model_usd": 0.0}),
        (ledger.KIND_DIAGNOSTIC, {"runner_minutes": 3751.0, "sandbox_usd": 0.0, "model_usd": 0.0}),
        (ledger.KIND_REPAIR, {"runner_minutes": 20.0, "sandbox_usd": 29.0, "model_usd": 2.0}),
    ):
        with pytest.raises(ledger.LedgerBudgetError):
            ledger.reserve_cost(ledger.initial_ledger(), f"{kind}-over-optional-max", kind, vector, now=NOW, config=config)
    # Optional warn pair stays $24 / 3000 minutes.
    warn_runner = ledger.reserve_cost(
        ledger.initial_ledger(),
        "repair-warn-runner",
        ledger.KIND_REPAIR,
        {"runner_minutes": 3000.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        now=NOW,
        config=config,
    )
    assert warn_runner["verdict"] == ledger.VERDICT_WARN
    assert warn_runner["budget"] == "optional"
    warn_cost = ledger.reserve_cost(
        ledger.initial_ledger(),
        "diagnostic-warn-cost",
        ledger.KIND_DIAGNOSTIC,
        {"runner_minutes": 1.0, "sandbox_usd": 23.993, "model_usd": 0.0},
        now=NOW,
        config=config,
    )
    assert warn_cost["verdict"] == ledger.VERDICT_WARN
