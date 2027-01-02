"""Check quality regression detection.

Compares pass rates between a recent window and a baseline window
for each check definition, flagging significant drops.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine.okr import TrendDirection

_log = logging.getLogger(__name__)


VALID_TRENDS = frozenset(get_args(TrendDirection))


@dataclass
class RegressionAlert:
    """Alert for a single check whose pass rate dropped significantly."""

    check_id: UUID
    check_name: str
    prev_pass_rate: float
    current_pass_rate: float
    drop_pct: float
    trend: str  # "declining" | "stable" | "improving"
    affected_run_ids: list[UUID] = field(default_factory=list)
    check_definition_version: int | None = None
    question_set_hash: str | None = None
    recent_error_count: int = 0
    baseline_error_count: int = 0


def _classify_trend(drop: float, threshold: float) -> str:
    """Classify a pass-rate delta as ``declining``, ``improving`` or ``stable``."""
    if drop > threshold:
        return "declining"
    if drop < -threshold:
        return "improving"
    return "stable"


def _build_alert(
    *,
    check_id: UUID,
    check_name: str,
    prev_pass_rate: float,
    current_pass_rate: float,
    trend: str,
    affected_run_ids: list[UUID],
    check_definition_version: int | None = None,
    question_set_hash: str | None = None,
    recent_error_count: int = 0,
    baseline_error_count: int = 0,
) -> RegressionAlert:
    """Build a ``RegressionAlert``, rounding rates and the drop to 4 decimals."""
    return RegressionAlert(
        check_id=check_id,
        check_name=check_name,
        prev_pass_rate=round(prev_pass_rate, 4),
        current_pass_rate=round(current_pass_rate, 4),
        drop_pct=round(prev_pass_rate - current_pass_rate, 4),
        trend=trend,
        affected_run_ids=affected_run_ids,
        check_definition_version=check_definition_version,
        question_set_hash=question_set_hash,
        recent_error_count=recent_error_count,
        baseline_error_count=baseline_error_count,
    )


def _validate_regression_inputs(
    days: int,
    threshold: float,
    recent_window_ratio: float,
    trend: str | None,
    group_by: str,
) -> None:
    """Validate the regression-detection inputs, raising ``ValueError`` on any violation."""
    if days < 1:
        raise ValueError(f"days must be >= 1, got {days}")
    if threshold < 0:
        raise ValueError(f"threshold must be >= 0, got {threshold}")
    if not 0 < recent_window_ratio <= 1.0:
        raise ValueError(f"recent_window_ratio must be > 0 and <= 1.0, got {recent_window_ratio}")
    if trend is not None and trend not in VALID_TRENDS:
        raise ValueError(f"trend must be one of {sorted(VALID_TRENDS)}, got {trend!r}")
    if group_by not in ("check_id", "suite_id"):
        raise ValueError(f"group_by must be 'check_id' or 'suite_id', got {group_by!r}")


def _regression_window_bounds(days: int, recent_window_ratio: float) -> tuple[datetime, datetime]:
    """Resolve the (baseline_start, recent_start) clock windows for the lookback period."""
    now = datetime.now(UTC)
    recent_window_days = max(int(days * recent_window_ratio), 1)
    if recent_window_days >= days:
        recent_window_days = max(days // 2, 1)
    baseline_start = now - timedelta(days=days)
    recent_start = now - timedelta(days=recent_window_days)
    return baseline_start, recent_start


async def _fetch_regression_rows(
    session: AsyncSession,
    org_id: UUID,
    days: int,
    baseline_start: datetime,
    recent_start: datetime,
    pipeline_id: UUID | None,
) -> Sequence[Any]:
    """Execute the clock-window regression query, logging and re-raising DB errors.

    The ``pipeline_id`` bound parameter is used in a raw ``IS NULL OR ...`` arm.
    asyncpg cannot infer an untyped parameter's type there, so binding
    ``pipeline_id=None`` raised ``AmbiguousParameterError`` (SQLSTATE 42P18),
    which SQLAlchemy maps to ``ProgrammingError``; the route then answered 501
    "migrations required" after a long prepare/retry (the authenticated fuzz's
    15s timeout, and the stalled worker that timed out concurrent admin GETs).
    The explicit ``CAST(:pipeline_id AS uuid)`` pins the parameter type so the
    same statement serves both the filtered and unfiltered cases.
    """
    try:
        q = text("""
            SELECT
                er.check_id,
                MAX(ed.name)          AS check_name,
                er.check_definition_version,
                er.question_set_hash,
                SUM(CASE WHEN er.evaluated_at >= :recent_start AND er.outcome IS DISTINCT FROM 'error' THEN 1 ELSE 0 END)
                                       AS recent_total,
                SUM(CASE WHEN er.evaluated_at >= :recent_start AND er.outcome IS DISTINCT FROM 'error' AND er.passed THEN 1 ELSE 0 END)
                                       AS recent_passed,
                SUM(CASE WHEN er.evaluated_at >= :recent_start AND er.outcome = 'error' THEN 1 ELSE 0 END)
                                       AS recent_error_count,
                SUM(CASE WHEN er.evaluated_at < :recent_start AND er.outcome IS DISTINCT FROM 'error' THEN 1 ELSE 0 END)
                                       AS baseline_total,
                SUM(CASE WHEN er.evaluated_at < :recent_start AND er.outcome IS DISTINCT FROM 'error' AND er.passed THEN 1 ELSE 0 END)
                                       AS baseline_passed,
                SUM(CASE WHEN er.evaluated_at < :recent_start AND er.outcome = 'error' THEN 1 ELSE 0 END)
                                       AS baseline_error_count,
                ARRAY_AGG(er.run_id) FILTER (
                    WHERE er.evaluated_at >= :recent_start AND NOT er.passed AND er.outcome IS DISTINCT FROM 'error'
                )                      AS affected_run_ids
            FROM check_results er
            JOIN checks ed ON ed.id = er.check_id
            JOIN runs r ON r.id = er.run_id
            WHERE er.organisation_id = :org_id
              AND ed.organisation_id = :org_id
              AND ed.check_type != 'guardrail'
              AND er.evaluated_at >= :baseline_start
              AND (CAST(:pipeline_id AS uuid) IS NULL OR r.pipeline_id = CAST(:pipeline_id AS uuid))
            GROUP BY er.check_id, er.check_definition_version, er.question_set_hash
        """)

        return (
            await session.execute(
                q,
                {
                    "org_id": org_id,
                    "baseline_start": baseline_start,
                    "recent_start": recent_start,
                    "pipeline_id": pipeline_id,
                },
            )
        ).all()
    except TimeoutError:
        _log.exception("Regression detection query timed out for org %s (days=%s)", org_id, days)
        raise
    except SQLAlchemyError:
        _log.exception("Regression detection DB error for org %s (days=%s)", org_id, days)
        raise


def _window_regression_alerts(
    rows: Sequence[Any],
    threshold: float,
    trend: str | None,
) -> list[RegressionAlert]:
    """Build alerts from the clock-window query rows, honouring the trend filter."""
    alerts: list[RegressionAlert] = []
    for row in rows:
        recent_total: int = row.recent_total or 0
        recent_passed: int = row.recent_passed or 0
        baseline_total: int = row.baseline_total or 0
        baseline_passed: int = row.baseline_passed or 0

        if recent_total == 0 or baseline_total == 0:
            _log.info(
                "Skipping check %s (%s) — insufficient data for regression check (recent=%s, baseline=%s)",
                row.check_id,
                row.check_name,
                recent_total,
                baseline_total,
            )
            continue

        current_pass_rate = recent_passed / recent_total
        prev_pass_rate = baseline_passed / baseline_total
        drop = prev_pass_rate - current_pass_rate

        trend_label = _classify_trend(drop, threshold)
        if trend is not None and trend_label != trend:
            continue
        alerts.append(
            _build_alert(
                check_id=row.check_id,
                check_name=row.check_name,
                prev_pass_rate=prev_pass_rate,
                current_pass_rate=current_pass_rate,
                trend=trend_label,
                affected_run_ids=list(row.affected_run_ids or []),
                check_definition_version=getattr(row, "check_definition_version", None),
                question_set_hash=getattr(row, "question_set_hash", None),
                recent_error_count=getattr(row, "recent_error_count", 0) or 0,
                baseline_error_count=getattr(row, "baseline_error_count", 0) or 0,
            ),
        )

    return alerts


async def detect_regressions(
    session: AsyncSession,
    org_id: UUID,
    days: int = 7,
    threshold: float = 0.15,
    recent_window_ratio: float = 0.25,
    pipeline_id: UUID | None = None,
    trend: str | None = None,
    *,
    group_by: Literal["check_id", "suite_id"] = "check_id",
    current_run_ids: Sequence[UUID] | None = None,
    baseline_run_ids: Sequence[UUID] | None = None,
    check_type: str | None = None,
    relative_threshold: float | None = None,
) -> list[RegressionAlert]:
    """Detect pass-rate regressions by comparing recent vs baseline windows.

    The lookback period is split into a *baseline* window (earlier portion)
    and a *recent* window (last ``max(int(days * recent_window_ratio), 1)``
    days, default 25% of the lookback).  Alerts are emitted for checks whose
    pass rate dropped by at least *threshold*.

    Args:
        session: Async DB session.
        org_id: Organisation to scope the query.
        days: Total lookback period in days.
        threshold: Minimum absolute drop (as a fraction, e.g. ``0.15``)
            to trigger an alert.
        recent_window_ratio: Fraction of the lookback period used as the
            "recent" window (must be ``> 0`` and ``<= 1.0``).  Defaults to
            ``0.25`` (i.e. the legacy ``max(days // 4, 1)`` behaviour).
        pipeline_id: Optional pipeline to scope results to. When given, only
            check results from runs of that pipeline are considered.
        trend: Optional trend filter — one of ``declining``, ``stable`` or
            ``improving``. When given, only alerts with that trend are
            returned (e.g. ``declining`` reduces noise to true regressions).
        group_by: Comparison axis. ``"check_id"`` (the default) compares the
            recent window against a baseline window keyed by the lookback clock.
            ``"suite_id"`` compares an explicit current run against an explicit
            baseline run (the CheckSuiteRun path) — see ``current_run_ids`` /
            ``baseline_run_ids``. The default value preserves the legacy
            byte-for-byte behaviour.
        current_run_ids: CheckSuiteRun path only. The run(s) whose outcomes are the
            "current" pass rate. Ignored (and required to be None) in the
            default ``check_id`` mode.
        baseline_run_ids: CheckSuiteRun path only. The same-tuple run(s) whose
            outcomes are the baseline pass rate. When empty/None the comparison
            is skipped (no prior completed run).
        check_type: CheckSuiteRun path only. Restrict the comparison to a single
            ``check_type`` so pass rates are never cross-aggregated across
            differing check types.
        relative_threshold: CheckSuiteRun path only. When set, an alert fires only
            when BOTH the absolute drop exceeds ``threshold`` AND the relative
            drop (``drop / prev_pass_rate``) exceeds ``relative_threshold``.

    Returns:
        List of ``RegressionAlert`` for checks with significant drops.

    """
    _validate_regression_inputs(days, threshold, recent_window_ratio, trend, group_by)

    # CheckSuiteRun comparison path: explicit current vs baseline run comparison,
    # grouped per check_id, scoped to the supplied run ids. Distinct from the
    # legacy clock-window path (below) which for example call sites must remain
    # byte-identical.
    if group_by == "suite_id":
        return await _detect_regressions_grouped(session, org_id, threshold, trend, current_run_ids, baseline_run_ids, check_type, relative_threshold)

    baseline_start, recent_start = _regression_window_bounds(days, recent_window_ratio)
    rows = await _fetch_regression_rows(session, org_id, days, baseline_start, recent_start, pipeline_id)
    return _window_regression_alerts(rows, threshold, trend)


async def _fetch_grouped_regression_rows(
    session: AsyncSession,
    org_id: UUID,
    current_ids: list[str],
    baseline_ids: list[str],
    all_ids: list[str],
    check_type: str | None,
) -> Sequence[Any]:
    """Execute the CheckSuiteRun comparison query, logging and re-raising DB errors."""
    try:
        q = text("""
            SELECT
                er.check_id,
                MAX(ed.name) AS check_name,
                ed.check_type AS check_type,
                er.check_definition_version,
                er.question_set_hash,
                SUM(CASE WHEN er.suite_run_id = ANY(:current_ids) AND er.outcome IS DISTINCT FROM 'error' THEN 1 ELSE 0 END)  AS current_total,
                SUM(
                    CASE WHEN er.suite_run_id = ANY(:current_ids) AND er.outcome IS DISTINCT FROM 'error' AND er.passed THEN 1 ELSE 0 END
                ) AS current_passed,
                SUM(CASE WHEN er.suite_run_id = ANY(:current_ids) AND er.outcome = 'error' THEN 1 ELSE 0 END)
                    AS current_error_count,
                SUM(CASE WHEN er.suite_run_id = ANY(:baseline_ids) AND er.outcome IS DISTINCT FROM 'error' THEN 1 ELSE 0 END) AS baseline_total,
                SUM(
                    CASE WHEN er.suite_run_id = ANY(:baseline_ids) AND er.outcome IS DISTINCT FROM 'error' AND er.passed THEN 1 ELSE 0 END
                ) AS baseline_passed,
                SUM(CASE WHEN er.suite_run_id = ANY(:baseline_ids) AND er.outcome = 'error' THEN 1 ELSE 0 END)
                    AS baseline_error_count
            FROM check_results er
            JOIN checks ed ON ed.id = er.check_id
            WHERE er.organisation_id = :org_id
              AND ed.organisation_id = :org_id
              AND ed.check_type != 'guardrail'
              AND er.suite_run_id = ANY(:all_ids)
              AND (:check_type IS NULL OR ed.check_type = :check_type)
            GROUP BY er.check_id, ed.check_type, er.check_definition_version, er.question_set_hash
        """)
        return (
            await session.execute(
                q,
                {
                    "org_id": org_id,
                    "current_ids": current_ids,
                    "baseline_ids": baseline_ids,
                    "all_ids": all_ids,
                    "check_type": check_type,
                },
            )
        ).all()
    except TimeoutError:
        _log.exception("Grouped regression detection query timed out for org %s", org_id)
        raise
    except SQLAlchemyError:
        _log.exception("Grouped regression detection DB error for org %s", org_id)
        raise


def _exceeds_regression_threshold(
    drop: float,
    prev_pass_rate: float,
    threshold: float,
    relative_threshold: float | None,
) -> bool:
    """Return ``True`` when the drop exceeds the absolute (and optional relative) threshold."""
    exceeded = drop > threshold
    if exceeded and relative_threshold is not None:
        relative_drop = drop / prev_pass_rate if prev_pass_rate > 0 else 0.0
        exceeded = relative_drop > relative_threshold
    return exceeded


def _grouped_regression_alerts(
    rows: Sequence[Any],
    threshold: float,
    relative_threshold: float | None,
    trend: str | None,
    current_ids: list[str],
) -> list[RegressionAlert]:
    """Build CheckSuiteRun-path alerts from the grouped query rows (detector semantics)."""
    alerts: list[RegressionAlert] = []
    for row in rows:
        current_total: int = row.current_total or 0
        current_passed: int = row.current_passed or 0
        baseline_total: int = row.baseline_total or 0
        baseline_passed: int = row.baseline_passed or 0
        if current_total == 0 or baseline_total == 0:
            continue

        current_pass_rate = current_passed / current_total
        prev_pass_rate = baseline_passed / baseline_total
        drop = prev_pass_rate - current_pass_rate

        if not _exceeds_regression_threshold(drop, prev_pass_rate, threshold, relative_threshold):
            continue

        # The CheckSuiteRun path is a *detector*: only a true regression (drop past
        # the thresholds) yields an alert, so ``bool(alerts)`` is a clean
        # regression flag. The default window path (above) intentionally keeps
        # its legacy behaviour of reporting the full trend readout.
        if trend is not None and trend != "declining":
            continue
        alerts.append(
            _build_alert(
                check_id=row.check_id,
                check_name=row.check_name,
                prev_pass_rate=prev_pass_rate,
                current_pass_rate=current_pass_rate,
                trend="declining",
                affected_run_ids=[UUID(x) for x in current_ids],
                check_definition_version=getattr(row, "check_definition_version", None),
                question_set_hash=getattr(row, "question_set_hash", None),
                recent_error_count=getattr(row, "current_error_count", 0) or 0,
                baseline_error_count=getattr(row, "baseline_error_count", 0) or 0,
            ),
        )

    return alerts


async def _detect_regressions_grouped(
    session: AsyncSession,
    org_id: UUID,
    threshold: float,
    trend: str | None,
    current_run_ids: Sequence[UUID] | None,
    baseline_run_ids: Sequence[UUID] | None,
    check_type: str | None,
    relative_threshold: float | None,
) -> list[RegressionAlert]:
    """Compare an explicit current run against a baseline run, grouped per check.

    Both ``current_run_ids`` and ``baseline_run_ids`` reference rows in
    ``check_results.suite_run_id``. Pass rates for the current and baseline runs
    are computed independently per ``check_id``; a regression fires only when the
    absolute drop (and, when ``relative_threshold`` is set, the relative drop)
    exceeds the configured thresholds. Scoped strictly to ``org_id`` so a
    cross-org run can never be selected as a baseline.
    """
    current_ids = [str(r) for r in (current_run_ids or [])]
    baseline_ids = [str(r) for r in (baseline_run_ids or [])]
    if not current_ids:
        return []
    all_ids = current_ids + baseline_ids
    if not all_ids:
        return []

    rows = await _fetch_grouped_regression_rows(session, org_id, current_ids, baseline_ids, all_ids, check_type)
    return _grouped_regression_alerts(rows, threshold, relative_threshold, trend, current_ids)
