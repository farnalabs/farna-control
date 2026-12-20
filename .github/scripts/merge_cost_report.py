#!/usr/bin/env python3
"""Merge-queue cost ledger reporting and queue performance metrics (FAR-3478).

Internal reporting for the batch integration queue. It reads:

* the durable merge-cost ledger (``merge_cost_ledger.py``), for repair spend;
* normalized GitHub merge-queue run / delivered-PR records (directly merged
  PRs and source PRs landed via a merge-train batch with the
  ``landed-via-batch`` label, collected through the read-only ``gh api``
  client in ``collect``) for observed runner minutes, queue outcomes,
  creation/approval-to-merge medians and repeated-validation avoidance;
* the budget config for the runner USD rate (actual provider pricing is set in
  ``.github/scripts/merge_cost_ledger_config.json``). Every runner-minute/USD
  threshold pair is rate-consistent at ``runner_usd_per_minute``
  (``max_runner_minutes * rate == max_cost_usd`` and likewise for the warn and
  mandatory-validation pairs). Optional repair/diagnostic work warns above its
  warn pair and refuses above its max pair; required validation warns above
  the validation warn pair (the normal max) and reserves with a warning up to
  its hard safety ceiling, refusing only above that ceiling. Budget verdict
  precedence is strictest-wins (unknown > block > warn > ok).
* the ledger's orphan reconciliation section discloses unresolved (still
  held) and reimbursed (released, actual usage unknown) orphan holds. Released
  holds are removed from active projections by policy, never recorded as a
  guessed actual, and a report with any orphan discharge says so in its
  quality notes.

The report compares against the measured 15-17 Dec baseline (87 runs: 26
success / 39 failure / 22 cancelled; 11,220 runner minutes in 48h; 68 PRs
merged; ~165 runner minutes per merged PR; 40% success; 15 consecutive final
failures; the 15 consecutive final failures consumed ~2,354 runner minutes).

Monetary comparison is deliberately strict: a no-net-increase claim is only
made when actual provider billing (sandbox and model, current AND baseline) is
supplied alongside the configured runner rate. Without that, the report marks
the monetary baseline unknown and never claims an improvement from runner
minutes alone.

Standard library only. Network access is limited to read-only ``gh api`` GETs
in the explicit ``collect`` command; the pure ``compute_report`` function does
no I/O.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import merge_cost_ledger as ledger  # noqa: E402

REPORT_SCHEMA_VERSION = 1
RECORDS_SCHEMA_VERSION = 1
DEFAULT_REPORT_DAYS = 7
MAX_REPORT_PAGES = 10
MAX_REVIEW_PAGES = 3
MAX_RUN_PAGES = 5
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_UTC_OFFSET = "+00:00"

BASELINE: dict[str, Any] = {
    "label": "15-17 Dec UTC baseline",
    "runs": {"total": 87, "success": 26, "failure": 39, "cancelled": 22},
    "success_rate": 0.4,
    "merged_prs": 68,
    "total_runner_minutes": 11220.0,
    "failure_runner_minutes": 6373.0,
    "runner_minutes_per_merged_pr": 165.0,
    "consecutive_failures": 15,
    "consecutive_failure_runner_minutes": 2354.0,
    "window_hours": 48,
}

FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
LANDED_VIA_BATCH_LABEL = "landed-via-batch"
RUN_KEYS = frozenset({"run_id", "created_at", "conclusion", "runner_minutes", "active", "validation_ran", "revalidation_blocked"})
PR_KEYS = frozenset({"number", "created_at", "approved_at", "merged_at", "delivered"})
BILLING_KEYS = frozenset({"current_sandbox_usd", "current_model_usd", "baseline_sandbox_usd", "baseline_model_usd"})


class ReportError(Exception):
    """A report input could not be read or validated."""


def _parse_timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{field} must be a non-empty ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ReportError(f"{field} is not an ISO timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ReportError(f"{field} must carry a timezone offset: {value!r}")
    return parsed.astimezone(UTC)


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ReportError(f"{field} must be a finite number")
    if float(value) < 0:
        raise ReportError(f"{field} must be non-negative")
    return float(value)


def _bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ReportError(f"{field} must be a boolean")
    return value


def _round(value: float | None, digits: int = 3) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _validate_input_run(item: object, field: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ReportError(f"{field} must be an object")
    if set(item) != RUN_KEYS:
        raise ReportError(f"{field} must carry exactly {sorted(RUN_KEYS)}")
    run_id = item["run_id"]
    if not isinstance(run_id, str) or not run_id.strip():
        raise ReportError(f"{field}.run_id must be a non-empty string")
    created = _parse_timestamp(item["created_at"], f"{field}.created_at")
    conclusion = item["conclusion"]
    if not isinstance(conclusion, str) or not conclusion.strip():
        raise ReportError(f"{field}.conclusion must be a non-empty string")
    return {
        "run_id": run_id,
        "created_at": created,
        "conclusion": conclusion.strip().lower(),
        "runner_minutes": _number(item["runner_minutes"], f"{field}.runner_minutes"),
        "active": _bool(item["active"], f"{field}.active"),
        "validation_ran": _bool(item["validation_ran"], f"{field}.validation_ran"),
        "revalidation_blocked": _bool(item["revalidation_blocked"], f"{field}.revalidation_blocked"),
    }


def _validate_input_pr(item: object, field: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ReportError(f"{field} must be an object")
    if set(item) != PR_KEYS:
        raise ReportError(f"{field} must carry exactly {sorted(PR_KEYS)}")
    number = item["number"]
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ReportError(f"{field}.number must be a positive integer")
    created = _parse_timestamp(item["created_at"], f"{field}.created_at")
    merged_raw = item["merged_at"]
    merged = None if merged_raw is None else _parse_timestamp(merged_raw, f"{field}.merged_at")
    approved_raw = item["approved_at"]
    approved = None if approved_raw is None else _parse_timestamp(approved_raw, f"{field}.approved_at")
    delivered = _bool(item["delivered"], f"{field}.delivered")
    return {
        "number": number,
        "created_at": created,
        "approved_at": approved,
        "merged_at": merged,
        "delivered": delivered,
    }


def _validate_provider_billing(billing: object) -> dict[str, float | None] | None:
    if billing is None:
        return None
    if not isinstance(billing, dict):
        raise ReportError("records.provider_billing must be an object or null")
    if set(billing) != BILLING_KEYS:
        raise ReportError(f"records.provider_billing must carry exactly {sorted(BILLING_KEYS)}")
    validated_billing: dict[str, float | None] = {}
    for key in sorted(BILLING_KEYS):
        raw = billing[key]
        validated_billing[key] = None if raw is None else _number(raw, f"records.provider_billing.{key}")
    return validated_billing


def validate_records(records: object) -> dict[str, Any]:
    if not isinstance(records, dict):
        raise ReportError("records must be a JSON object")
    allowed = {"schema_version", "runs", "pull_requests", "provider_billing"}
    missing = sorted({"schema_version", "runs", "pull_requests"} - set(records))
    if missing:
        raise ReportError(f"records is missing required key(s) {missing}")
    extra = sorted(set(records) - allowed)
    if extra:
        raise ReportError(f"records has unknown key(s) {extra}")
    if records.get("schema_version") != RECORDS_SCHEMA_VERSION:
        raise ReportError(f"records schema_version must be {RECORDS_SCHEMA_VERSION}")
    runs_raw = records.get("runs")
    prs_raw = records.get("pull_requests")
    if not isinstance(runs_raw, list) or not isinstance(prs_raw, list):
        raise ReportError("records.runs and records.pull_requests must be lists")
    runs = [_validate_input_run(item, f"records.runs[{index}]") for index, item in enumerate(runs_raw)]
    prs = [_validate_input_pr(item, f"records.pull_requests[{index}]") for index, item in enumerate(prs_raw)]
    return {
        "schema_version": RECORDS_SCHEMA_VERSION,
        "runs": runs,
        "pull_requests": prs,
        "provider_billing": _validate_provider_billing(records.get("provider_billing")),
    }


def _comparison_metric(
    current: float | None,
    *,
    baseline: float,
    lower_is_better: bool,
    numerator: float | None = None,
    denominator: float | None = None,
    denominator_label: str = "",
    reason: str | None = None,
) -> dict[str, Any]:
    if current is None:
        return {
            "value": None,
            "baseline": baseline,
            "delta": None,
            "better": None,
            "reason": reason or "no usable sample",
        }
    delta = current - baseline
    better = delta < 0 if lower_is_better else delta > 0
    if math.isclose(delta, 0.0, abs_tol=1e-9):
        better = True
    result: dict[str, Any] = {
        "value": _round(current),
        "baseline": baseline,
        "delta": _round(delta),
        "better": better,
    }
    if numerator is not None:
        result["numerator"] = _round(numerator)
    if denominator is not None:
        result["denominator"] = _round(denominator)
    if denominator_label:
        result["denominator_label"] = denominator_label
    return result


def _repair_cost_section(
    ledger_state: Mapping[str, Any] | None,
    *,
    since: datetime,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    if ledger_state is None:
        return {
            "reservations": None,
            "settled": None,
            "reserved": None,
            "orphan": None,
            "released": None,
            "runner_minutes": None,
            "sandbox_usd": None,
            "model_usd": None,
            "cost_usd": None,
            "held_runner_minutes": None,
            "reimbursed_runner_minutes": None,
            "baseline_runner_minutes": BASELINE["consecutive_failure_runner_minutes"],
            "delta_runner_minutes": None,
            "better": None,
            "reason": "ledger state unavailable",
        }
    validated = ledger.validate_ledger(dict(ledger_state))
    rate = float(config["runner_usd_per_minute"])
    reservations = [reservation for reservation in validated["reservations"].values() if reservation["kind"] == ledger.KIND_REPAIR and ledger._require_timestamp(reservation["created_at"], "repair.created_at") >= since]
    settled = [reservation for reservation in reservations if reservation["status"] == ledger.STATUS_SETTLED]
    actual_runner = sum(float(reservation["actual"]["runner_minutes"]) for reservation in settled)
    sandbox = sum(float(reservation["actual"]["sandbox_usd"]) for reservation in settled)
    model = sum(float(reservation["actual"]["model_usd"]) for reservation in settled)
    active = [reservation for reservation in reservations if reservation["status"] in (ledger.STATUS_RESERVED, ledger.STATUS_ORPHAN)]
    released = [reservation for reservation in reservations if reservation["status"] == ledger.STATUS_RELEASED]
    held_runner = sum(float(reservation["worst_case"]["runner_minutes"]) for reservation in active)
    reimbursed_runner = sum(float(reservation["worst_case"]["runner_minutes"]) for reservation in released)
    cost_usd = actual_runner * rate + sandbox + model
    baseline = float(BASELINE["consecutive_failure_runner_minutes"])
    return {
        "reservations": len(reservations),
        "settled": len(settled),
        "reserved": sum(1 for reservation in reservations if reservation["status"] == ledger.STATUS_RESERVED),
        "orphan": sum(1 for reservation in reservations if reservation["status"] == ledger.STATUS_ORPHAN),
        "released": len(released),
        "runner_minutes": _round(actual_runner),
        "sandbox_usd": _round(sandbox),
        "model_usd": _round(model),
        "cost_usd": _round(cost_usd),
        "held_runner_minutes": _round(held_runner),
        "reimbursed_runner_minutes": _round(reimbursed_runner),
        "baseline_runner_minutes": baseline,
        "delta_runner_minutes": _round(actual_runner - baseline),
        "better": actual_runner <= baseline,
    }


def _orphan_reconciliation_section(ledger_state: Mapping[str, Any] | None) -> dict[str, Any]:
    """Disclose unresolved and reimbursed orphan holds without inventing actuals."""
    if ledger_state is None:
        return {
            "available": False,
            "reserved_count": None,
            "unresolved_orphan_count": None,
            "unresolved_orphan_runner_minutes": None,
            "reimbursed_orphan_count": None,
            "reimbursed_orphan_runner_minutes": None,
            "reimbursed_actual_usage": None,
            "unresolved_orphans": None,
            "reimbursed_orphans": None,
        }
    validated = ledger.validate_ledger(dict(ledger_state))
    reservations = sorted(validated["reservations"].values(), key=lambda reservation: str(reservation["reservation_id"]))
    unresolved = [reservation for reservation in reservations if reservation["status"] == ledger.STATUS_ORPHAN]
    reimbursed = [reservation for reservation in reservations if reservation["status"] == ledger.STATUS_RELEASED]
    unresolved_runner = sum(float(reservation["worst_case"]["runner_minutes"]) for reservation in unresolved)
    reimbursed_runner = sum(float(reservation["worst_case"]["runner_minutes"]) for reservation in reimbursed)
    return {
        "available": True,
        "reserved_count": sum(1 for reservation in reservations if reservation["status"] == ledger.STATUS_RESERVED),
        "unresolved_orphan_count": len(unresolved),
        "unresolved_orphan_runner_minutes": _round(unresolved_runner),
        "reimbursed_orphan_count": len(reimbursed),
        "reimbursed_orphan_runner_minutes": _round(reimbursed_runner),
        "reimbursed_actual_usage": "unknown" if reimbursed else None,
        "unresolved_orphans": [
            {
                "reservation_id": reservation["reservation_id"],
                "kind": reservation["kind"],
                "created_at": reservation["created_at"],
                "held_runner_minutes": _round(float(reservation["worst_case"]["runner_minutes"])),
                "actual": None,
            }
            for reservation in unresolved
        ],
        "reimbursed_orphans": [
            {
                "reservation_id": reservation["reservation_id"],
                "kind": reservation["kind"],
                "created_at": reservation["created_at"],
                "released_runner_minutes": _round(float(reservation["released"]["runner_minutes"])),
                "actual": None,
            }
            for reservation in reimbursed
        ],
    }


def _window_inputs(
    records: Mapping[str, Any] | None,
    since: datetime,
    quality_notes: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, float | None] | None]:
    if records is None:
        quality_notes.append("GitHub run/PR records are unavailable; queue metrics are incomplete")
        return [], [], None
    validated = validate_records(dict(records))
    runs = [run for run in validated["runs"] if run["created_at"] >= since]
    prs = [pr for pr in validated["pull_requests"] if pr["delivered"] and pr["merged_at"] is not None and pr["merged_at"] >= since]
    return runs, prs, validated["provider_billing"]


def _queue_stats(
    runs: Sequence[Mapping[str, Any]],
    quality_notes: list[str],
) -> tuple[int, int, int, int, float | None]:
    success_count = sum(1 for run in runs if run["conclusion"] == "success")
    failure_count = sum(1 for run in runs if run["conclusion"] in FAILURE_CONCLUSIONS)
    cancelled_count = sum(1 for run in runs if run["conclusion"] == "cancelled")
    decided = success_count + failure_count
    success_rate = success_count / decided if decided else None
    if decided == 0:
        quality_notes.append("queue success rate suppressed: no decided (success/failure) runs in window")
    return success_count, failure_count, cancelled_count, decided, success_rate


def _delivery_timing_sections(
    prs: Sequence[Mapping[str, Any]],
    quality_notes: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    creation_minutes: list[float] = []
    creation_unknown = 0
    approval_minutes: list[float] = []
    approval_unknown = 0
    for pr in prs:
        merged = cast(datetime, pr["merged_at"])
        created = cast(datetime, pr["created_at"])
        if merged < created:
            creation_unknown += 1
        else:
            creation_minutes.append((merged - created).total_seconds() / 60.0)
        approved = pr["approved_at"]
        if approved is None or merged < approved:
            approval_unknown += 1
        else:
            approval_minutes.append((merged - approved).total_seconds() / 60.0)
    if creation_unknown:
        quality_notes.append(f"{creation_unknown} delivered PR(s) had unusable creation timestamps")
    if approval_unknown:
        quality_notes.append(f"{approval_unknown} delivered PR(s) had no usable approval timestamp")
    return (
        {
            "value": _round(_median(creation_minutes)),
            "sample": len(creation_minutes),
            "unknown": creation_unknown,
        },
        {
            "value": _round(_median(approval_minutes)),
            "sample": len(approval_minutes),
            "unknown": approval_unknown,
        },
    )


def _validation_avoidance(runs: Sequence[Mapping[str, Any]], delivered_prs: int) -> dict[str, Any]:
    validation_runs = sum(1 for run in runs if run["validation_ran"])
    revalidation_blocked = sum(1 for run in runs if run["revalidation_blocked"])
    denominator = validation_runs + revalidation_blocked
    return {
        "validation_runs": validation_runs,
        "revalidation_blocked": revalidation_blocked,
        "avoidance_rate": revalidation_blocked / denominator if denominator else None,
        "validation_per_pr": validation_runs / delivered_prs if delivered_prs else None,
    }


def _max_consecutive_failures(runs: Sequence[Mapping[str, Any]]) -> int:
    ordered_run_conclusions = [run["conclusion"] for run in sorted(runs, key=lambda run: (run["created_at"], run["run_id"]))]
    consecutive = 0
    max_consecutive = 0
    for conclusion in ordered_run_conclusions:
        if conclusion in FAILURE_CONCLUSIONS:
            consecutive += 1
            max_consecutive = max(max_consecutive, consecutive)
        else:
            consecutive = 0
    return max_consecutive


def _ledger_settled_actuals(
    ledger_state: Mapping[str, Any] | None,
    *,
    since: datetime,
    quality_notes: list[str],
) -> tuple[float, float]:
    ledger_settled_sandbox = 0.0
    ledger_settled_model = 0.0
    if ledger_state is None:
        quality_notes.append("ledger state unavailable: repair cost and provider actuals are incomplete")
        return ledger_settled_sandbox, ledger_settled_model
    validated_ledger = ledger.validate_ledger(dict(ledger_state))
    for reservation in validated_ledger["reservations"].values():
        if reservation["status"] != ledger.STATUS_SETTLED:
            continue
        settled_at = ledger._require_timestamp(reservation["settled_at"], "settled_at")
        if settled_at >= since:
            ledger_settled_sandbox += float(reservation["actual"]["sandbox_usd"])
            ledger_settled_model += float(reservation["actual"]["model_usd"])
    return ledger_settled_sandbox, ledger_settled_model


def _billing_pair(
    provider_billing: Mapping[str, float | None] | None,
    first: str,
    second: str,
) -> tuple[float, float] | None:
    if provider_billing is None:
        return None
    left = provider_billing[first]
    right = provider_billing[second]
    if left is None or right is None:
        return None
    return float(left), float(right)


def _provider_actuals(
    provider_billing: Mapping[str, float | None] | None,
    *,
    ledger_settled_sandbox: float,
    ledger_settled_model: float,
) -> tuple[float, float, bool, float | None, float | None]:
    current_sandbox = ledger_settled_sandbox
    current_model = ledger_settled_model
    current_pair = _billing_pair(provider_billing, "current_sandbox_usd", "current_model_usd")
    if current_pair is not None:
        current_sandbox, current_model = current_pair
    baseline_pair = _billing_pair(provider_billing, "baseline_sandbox_usd", "baseline_model_usd")
    baseline_sandbox = baseline_pair[0] if baseline_pair is not None else None
    baseline_model = baseline_pair[1] if baseline_pair is not None else None
    provider_billing_ok = provider_billing is not None and all(provider_billing[key] is not None for key in sorted(BILLING_KEYS))
    return current_sandbox, current_model, provider_billing_ok, baseline_sandbox, baseline_model


def _baseline_comparison(
    *,
    current_total_usd: float,
    baseline_runner_usd: float,
    provider_billing_ok: bool,
    baseline_sandbox: float | None,
    baseline_model: float | None,
    quality_notes: list[str],
) -> tuple[float | None, str, str, str | None]:
    if provider_billing_ok and baseline_sandbox is not None and baseline_model is not None:
        baseline_total = baseline_runner_usd + baseline_sandbox + baseline_model
        comparison_status = "no_net_increase" if current_total_usd <= baseline_total else "net_increase"
        return baseline_total, comparison_status, "known", None
    quality_notes.append("monetary baseline unknown: provider billing not supplied")
    return (
        None,
        "provider_billing_required",
        "unknown",
        "actual provider billing (sandbox and model, current and 15-17 Dec baseline) is required before claiming no net increase",
    )


def _monetary_section(
    *,
    rate: float,
    total_runner_minutes: float,
    current_sandbox: float,
    current_model: float,
    current_total_usd: float,
    baseline_sandbox: float | None,
    baseline_model: float | None,
    baseline_total_usd: float | None,
    provider_billing_ok: bool,
    baseline_status: str,
    comparison_status: str,
    reason: str | None,
) -> dict[str, Any]:
    current_runner_usd = total_runner_minutes * rate
    baseline_runner_usd = float(BASELINE["total_runner_minutes"]) * rate
    no_net_increase_claimable = comparison_status == "no_net_increase"
    delta_usd = None if baseline_total_usd is None else _round(current_total_usd - baseline_total_usd)
    return {
        "runner_usd_per_minute": rate,
        "current": {
            "runner_minutes": _round(total_runner_minutes),
            "runner_cost_usd": _round(current_runner_usd),
            "sandbox_usd": _round(current_sandbox),
            "model_usd": _round(current_model),
            "total_usd": _round(current_total_usd),
            "provider_billing_observed": provider_billing_ok,
        },
        "baseline": {
            "runner_minutes": BASELINE["total_runner_minutes"],
            "runner_cost_usd": _round(baseline_runner_usd),
            "sandbox_usd": _round(baseline_sandbox),
            "model_usd": _round(baseline_model),
            "total_usd": _round(baseline_total_usd),
            "status": baseline_status,
        },
        "comparison": {
            "status": comparison_status,
            "no_net_increase_claimable": no_net_increase_claimable,
            "delta_usd": delta_usd,
            "reason": reason,
        },
    }


def compute_report(
    records: Mapping[str, Any] | None,
    ledger_state: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    *,
    now: datetime,
) -> dict[str, Any]:
    """Compute the merge-queue performance and cost report (pure).

    Orphan reimbursement is disclosed, not hidden: unresolved orphans show the
    worst-case budget they still hold, while reimbursed orphans show the
    released worst-case amount with actual usage explicitly unknown.
    """
    if now.tzinfo is None:
        raise ReportError("now must be timezone-aware")
    current = now.astimezone(UTC)
    validated_config = ledger.validate_config(dict(config))
    window_hours = float(validated_config["window_hours"])
    since = current - timedelta(hours=window_hours)
    rate = float(validated_config["runner_usd_per_minute"])
    quality_notes: list[str] = []
    runs, prs, provider_billing = _window_inputs(records, since, quality_notes)
    if not runs:
        quality_notes.append("no merge-queue runs in the reporting window")
    if not prs:
        quality_notes.append("no delivered PRs in the reporting window")
    delivered_prs = len(prs)
    total_runner_minutes = sum(run["runner_minutes"] for run in runs)
    runner_per_pr = total_runner_minutes / delivered_prs if delivered_prs else None
    if delivered_prs == 0:
        quality_notes.append("runner minutes per delivered PR suppressed: no delivered PRs")
    success_count, failure_count, cancelled_count, decided, success_rate = _queue_stats(runs, quality_notes)
    creation_section, approval_section = _delivery_timing_sections(prs, quality_notes)
    validation = _validation_avoidance(runs, delivered_prs)
    max_consecutive = _max_consecutive_failures(runs)
    repair = _repair_cost_section(ledger_state, since=since, config=validated_config)
    orphan_reconciliation = _orphan_reconciliation_section(ledger_state)
    if orphan_reconciliation["unresolved_orphan_count"]:
        quality_notes.append(f"{orphan_reconciliation['unresolved_orphan_count']} unresolved orphan hold(s) still reserve {_fmt(orphan_reconciliation['unresolved_orphan_runner_minutes'])} runner minutes; actual usage is unknown")
    if orphan_reconciliation["reimbursed_orphan_count"]:
        quality_notes.append(f"{orphan_reconciliation['reimbursed_orphan_count']} reimbursed orphan hold(s) released {_fmt(orphan_reconciliation['reimbursed_orphan_runner_minutes'])} runner minutes worst case from active projections; actual usage remains unknown")
    ledger_settled_sandbox, ledger_settled_model = _ledger_settled_actuals(ledger_state, since=since, quality_notes=quality_notes)
    current_runner_usd = total_runner_minutes * rate
    baseline_runner_usd = float(BASELINE["total_runner_minutes"]) * rate
    current_sandbox, current_model, provider_billing_ok, baseline_sandbox, baseline_model = _provider_actuals(
        provider_billing,
        ledger_settled_sandbox=ledger_settled_sandbox,
        ledger_settled_model=ledger_settled_model,
    )
    current_total_usd = current_runner_usd + current_sandbox + current_model
    baseline_total_usd, comparison_status, baseline_status, reason = _baseline_comparison(
        current_total_usd=current_total_usd,
        baseline_runner_usd=baseline_runner_usd,
        provider_billing_ok=provider_billing_ok,
        baseline_sandbox=baseline_sandbox,
        baseline_model=baseline_model,
        quality_notes=quality_notes,
    )
    metrics = {
        "delivered_prs": delivered_prs,
        "runner_minutes_total": _round(total_runner_minutes),
        "runner_minutes_per_delivered_pr": _comparison_metric(
            runner_per_pr,
            baseline=float(BASELINE["runner_minutes_per_merged_pr"]),
            lower_is_better=True,
            numerator=total_runner_minutes,
            denominator=float(delivered_prs),
            denominator_label="delivered PRs (merged or batch-landed in window)",
            reason="no delivered PRs in window",
        ),
        "queue": {
            "runs_total": len(runs),
            "success": success_count,
            "failure": failure_count,
            "cancelled": cancelled_count,
            "decided": decided,
            "excluded_cancelled": cancelled_count,
        },
        "queue_success_rate": _comparison_metric(
            success_rate,
            baseline=float(BASELINE["success_rate"]),
            lower_is_better=False,
            numerator=float(success_count),
            denominator=float(decided),
            denominator_label="decided runs (success + failure; cancellations excluded)",
            reason="no decided runs in window",
        ),
        "creation_to_merge_median_minutes": creation_section,
        "approval_to_merge_median_minutes": approval_section,
        "repeated_validation_avoidance": {
            "validation_runs": validation["validation_runs"],
            "revalidation_blocked": validation["revalidation_blocked"],
            "avoidance_rate": _round(validation["avoidance_rate"]),
            "validations_per_delivered_pr": _round(validation["validation_per_pr"]),
            "denominator_label": "validation decisions (validation runs + unchanged-repeat blocks)",
            "baseline_consecutive_failures": BASELINE["consecutive_failures"],
        },
        "consecutive_failures_max": {
            "value": max_consecutive,
            "baseline": BASELINE["consecutive_failures"],
            "better": max_consecutive < int(BASELINE["consecutive_failures"]),
        },
        "repair_cost": repair,
        "orphan_reconciliation": orphan_reconciliation,
        "total_runner_minutes_vs_baseline": _comparison_metric(
            total_runner_minutes,
            baseline=float(BASELINE["total_runner_minutes"]),
            lower_is_better=True,
            reason="no runs in window",
        ),
    }
    monetary = _monetary_section(
        rate=rate,
        total_runner_minutes=total_runner_minutes,
        current_sandbox=current_sandbox,
        current_model=current_model,
        current_total_usd=current_total_usd,
        baseline_sandbox=baseline_sandbox,
        baseline_model=baseline_model,
        baseline_total_usd=baseline_total_usd,
        provider_billing_ok=provider_billing_ok,
        baseline_status=baseline_status,
        comparison_status=comparison_status,
        reason=reason,
    )
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": current.isoformat().replace(_UTC_OFFSET, "Z"),
        "window": {"since": since.isoformat().replace(_UTC_OFFSET, "Z"), "until": current.isoformat().replace(_UTC_OFFSET, "Z"), "hours": window_hours},
        "quality": {"complete": not quality_notes, "notes": quality_notes},
        "baseline": BASELINE,
        "metrics": metrics,
        "monetary": monetary,
    }


def _fmt(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def render_summary(report: Mapping[str, Any]) -> str:
    metrics = report["metrics"]
    monetary = report["monetary"]
    per_pr = metrics["runner_minutes_per_delivered_pr"]
    success = metrics["queue_success_rate"]
    avoidance = metrics["repeated_validation_avoidance"]
    repair = metrics["repair_cost"]
    orphan = metrics["orphan_reconciliation"]
    lines = [
        "## Merge-queue cost ledger and performance report",
        "",
        f"- Window: {report['window']['hours']}h (since {report['window']['since']})",
        f"- Delivered PRs: {metrics['delivered_prs']}",
        f"- Runner minutes total: {_fmt(metrics['runner_minutes_total'])} (baseline {_fmt(report['baseline']['total_runner_minutes'])})",
        f"- Runner minutes per delivered PR: {_fmt(per_pr['value'])} (baseline {_fmt(per_pr['baseline'])}, delta {_fmt(per_pr['delta'])})",
        f"- Queue success rate: {_fmt(success['value'])} (baseline {_fmt(success['baseline'])}, decided {_fmt(success.get('denominator'))}, cancellations excluded)",
        f"- Creation-to-merge median (min): {_fmt(metrics['creation_to_merge_median_minutes']['value'])} (sample {metrics['creation_to_merge_median_minutes']['sample']}, unknown {metrics['creation_to_merge_median_minutes']['unknown']})",
        f"- Approval-to-merge median (min): {_fmt(metrics['approval_to_merge_median_minutes']['value'])} (sample {metrics['approval_to_merge_median_minutes']['sample']}, unknown {metrics['approval_to_merge_median_minutes']['unknown']})",
        f"- Repeated-validation avoidance: blocked {avoidance['revalidation_blocked']} of {avoidance['denominator_label']} ({_fmt(avoidance['avoidance_rate'])}); validations/delivered PR {_fmt(avoidance['validations_per_delivered_pr'])}",
        f"- Consecutive failures max: {metrics['consecutive_failures_max']['value']} (baseline {metrics['consecutive_failures_max']['baseline']})",
        f"- Repair cost: runner minutes {_fmt(repair['runner_minutes'])} (baseline {_fmt(repair['baseline_runner_minutes'])}), cost USD {_fmt(repair['cost_usd'])}, held runner minutes {_fmt(repair['held_runner_minutes'])}, reimbursed runner minutes {_fmt(repair['reimbursed_runner_minutes'])}",
        (
            f"- Orphan reconciliation: unresolved holds {_fmt(orphan['unresolved_orphan_count'])} "
            f"(held runner minutes {_fmt(orphan['unresolved_orphan_runner_minutes'])}), "
            f"reimbursed holds {_fmt(orphan['reimbursed_orphan_count'])} "
            f"(released worst-case runner minutes {_fmt(orphan['reimbursed_orphan_runner_minutes'])}, "
            f"actual {orphan['reimbursed_actual_usage'] or _fmt(None)})"
        ),
        f"- Monetary current: ${_fmt(monetary['current']['total_usd'])} (runner ${_fmt(monetary['current']['runner_cost_usd'])}, sandbox ${_fmt(monetary['current']['sandbox_usd'])}, model ${_fmt(monetary['current']['model_usd'])})",
        f"- Monetary baseline: {monetary['baseline']['status']} (total ${_fmt(monetary['baseline']['total_usd'])})",
        f"- No-net-increase claim: {monetary['comparison']['status']} (claimable={monetary['comparison']['no_net_increase_claimable']})",
    ]
    if report["quality"]["notes"]:
        lines.append("- Quality notes: " + "; ".join(report["quality"]["notes"]))
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Read-only GitHub record collection
# ---------------------------------------------------------------------------


def _run_gh(args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip()[:400]
        raise ReportError(f"gh {' '.join(args[:4])} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _gh_json(runner: Callable[[Sequence[str]], str], path: str, *, params: Mapping[str, object] | None = None) -> Any:
    query = f"{path}?{urlencode(params)}" if params else path
    output = runner(["api", query])
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise ReportError(f"gh api {path} returned invalid JSON: {exc}") from exc


def _extract_page_items(payload: object, path: str, items_key: str | None) -> list[object]:
    if items_key is not None:
        if not isinstance(payload, dict) or not isinstance(payload.get(items_key), list):
            raise ReportError(f"gh api {path} did not return a {items_key!r} list")
        return list(payload[items_key])
    if not isinstance(payload, list):
        raise ReportError(f"gh api {path} did not return a list")
    return payload


def _object_items(page_items: Sequence[object], path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for item in page_items:
        if not isinstance(item, dict):
            raise ReportError(f"gh api {path} returned a non-object item")
        items.append(cast(dict[str, Any], item))
    return items


def _paginate_list(
    runner: Callable[[Sequence[str]], str],
    path: str,
    *,
    params: Mapping[str, object],
    max_pages: int,
    items_key: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    truncated = False
    for page in range(1, max_pages + 1):
        page_params = {**params, "per_page": 100, "page": page}
        payload = _gh_json(runner, path, params=page_params)
        page_items = _extract_page_items(payload, path, items_key)
        items.extend(_object_items(page_items, path))
        if len(page_items) < 100:
            return items, truncated
        if page == max_pages:
            truncated = True
    return items, truncated


def _job_duration_minutes(job: Mapping[str, Any]) -> tuple[float, bool]:
    conclusion = str(job.get("conclusion") or "").lower()
    status = str(job.get("status") or "").lower()
    if conclusion == "skipped" or status == "skipped":
        return 0.0, False
    started = job.get("started_at")
    completed = job.get("completed_at")
    if not started or not completed:
        return 0.0, True
    start = _parse_timestamp(started, "job.started_at")
    end = _parse_timestamp(completed, "job.completed_at")
    if end < start:
        # GitHub can report completed_at before started_at after cleanup.
        # That timing is unusable, not fatal: treat it as missing timing so the
        # report notes/counts it and keeps the job at zero runner minutes.
        return 0.0, True
    return (end - start).total_seconds() / 60.0, False


def _job_effects(job: Mapping[str, Any]) -> tuple[float, bool, bool, bool, bool, bool]:
    name = str(job.get("name") or "")
    workflow_name = str(job.get("workflow_name") or "")
    duration, missing = _job_duration_minutes(job)
    conclusion = str(job.get("conclusion") or "").lower()
    was_skipped = conclusion == "skipped"
    is_build = name == "Merge train: build"
    build_executed = is_build and not was_skipped
    build_success = is_build and conclusion == "success"
    validation_ran = (name.startswith("Validation:") or workflow_name == "Merge train: validate") and not was_skipped
    merge_executed = name == "Merge train: merge" and not was_skipped
    return duration, missing, build_executed, build_success, validation_ran, merge_executed


def _is_revalidation_blocked(
    *,
    build_success: bool,
    validation_ran: bool,
    merge_executed: bool,
    conclusion: str,
) -> bool:
    return build_success and not validation_ran and merge_executed and conclusion in FAILURE_CONCLUSIONS


def normalize_run_record(run: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], int]:
    created_at = _parse_timestamp(run.get("created_at"), "run.created_at")
    conclusion = str(run.get("conclusion") or "in_progress").lower()
    runner_minutes = 0.0
    missing_timing = 0
    build_executed = False
    build_success = False
    validation_ran = False
    merge_executed = False
    for job in jobs:
        duration, missing, job_build_executed, job_build_success, job_validation_ran, job_merge_executed = _job_effects(job)
        runner_minutes += duration
        if missing:
            missing_timing += 1
        build_executed = build_executed or job_build_executed
        build_success = build_success or job_build_success
        validation_ran = validation_ran or job_validation_ran
        merge_executed = merge_executed or job_merge_executed
    revalidation_blocked = _is_revalidation_blocked(
        build_success=build_success,
        validation_ran=validation_ran,
        merge_executed=merge_executed,
        conclusion=conclusion,
    )
    record = {
        "run_id": str(run.get("id")),
        "created_at": created_at.isoformat().replace(_UTC_OFFSET, "Z"),
        "conclusion": conclusion,
        "runner_minutes": round(runner_minutes, 6),
        "active": build_executed,
        "validation_ran": validation_ran,
        "revalidation_blocked": revalidation_blocked,
    }
    return record, missing_timing


def _latest_approval_before(reviews: Sequence[Mapping[str, Any]], merged_at: datetime) -> str | None:
    latest: datetime | None = None
    for review in reviews:
        if str(review.get("state") or "").upper() != "APPROVED":
            continue
        submitted_raw = review.get("submitted_at")
        if not submitted_raw:
            continue
        submitted = _parse_timestamp(submitted_raw, "review.submitted_at")
        if submitted > merged_at:
            continue
        if latest is None or submitted > latest:
            latest = submitted
    if latest is None:
        return None
    return latest.isoformat().replace(_UTC_OFFSET, "Z")


def _collect_runs(
    runner: Callable[[Sequence[str]], str],
    repo: str,
    since_iso: str,
) -> tuple[list[dict[str, Any]], int, bool]:
    runs_raw, runs_truncated = _paginate_list(
        runner,
        f"repos/{repo}/actions/workflows/merge-queue.yml/runs",
        params={"created": f">={since_iso}"},
        max_pages=MAX_RUN_PAGES,
        items_key="workflow_runs",
    )
    runs: list[dict[str, Any]] = []
    missing_timing_jobs = 0
    for run in runs_raw:
        run_id = run.get("id")
        if not isinstance(run_id, int):
            raise ReportError("workflow run is missing an integer id")
        attempt = run.get("run_attempt") if isinstance(run.get("run_attempt"), int) else 1
        jobs_raw, _ = _paginate_list(
            runner,
            f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
            params={},
            max_pages=3,
            items_key="jobs",
        )
        record, missing = normalize_run_record(run, jobs_raw)
        missing_timing_jobs += missing
        runs.append(record)
    return runs, missing_timing_jobs, runs_truncated


def _has_landed_via_batch_label(pull: Mapping[str, Any]) -> bool:
    raw_labels = pull.get("labels")
    if not isinstance(raw_labels, list):
        return False
    return any(isinstance(label, Mapping) and str(label.get("name") or "").lower() == LANDED_VIA_BATCH_LABEL for label in raw_labels)


def _delivered_at_for_pull(pull: Mapping[str, Any]) -> datetime | None:
    """Return when a PR was delivered (merge time, else batch-source close time)."""
    merged_raw = pull.get("merged_at")
    if merged_raw:
        return _parse_timestamp(merged_raw, "pull.merged_at")
    if not _has_landed_via_batch_label(pull):
        return None
    closed_raw = pull.get("closed_at")
    if not closed_raw:
        number = pull.get("number")
        raise ReportError(f"batch-delivered pull request #{number} is missing closed_at")
    return _parse_timestamp(closed_raw, "pull.closed_at")


def _collect_delivered_pull_requests(
    runner: Callable[[Sequence[str]], str],
    repo: str,
    since: datetime,
) -> tuple[list[dict[str, Any]], bool]:
    pulls_raw, pulls_truncated = _paginate_list(
        runner,
        f"repos/{repo}/pulls",
        params={"state": "closed", "sort": "updated", "direction": "desc"},
        max_pages=MAX_REPORT_PAGES,
    )
    pull_requests: list[dict[str, Any]] = []
    for pull in pulls_raw:
        delivered_at = _delivered_at_for_pull(pull)
        if delivered_at is None or delivered_at < since:
            continue
        head_raw = pull.get("head")
        head = cast(dict[str, Any], head_raw) if isinstance(head_raw, dict) else {}
        head_ref = str(head.get("ref") or "")
        if head_ref.startswith("merge-train-"):
            continue
        number = pull.get("number")
        if not isinstance(number, int):
            raise ReportError("delivered pull request is missing an integer number")
        reviews, _ = _paginate_list(
            runner,
            f"repos/{repo}/pulls/{number}/reviews",
            params={},
            max_pages=MAX_REVIEW_PAGES,
        )
        approved_at = _latest_approval_before(reviews, delivered_at)
        pull_requests.append(
            {
                "number": number,
                "created_at": _parse_timestamp(pull.get("created_at"), "pull.created_at").isoformat().replace(_UTC_OFFSET, "Z"),
                "approved_at": approved_at,
                "merged_at": delivered_at.isoformat().replace(_UTC_OFFSET, "Z"),
                "delivered": True,
            }
        )
    return pull_requests, pulls_truncated


def collect_queue_records(
    repo: str,
    *,
    days: int,
    now: datetime,
    runner: Callable[[Sequence[str]], str] = _run_gh,
) -> dict[str, Any]:
    """Collect normalized merge-queue run and delivered-PR records via read-only gh reads."""
    if not REPO_PATTERN.match(repo):
        raise ReportError(f"invalid repository {repo!r}")
    if days <= 0 or days > 90:
        raise ReportError("days must be between 1 and 90")
    current = now.astimezone(UTC)
    since = current - timedelta(days=days)
    since_iso = since.isoformat().replace(_UTC_OFFSET, "Z")
    runs, missing_timing_jobs, runs_truncated = _collect_runs(runner, repo, since_iso)
    pull_requests, pulls_truncated = _collect_delivered_pull_requests(runner, repo, since)
    records = {
        "schema_version": RECORDS_SCHEMA_VERSION,
        "runs": runs,
        "pull_requests": pull_requests,
    }
    if runs_truncated or pulls_truncated or missing_timing_jobs:
        # Surfaced through stderr for the workflow log; the report itself only
        # consumes the normalized records schema above.
        print(
            f"merge_cost_report: collection notes: runs_truncated={runs_truncated} pulls_truncated={pulls_truncated} missing_timing_jobs={missing_timing_jobs}",
            file=sys.stderr,
        )
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ReportError("--now must carry a timezone offset")
    return parsed.astimezone(UTC)


def _cmd_collect(args: argparse.Namespace) -> int:
    current = _parse_now(args.now)
    records = collect_queue_records(args.repo, days=args.days, now=current)
    out = Path(args.out)
    ledger._atomic_write_bytes(
        out,
        (json.dumps(records, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
    )
    print(f"merge_cost_report: collected runs={len(records['runs'])} delivered_prs={len(records['pull_requests'])}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    config = ledger.load_config(args.config)
    current = _parse_now(args.now)
    records: Mapping[str, Any] | None = None
    if args.records:
        raw = Path(args.records).read_text(encoding="utf-8")
        try:
            records = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ReportError(f"records file is not valid JSON: {exc}") from exc
    ledger_state: Mapping[str, Any] | None = None
    if args.ledger:
        ledger_state = ledger.load_ledger(args.ledger)
    report = compute_report(records, ledger_state, config, now=current)
    output = json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ledger._atomic_write_bytes(Path(args.out), output.encode("utf-8"))
    summary = render_summary(report)
    if args.step_summary:
        with Path(args.step_summary).open("a", encoding="utf-8") as handle:
            handle.write(summary)
    if args.summary:
        print(summary)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge-queue cost ledger reporting (FAR-3478)")
    sub = parser.add_subparsers(dest="command", required=True)

    collect_parser = sub.add_parser("collect", help="Collect normalized GitHub merge-queue records")
    collect_parser.add_argument("--repo", required=True)
    collect_parser.add_argument("--days", type=int, default=DEFAULT_REPORT_DAYS)
    collect_parser.add_argument("--out", required=True)
    collect_parser.add_argument("--now", default=None)
    collect_parser.set_defaults(func=_cmd_collect)

    report_parser = sub.add_parser("report", help="Compute the cost and performance report")
    report_parser.add_argument("--records", default="")
    report_parser.add_argument("--ledger", default="")
    report_parser.add_argument("--config", required=True)
    report_parser.add_argument("--out", required=True)
    report_parser.add_argument("--step-summary", default="")
    report_parser.add_argument("--summary", action="store_true")
    report_parser.add_argument("--now", default=None)
    report_parser.set_defaults(func=_cmd_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ReportError, ledger.LedgerError) as exc:
        print(f"::error::merge_cost_report: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::merge_cost_report: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
