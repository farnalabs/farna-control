"""Weekly quality report for Slack — run volume, check pass rate, cost summary, week-over-week deltas.

All functions assume an active transaction with RLS org context set by the caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.reports.scheduler import _deliver_to_urls
from farna.db.crud.check_run import non_guardrail_check_results_clause
from farna.db.crud.daily_run_count import org_level_predicate
from farna.db.models.check_result import CheckResult
from farna.db.models.daily_run_count import OrgDailyRunCount

_log = logging.getLogger(__name__)

_REPORT_PERIOD_DAYS = 7
_WEEK_OVER_WEEK_THRESHOLD = 5.0


async def generate_quality_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    _config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a weekly quality report for the organisation.

    Queries the last 7 days of run data and computes:
      - Total runs (current week)
      - Average check pass rate (current week)
      - Total cost (current week)
      - Week-over-week deltas for each metric

    Returns a structured dict with report data.
    """
    try:
        today = datetime.now(UTC).date()
        current_start = today - timedelta(days=_REPORT_PERIOD_DAYS - 1)
        previous_start = today - timedelta(days=2 * _REPORT_PERIOD_DAYS - 1)
        previous_end = today - timedelta(days=_REPORT_PERIOD_DAYS)

        current_weekly = await _query_weekly_agg(session, org_id, current_start, today)
        previous_weekly = await _query_weekly_agg(session, org_id, previous_start, previous_end)

        current_check = await _query_check_summary(session, org_id, current_start, today)
        previous_check = await _query_check_summary(session, org_id, previous_start, previous_end)

        daily_query = (
            select(
                OrgDailyRunCount.run_date,
                func.sum(OrgDailyRunCount.run_count).label("run_count"),
                func.sum(OrgDailyRunCount.total_spend_usd).label("total_spend"),
            )
            .where(
                OrgDailyRunCount.organisation_id == org_id,
                OrgDailyRunCount.run_date >= current_start,
                # Org-level rows only: the org row already includes team-owned
                # runs (cost_controller writes org row + team breakdown), so
                # summing team rows too would double-count. Matches the
                # summary's _query_weekly_agg scoping.
                org_level_predicate(),
            )
            .group_by(OrgDailyRunCount.run_date)
            .order_by(OrgDailyRunCount.run_date)
        )
        daily_rows = (await session.execute(daily_query)).all()
        daily_map: dict[date, tuple[int, float]] = {}
        for row in daily_rows:
            daily_map[row.run_date] = (
                int(row.run_count) if row.run_count else 0,
                float(row.total_spend) if row.total_spend else 0.0,
            )

        daily_check = await _query_daily_check_rates(session, org_id, current_start, today)
        daily_check_map = {d: round(passed / total * 100, 1) if total > 0 else None for d, total, passed in daily_check}

        trend: list[dict[str, Any]] = []
        for i in range(_REPORT_PERIOD_DAYS):
            d = current_start + timedelta(days=i)
            rc, sp = daily_map.get(d, (0, 0.0))
            trend.append(
                {
                    "date": d.isoformat(),
                    "run_count": rc,
                    "check_pass_rate": daily_check_map.get(d),
                    "token_spend_usd": sp,
                }
            )

        current_runs = current_weekly["run_count"]
        previous_runs = previous_weekly["run_count"]
        current_cost = current_weekly["total_spend"]
        previous_cost = previous_weekly["total_spend"]

        current_avg_rate = current_check["pass_rate"]
        previous_avg_rate = previous_check["pass_rate"]
    except SQLAlchemyError:
        _log.exception("Failed to query report data for org %s", org_id)
        raise
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("Unexpected error generating quality report for org %s", org_id)
        raise

    return {
        "period": {
            "start": current_start.isoformat(),
            "end": today.isoformat(),
            "previous_start": previous_start.isoformat(),
            "previous_end": previous_end.isoformat(),
        },
        "summary": {
            "total_runs": current_runs,
            "avg_check_pass_rate": current_avg_rate,
            "total_cost_usd": current_cost,
        },
        "week_over_week": {
            "runs_delta_pct": _pct_delta(float(current_runs), float(previous_runs)),
            "check_pass_rate_delta_pct": (_pct_delta(current_avg_rate, previous_avg_rate) if current_avg_rate is not None and previous_avg_rate is not None else None),
            "cost_delta_pct": _pct_delta(current_cost, previous_cost),
            "previous_week_runs": previous_runs,
            "previous_week_avg_pass_rate": previous_avg_rate,
            "previous_week_cost_usd": previous_cost,
        },
        "trend": trend,
        "check_breakdown": {
            "current_week": {
                "total_checks": current_check["total_checks"],
                "passed_checks": current_check["passed_checks"],
                "pass_rate": current_avg_rate,
            },
            "previous_week": {
                "total_checks": previous_check["total_checks"],
                "passed_checks": previous_check["passed_checks"],
                "pass_rate": previous_avg_rate,
            },
        },
    }


async def _query_weekly_agg(
    session: AsyncSession,
    org_id: uuid.UUID,
    start: date,
    end: date,
) -> dict[str, Any]:
    q = select(
        func.sum(OrgDailyRunCount.run_count).label("run_count"),
        func.sum(OrgDailyRunCount.total_spend_usd).label("total_spend"),
    ).where(
        OrgDailyRunCount.organisation_id == org_id,
        OrgDailyRunCount.run_date.between(start, end),
        org_level_predicate(),
    )
    result = await session.execute(q)
    row = result.one()
    return {
        "run_count": int(row.run_count) if row.run_count else 0,
        "total_spend": float(row.total_spend) if row.total_spend else 0.0,
    }


def _date_to_dt(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


async def _query_check_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    start: date,
    end: date,
) -> dict[str, Any]:
    start_dt = _date_to_dt(start)
    end_dt = _date_to_dt(end) + timedelta(days=1)
    q = select(
        func.count().label("total_checks"),
        func.sum(case((CheckResult.passed.is_(True), 1), else_=0)).label("passed_checks"),
    ).where(
        CheckResult.organisation_id == org_id,
        CheckResult.evaluated_at >= start_dt,
        CheckResult.evaluated_at < end_dt,
        non_guardrail_check_results_clause(),
    )
    result = await session.execute(q)
    row = result.one()
    total = int(row.total_checks)
    passed = int(row.passed_checks) if row.passed_checks else 0
    return {
        "total_checks": total,
        "passed_checks": passed,
        "pass_rate": round(passed / total * 100, 1) if total > 0 else None,
    }


async def _query_daily_check_rates(
    session: AsyncSession,
    org_id: uuid.UUID,
    start: date,
    end: date,
) -> list[tuple[date, int, int]]:
    start_dt = _date_to_dt(start)
    end_dt = _date_to_dt(end) + timedelta(days=1)
    check_date = func.date(CheckResult.evaluated_at)
    q = (
        select(
            check_date.label("check_date"),
            func.count().label("total"),
            func.sum(case((CheckResult.passed.is_(True), 1), else_=0)).label("passed"),
        )
        .where(
            CheckResult.organisation_id == org_id,
            CheckResult.evaluated_at >= start_dt,
            CheckResult.evaluated_at < end_dt,
            non_guardrail_check_results_clause(),
        )
        .group_by(check_date)
        .order_by(check_date)
    )
    result = await session.execute(q)
    return [(row.check_date, int(row.total), int(row.passed)) for row in result.all()]


def _fmt_pct(value: float | None) -> str:
    return f"{value}%" if value is not None else "\u2014"


def _pct_delta(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return round((current - previous) / previous * 100, 1)


_TREND_UP = "\u2191"
_TREND_DOWN = "\u2193"
_TREND_FLAT = "\u2192"


def _trend_symbol(delta_pct: float | None, *, invert: bool = False) -> str:
    """Return the week-over-week trend arrow for a delta percentage.

    Defaults to "higher is better" semantics: a positive delta renders an up
    arrow, a negative delta a down arrow. When ``invert`` is True the arrow is
    flipped, so a *negative* delta (an improvement for metrics where lower is
    better, e.g. cost) renders an up arrow.
    """
    if delta_pct is None or abs(delta_pct) <= _WEEK_OVER_WEEK_THRESHOLD:
        return _TREND_FLAT
    if invert:
        return _TREND_DOWN if delta_pct > 0 else _TREND_UP
    return _TREND_UP if delta_pct > 0 else _TREND_DOWN


def _format_summary_block(summary: dict[str, Any]) -> dict[str, Any]:
    rate_str = _fmt_pct(summary["avg_check_pass_rate"])
    return {
        "type": "section",
        "fields": [
            {"type": "mrkdwn", "text": f"*Total Runs*\n{summary['total_runs']}"},
            {"type": "mrkdwn", "text": f"*Avg Check Pass Rate*\n{rate_str}"},
            {"type": "mrkdwn", "text": f"*Total Cost*\n${summary['total_cost_usd']:.2f}"},
        ],
    }


def _format_trend_section(wow: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    rate_str = _fmt_pct(summary["avg_check_pass_rate"])
    prev_rate = wow["previous_week_avg_pass_rate"]
    prev_rate_str = _fmt_pct(prev_rate)

    runs_line = f"{_trend_symbol(wow['runs_delta_pct'])} *Runs*: {summary['total_runs']} (prev: {wow['previous_week_runs']}, \u0394 {_fmt_delta(wow['runs_delta_pct'])})"
    check_line = f"{_trend_symbol(wow['check_pass_rate_delta_pct'])} *Check Pass Rate*: {rate_str} (prev: {prev_rate_str}, \u0394 {_fmt_delta(wow['check_pass_rate_delta_pct'])})"
    cost_line = f"{_trend_symbol(wow['cost_delta_pct'], invert=True)} *Cost*: ${summary['total_cost_usd']:.2f} (prev: ${wow['previous_week_cost_usd']:.2f}, \u0394 {_fmt_delta(wow['cost_delta_pct'])})"
    lines = [runs_line, check_line, cost_line]
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Week-over-Week Deltas*\n" + "\n".join(lines)},
    }


def _fmt_delta(delta_pct: float | None) -> str:
    if delta_pct is None:
        return "N/A"
    return f"{delta_pct:+.1f}%"


def _format_check_breakdown(check_bd: dict[str, Any]) -> dict[str, Any]:
    cw = check_bd["current_week"]
    pw = check_bd["previous_week"]
    cw_rate = _fmt_pct(cw["pass_rate"])
    pw_rate = _fmt_pct(pw["pass_rate"])
    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (f"*Check Breakdown*\n\u2022 This week: {cw['passed_checks']}/{cw['total_checks']} passed ({cw_rate})\n\u2022 Last week: {pw['passed_checks']}/{pw['total_checks']} passed ({pw_rate})"),
        },
    }


def _format_trend_block(trend: list[dict[str, Any]]) -> dict[str, Any]:
    lines = ["*Daily Trend (last 7 days)*"]
    for entry in trend:
        rate_str = _fmt_pct(entry["check_pass_rate"])
        lines.append(f"\u2022 {entry['date']}: {entry['run_count']} runs, {rate_str} pass, ${entry['token_spend_usd']:.2f}")
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "\n".join(lines)},
    }


def format_slack_message(report: dict[str, Any]) -> str:
    """Format a quality report as Slack blocks JSON.

    Returns a JSON string suitable for use as the ``blocks`` field in
    a Slack webhook payload (``{"blocks": <result>}``).
    """
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Weekly Quality Report"},
        },
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"Period: {report['period']['start']} \u2192 {report['period']['end']}"}],
        },
        {"type": "divider"},
        _format_summary_block(report["summary"]),
        {"type": "divider"},
        _format_trend_section(report["week_over_week"], report["summary"]),
        {"type": "divider"},
        _format_check_breakdown(report["check_breakdown"]),
        {"type": "divider"},
        _format_trend_block(report["trend"]),
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Generated by Farna Control Quality Report"}],
        },
    ]
    return json.dumps(blocks)


async def deliver_quality_report(
    report_data: dict[str, Any] | str,
    recipient_config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Deliver a formatted quality report to Slack webhook URLs.

    Accepts either a raw report dict (from ``generate_quality_report``) or a
    pre-formatted JSON string (when called via the scheduler's formatter
    pipeline). Handles both cases transparently.

    Args:
        report_data: The report dict from ``generate_quality_report`` or a
            pre-formatted Slack blocks JSON string.
        recipient_config: Config dict with ``webhook_urls`` list.

    Returns a list of delivery results with keys: url, status, status_code, error.

    Optional ``recipient_config`` keys:
      - ``signing_secret``: when set, the payload is HMAC-SHA256 signed and the
        signature sent as ``X-Farna-Control-Signature`` (PRD 8.11 webhook signing).
      - ``timeout``: per-request timeout in seconds (default 30s).

    """
    slack_blocks_str = report_data if isinstance(report_data, str) else format_slack_message(report_data)
    payload = {"blocks": json.loads(slack_blocks_str)}
    return await _deliver_to_urls(
        recipient_config.get("webhook_urls", []),
        payload,
        signing_secret=recipient_config.get("signing_secret"),
        request_timeout=recipient_config.get("timeout"),
    )
