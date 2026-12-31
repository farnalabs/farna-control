"""GET /api/v1/dashboard/summary — org-level dashboard widgets.

Supports an optional ``days`` query param (1..90) that makes the stat
numbers period-scoped: an additive ``period`` block with ``{current, previous,
delta_pct}`` per metric, computed from ``run_daily_facts`` (count/status/tokens/
success/duration), the ``org_daily_run_counts`` ledger (spend) and
``check_results`` (check pass rate). When ``days`` is omitted the response is
unchanged (all-time scalars) — non-breaking for existing consumers.

The period block is gated on the ``analytics_page`` feature flag (FAR-92):
when the flag is off the endpoint keeps the legacy all-time shape (``days``
is ignored, no ``period`` block) and the summary cache is flag-scoped so a
flag-off response is never served to a flag-on caller.
"""

import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import status as http_status  # nosemgrep: loopvar-shadows-import
from redis.asyncio import Redis
from sqlalchemy import Date, and_, case, cast, func, select
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_FEATURE_NOT_AVAILABLE
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import get_db_session, get_plan_context, require_permission
from farna.auth.jwt import TenantPrincipal
from farna.connectors._safe_int import safe_int as _safe_int
from farna.core.analytics import compute_delta
from farna.core.analytics.facts_window import facts_window as _facts_window
from farna.core.assistant.config_service import AssistantConfigService
from farna.core.feature_flags import PlanContext
from farna.core.run_provenance import run_provenance_fields
from farna.db.crud.check_run import non_guardrail_check_results_clause, non_guardrail_rows_clause
from farna.db.crud.daily_run_count import org_level_predicate
from farna.db.models.check_result import CheckResult
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.feedback_record import FeedbackRecord
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.run_daily_facts import RunDailyFact
from farna.db.models.team import Team
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.lifecycle import (
    ACTIVE_RUN_STATUSES,
    PARKED_STATUSES,
    QUEUED_STATUSES,
    STATUS_AWAITING_HUMAN,
    SUCCESS_STATUSES,
    TERMINAL_STATUSES,
)
from farna.settings import get_settings

_MSG_DATABASE_TEMPORARILY_UNAVAILABLE = "The database is temporarily unavailable."
_CODE_DASHBOARD_DAILY_RUN_COUNTS = "dashboard.daily_run_counts"

_CODE_DASHBOARD_DASHBOARD_SUMMARY = "dashboard.dashboard_summary"
_CODE_DASHBOARD_DASHBOARD_TRENDS = "dashboard.dashboard_trends"


_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])


def _safe_float(value: object, default: float = 0.0) -> float:
    """Convert *value* to float, returning *default* for None, NaN, or conversion error."""
    if not isinstance(value, (int, float, str, bytes, bytearray, Decimal)):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_TRACKED_STATUSES = ("running", "awaiting_human", "failed", "idle")

# ``idle`` is the dashboard's "waiting, not executing" bucket: the lifecycle's
# non-executing statuses (``queued`` + ``parked``), minus the ones this view
# already surfaces as their own card (``awaiting_human``). Derived from
# ``farna.lifecycle`` — never hand-listed — so a status added to the table (or
# moved between classes) cannot silently drop out of, or leak into, this
# projection.
#
# Why each member:
# * ``pending`` — admitted, not yet claimed: no PIPELINE slot, no card.
# * ``hitl_parked`` (qa F11) — the awaiting_human state after gate expiry; it
#   holds no PIPELINE slot (FAR-604 D1) and has no card of its own, so it folds
#   here instead of vanishing from every per-status view and the team totals.
#
# Why ``claimed`` is NOT a member: it is ``in_flight`` (``PIPELINE_CAPACITY_
# STATUSES``) — a reviewer holds the gate and the committed decision resumes
# straight into execution, so it holds its slot. It is counted as its own status
# (and therefore in ``total_runs``) rather than as idle work.
# Why ``unknown`` is NOT a member: it is ``recovering`` — it still holds its
# slot and is an incident to reconcile, not idle capacity.
# ``waiting_for_lock`` was excised in migration 0074/0075 (rows backfilled to
# ``pending``), so it cannot appear here.
_IDLE_STATUSES: tuple[str, ...] = tuple(sorted((QUEUED_STATUSES | PARKED_STATUSES) - {STATUS_AWAITING_HUMAN}))

# Allowed rolling-window sizes for the period-scoped summary (FAR-92) — any
# 1..90 (matching /trends ge=1, le=90); enforced by the Query params and the
# handler guard below.
_DASHBOARD_CACHE_TTL = 60  # seconds — dashboard summary cached via Redis


def _dashboard_cache_key(org_id: str, days: int | None, analytics_enabled: bool) -> str:
    """Cache key — flag-scoped (FAR-92) so a flag-off (legacy all-time)
    response is never served to a flag-on caller and vice versa."""
    flag = "1" if analytics_enabled else "0"
    if days is None:
        return f"dashboard:summary:{org_id}:{flag}"
    return f"dashboard:summary:{org_id}:{days}:{flag}"


async def _get_cached_dashboard(org_id: str, days: int | None = None, analytics_enabled: bool = True) -> dict[str, Any] | None:
    """Read cached dashboard summary from Redis."""
    settings = get_settings()
    redis: Redis | None = None
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
        key = _dashboard_cache_key(org_id, days, analytics_enabled)
        cached = await redis.get(key)
        if cached:
            cached_data: dict[str, Any] = json.loads(cached)
            return cached_data
    except Exception:
        _log.warning("dashboard.cache_read_failed", exc_info=True)
    finally:
        if redis is not None:
            await redis.aclose()
    return None


async def _set_cached_dashboard(org_id: str, data: dict[str, Any], days: int | None = None, analytics_enabled: bool = True) -> None:
    """Write dashboard summary to Redis cache."""
    settings = get_settings()
    redis: Redis | None = None
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2.0, socket_timeout=2.0)
        key = _dashboard_cache_key(org_id, days, analytics_enabled)
        await redis.setex(key, _DASHBOARD_CACHE_TTL, json.dumps(data, default=str))
    except Exception:
        _log.warning("dashboard.cache_write_failed", exc_info=True)
    finally:
        if redis is not None:
            await redis.aclose()


def _period_metric(current: float | None, previous: float | None) -> dict[str, Any]:
    """``{current, previous, delta_pct}`` for one period-scoped metric.

    ``delta_pct`` is null when the previous window is zero/absent (no baseline),
    when the current window has no data, or when both are zero — see
    ``compute_delta``.
    """
    if current is None:
        # No current-window data → no baseline comparison (delta undefined).
        return {"current": None, "previous": previous, "delta_pct": None}
    return {
        "current": current,
        "previous": previous,
        "delta_pct": compute_delta(previous, current),
    }


async def _facts_status_counts(
    session: AsyncSession,
    org_id: uuid.UUID,
    start_date: date,
    end_date: date,
) -> dict[str, int]:
    """Facts count grouped by status for one ``run_date`` window."""
    rows = (
        await session.execute(
            select(RunDailyFact.status, func.count().label("cnt"))
            .where(
                RunDailyFact.organisation_id == org_id,
                RunDailyFact.run_date >= start_date,
                RunDailyFact.run_date < end_date,
            )
            .group_by(RunDailyFact.status)
        )
    ).all()
    return {row.status: _safe_int(row.cnt) for row in rows}


async def _ledger_spend_window(
    session: AsyncSession,
    org_id: uuid.UUID,
    start_date: date,
    end_date: date,
) -> float:
    """Org-level ledger spend (``team_id IS NULL`` row) summed over one window."""
    total = (
        await session.execute(
            select(func.sum(OrgDailyRunCount.total_spend_usd)).where(
                OrgDailyRunCount.organisation_id == org_id,
                org_level_predicate(),
                OrgDailyRunCount.run_date >= start_date,
                OrgDailyRunCount.run_date < end_date,
            )
        )
    ).scalar_one()
    return float(total) if total is not None else 0.0


async def _check_rate_window(
    session: AsyncSession,
    org_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> float | None:
    """Check pass rate (percent) over one window — the series /trends uses."""
    row = (
        await session.execute(
            select(
                func.count().label("total"),
                func.sum(case((CheckResult.passed.is_(True), 1), else_=0)).label("passed"),
            ).where(
                CheckResult.organisation_id == org_id,
                CheckResult.evaluated_at >= window_start,
                CheckResult.evaluated_at < window_end,
                non_guardrail_check_results_clause(),
            )
        )
    ).one()
    total = int(row.total) if row.total is not None else 0
    passed = int(row.passed) if row.passed is not None else 0
    return round(passed / total * 100, 1) if total > 0 else None


async def _compute_period_metrics(
    session: AsyncSession,
    org_id: uuid.UUID,
    days: int,
) -> dict[str, Any]:
    """Period-scoped metrics with same-source/same-window value AND arrow.

    The current window is the trailing ``days`` day-bucket period ending today
    (exclusive): ``[today - days, today)``; the previous window is the
    immediately-preceding equal-length period ``[today - 2*days, today - days)``.
    Facts and status counts filter on ``run_date`` (the day-level bucket key),
    matching the spend ledger; check pass rate keeps a ``now``-based rolling
    window on ``evaluated_at`` (a timestamp, not a day bucket). Every metric
    compares the same source over the same window so the value and its trend
    arrow are always consistent.
    """
    today = datetime.now(UTC).date()
    current_start = today - timedelta(days=days)
    current_end = today
    prev_start = today - timedelta(days=2 * days)
    prev_end = today - timedelta(days=days)

    current_facts = await _facts_window(session, org_id, current_start, current_end)
    previous_facts = await _facts_window(session, org_id, prev_start, prev_end)

    current_status = await _facts_status_counts(session, org_id, current_start, current_end)
    previous_status = await _facts_status_counts(session, org_id, prev_start, prev_end)

    current_spend = await _ledger_spend_window(session, org_id, current_start, current_end)
    previous_spend = await _ledger_spend_window(session, org_id, prev_start, prev_end)

    now = datetime.now(UTC)
    current_check = await _check_rate_window(session, org_id, now - timedelta(days=days), now)
    previous_check = await _check_rate_window(session, org_id, now - timedelta(days=2 * days), now - timedelta(days=days))

    status_metrics = {run_status: _period_metric(current_status.get(run_status, 0), previous_status.get(run_status, 0)) for run_status in _TRACKED_STATUSES}

    return {
        "days": days,
        "metrics": {
            "total_runs": _period_metric(current_facts["total_runs"], previous_facts["total_runs"]),
            "active_pipelines": _period_metric(current_facts["active_pipelines"], previous_facts["active_pipelines"]),
            "run_counts_by_status": status_metrics,
            "tokens": _period_metric(current_facts["tokens"], previous_facts["tokens"]),
            "success_rate": _period_metric(current_facts["success_rate"], previous_facts["success_rate"]),
            "avg_duration_ms": _period_metric(current_facts["avg_duration_ms"], previous_facts["avg_duration_ms"]),
            "check_pass_rate": _period_metric(current_check, previous_check),
            "spend": _period_metric(current_spend, previous_spend),
        },
    }


async def _count_active_pipelines(session: AsyncSession, org_id: uuid.UUID) -> int:
    count_query = (
        select(func.count())
        .select_from(Pipeline)
        .where(
            Pipeline.organisation_id == org_id,
            Pipeline.archived_at.is_(None),
            Pipeline.deleted_at.is_(None),
        )
    )
    return (await session.execute(count_query)).scalar_one() or 0


async def _load_status_counts(session: AsyncSession, org_id: uuid.UUID) -> dict[str, int]:
    status_count_query = (
        select(
            Run.status,
            func.count().label("cnt"),
        )
        .select_from(Run)
        .join(Pipeline, Run.pipeline_id == Pipeline.id)
        .where(
            Run.organisation_id == org_id,
            Pipeline.deleted_at.is_(None),
        )
        .group_by(Run.status)
    )
    status_count_rows = (await session.execute(status_count_query)).all()
    status_counts = {row.status: _safe_int(row.cnt) for row in status_count_rows}
    for tracked_status in _TRACKED_STATUSES:
        status_counts.setdefault(tracked_status, 0)
    idle_count = sum(status_counts.get(s, 0) for s in _IDLE_STATUSES)
    status_counts["idle"] = idle_count
    return status_counts


async def _load_teams(session: AsyncSession, org_id: uuid.UUID) -> list[Team]:
    teams_result = await session.execute(select(Team).where(Team.organisation_id == org_id, Team.deleted_at.is_(None)).order_by(Team.name))
    return list(teams_result.scalars().all())


async def _load_team_metrics(
    session: AsyncSession,
    org_id: uuid.UUID,
    teams: list[Team],
) -> list[dict[str, Any]]:
    """Build per-team run count / active-pipeline metrics for the summary."""
    team_run_query = (
        select(
            Run.owner_team_id,
            Run.status,
            func.count().label("cnt"),
        )
        .select_from(Run)
        .join(Pipeline, Run.pipeline_id == Pipeline.id)
        .where(
            Run.organisation_id == org_id,
            Run.owner_team_id.is_not(None),
            Pipeline.deleted_at.is_(None),
        )
        .group_by(Run.owner_team_id, Run.status)
    )
    team_run_rows = (await session.execute(team_run_query)).all()

    team_pipeline_query = (
        select(
            Run.owner_team_id,
            func.count(func.distinct(Run.pipeline_id)).label("pipeline_cnt"),
        )
        .select_from(Run)
        .join(Pipeline, Run.pipeline_id == Pipeline.id)
        .where(
            Run.organisation_id == org_id,
            Run.owner_team_id.is_not(None),
            Pipeline.deleted_at.is_(None),
        )
        .group_by(Run.owner_team_id)
    )
    team_pipeline_rows = (await session.execute(team_pipeline_query)).all()

    team_run_data: dict[str, dict[str, int]] = {}
    for tr_row in team_run_rows:
        tid = str(tr_row.owner_team_id)
        team_run_data.setdefault(tid, {})[tr_row.status] = _safe_int(tr_row.cnt)

    team_pipeline_data = {str(tp_row.owner_team_id): int(tp_row.pipeline_cnt) for tp_row in team_pipeline_rows}

    team_metrics: list[dict[str, Any]] = []
    for team in teams:
        tid = str(team.id)
        run_data = team_run_data.get(tid, {})
        completed = sum(run_data.get(s, 0) for s in SUCCESS_STATUSES)
        idle = sum(run_data.get(s, 0) for s in _IDLE_STATUSES)
        team_total = sum(run_data.values())
        team_statuses = {s: run_data.get(s, 0) for s in _TRACKED_STATUSES}
        team_statuses["completed"] = completed
        team_statuses["idle"] = idle
        for status in ACTIVE_RUN_STATUSES | TERMINAL_STATUSES:
            team_statuses.setdefault(status, run_data.get(status, 0))

        team_metrics.append(
            {
                "id": tid,
                "name": team.name,
                "total_runs": team_total,
                "completed_runs": completed,
                "active_pipelines": team_pipeline_data.get(tid, 0),
                "run_counts_by_status": team_statuses,
            }
        )
    return team_metrics


def _row_error_count(row: Any) -> int:
    """Read a row's error_count only when it is a real number (not a mock)."""
    raw = getattr(row, "error_count", 0)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    return int(raw)


async def _load_check_stats(
    session: AsyncSession,
    org_id: uuid.UUID,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Load check pass-rate aggregates (overall, per pipeline, per team+pipeline).

    Returns ``(check_pass_rate, per_team_check)`` where ``per_team_check`` holds the
    aggregated check stats keyed by team id (used to enrich team metrics).
    """
    not_error = CheckResult.outcome.is_distinct_from("error")
    check_totals_query = (
        select(
            func.sum(case((not_error, 1), else_=0)).label("total"),
            func.sum(case((and_(not_error, CheckResult.passed.is_(True)), 1), else_=0)).label("passed"),
            func.sum(case((CheckResult.outcome == "error", 1), else_=0)).label("error_count"),
        )
        .select_from(CheckResult)
        .where(
            CheckResult.organisation_id == org_id,
            non_guardrail_rows_clause(),
        )
    )
    check_totals_row = (await session.execute(check_totals_query)).one()
    check_total = int(check_totals_row.total) if check_totals_row.total is not None else 0
    check_passed = int(check_totals_row.passed) if check_totals_row.passed is not None else 0
    check_error_count = _row_error_count(check_totals_row)

    # Superset query: per-team-pipeline check breakdown; derive per-team and per-pipeline client-side
    per_team_pipeline_query = (
        select(
            Run.owner_team_id,
            Run.pipeline_id,
            func.sum(case((not_error, 1), else_=0)).label("total"),
            func.sum(case((and_(not_error, CheckResult.passed.is_(True)), 1), else_=0)).label("passed"),
            func.sum(case((CheckResult.outcome == "error", 1), else_=0)).label("error_count"),
        )
        .select_from(CheckResult)
        .join(Run, CheckResult.run_id == Run.id)
        .where(
            CheckResult.organisation_id == org_id,
            Run.owner_team_id.is_not(None),
            non_guardrail_rows_clause(),
        )
        .group_by(Run.owner_team_id, Run.pipeline_id)
    )
    per_team_pipeline_rows = (await session.execute(per_team_pipeline_query)).all()
    per_team_pipeline: dict[str, dict[str, dict[str, Any]]] = {}
    per_team_check: dict[str, dict[str, Any]] = {}
    per_pipeline: dict[str, dict[str, Any]] = {}
    for row in per_team_pipeline_rows:
        team_id = str(row.owner_team_id)
        pipeline_id = str(row.pipeline_id)
        total = int(row.total)
        passed = int(row.passed)
        error_count = _row_error_count(row)
        pr = round(passed / total * 100, 1) if total > 0 else 0.0
        per_team_pipeline.setdefault(team_id, {})[pipeline_id] = {
            "total_checks": total,
            "passed_checks": passed,
            "error_count": error_count,
            "pass_rate": pr,
        }
        # Derive per-team aggregates
        team_entry = per_team_check.setdefault(team_id, {"total_checks": 0, "passed_checks": 0, "error_count": 0, "pass_rate": 0.0})  # nosec B105 — numeric zero default, not a password
        team_entry["total_checks"] += total
        team_entry["passed_checks"] += passed
        team_entry["error_count"] += error_count
        team_entry["pass_rate"] = round(team_entry["passed_checks"] / team_entry["total_checks"] * 100, 1) if team_entry["total_checks"] > 0 else 0.0
        # Derive per-pipeline aggregates
        pipe_entry = per_pipeline.setdefault(
            pipeline_id,
            {"total_checks": 0, "passed_checks": 0, "error_count": 0, "pass_rate": 0.0},  # nosec B105 — numeric zero default, not a password
        )
        pipe_entry["total_checks"] += total
        pipe_entry["passed_checks"] += passed
        pipe_entry["error_count"] += error_count
        pipe_entry["pass_rate"] = round(pipe_entry["passed_checks"] / pipe_entry["total_checks"] * 100, 1) if pipe_entry["total_checks"] > 0 else 0.0

    check_pass_rate: dict[str, Any] | None = None
    if check_total > 0 or check_error_count > 0:
        all_outcomes = check_total + check_error_count
        check_pass_rate = {
            "overall_pass_rate": round(check_passed / check_total * 100, 1) if check_total > 0 else None,
            "total_checks": check_total,
            "passed_checks": check_passed,
            "error_count": check_error_count,
            "error_rate": round(check_error_count / all_outcomes * 100, 1) if all_outcomes > 0 else None,
            "per_pipeline": per_pipeline,
            "per_team_pipeline": per_team_pipeline,
        }
    return check_pass_rate, per_team_check


def _attach_team_check_rates(team_metrics: list[dict[str, Any]], per_team_check: dict[str, dict[str, Any]]) -> None:
    """Attach each team's aggregated check pass-rate data to its metrics entry."""
    for team_entry in team_metrics:
        if team_check_data := per_team_check.get(team_entry["id"]):
            team_entry["check_pass_rate"] = team_check_data


async def _load_daily_trend(session: AsyncSession, org_id: uuid.UUID) -> list[dict[str, Any]]:
    """Load the last 7 days of run-count / check-pass / spend figures."""
    today = datetime.now(UTC).date()
    seven_days_ago = today - timedelta(days=6)

    daily_query = (
        select(
            OrgDailyRunCount.run_date,
            func.sum(OrgDailyRunCount.run_count).label("run_count"),
            func.sum(OrgDailyRunCount.total_spend_usd).label("total_spend"),
        )
        .where(
            OrgDailyRunCount.organisation_id == org_id,
            org_level_predicate(),
            OrgDailyRunCount.run_date >= seven_days_ago,
        )
        .group_by(OrgDailyRunCount.run_date)
        .order_by(OrgDailyRunCount.run_date)
    )
    daily_rows = (await session.execute(daily_query)).all()
    daily_map: dict[date, tuple[int, float]] = {}
    for dr_row in daily_rows:
        daily_map[dr_row.run_date] = (
            int(dr_row.run_count) if dr_row.run_count else 0,
            float(dr_row.total_spend) if dr_row.total_spend else 0.0,
        )

    not_error = CheckResult.outcome.is_distinct_from("error")
    daily_check_query = (
        select(
            cast(CheckResult.evaluated_at, Date).label("check_date"),
            func.sum(case((not_error, 1), else_=0)).label("total"),
            func.sum(case((and_(not_error, CheckResult.passed.is_(True)), 1), else_=0)).label("passed"),
            func.sum(case((CheckResult.outcome == "error", 1), else_=0)).label("error_count"),
        )
        .where(
            CheckResult.organisation_id == org_id,
            CheckResult.evaluated_at >= seven_days_ago,
            non_guardrail_rows_clause(),
        )
        .group_by(cast(CheckResult.evaluated_at, Date))
        .order_by(cast(CheckResult.evaluated_at, Date))
    )
    daily_check_rows = (await session.execute(daily_check_query)).all()
    daily_check_map: dict[date, float | None] = {}
    daily_check_error_map: dict[date, int] = {}
    for de_row in daily_check_rows:
        total = int(de_row.total)
        passed = int(de_row.passed)
        daily_check_map[de_row.check_date] = round(passed / total * 100, 1) if total > 0 else None
        daily_check_error_map[de_row.check_date] = _row_error_count(de_row)

    trend: list[dict[str, Any]] = []
    for i in range(7):
        d = seven_days_ago + timedelta(days=i)
        rc, sp = daily_map.get(d, (0, 0.0))
        trend.append(
            {
                "date": d.isoformat(),
                "run_count": rc,
                "check_pass_rate": daily_check_map.get(d),
                "check_error_count": daily_check_error_map.get(d, 0),
                "token_spend_usd": sp,
            }
        )
    return trend


async def _load_recent_runs(session: AsyncSession, org_id: uuid.UUID) -> list[dict[str, Any]]:
    recent_runs_query = (
        select(
            Run.id,
            Run.run_number,
            Pipeline.name.label("pipeline_name"),
            Run.status,
            Run.created_at,
            Run.trigger_type,
            # FAR-1141 / ADR-042: the dashboard is a claim-ready run surface, so
            # a dispatched run must not read like one Modulo executed itself.
            Run.execution_origin,
        )
        .join(Pipeline, Run.pipeline_id == Pipeline.id)
        .where(
            Run.organisation_id == org_id,
            Pipeline.deleted_at.is_(None),
        )
        .order_by(Run.created_at.desc())
        .limit(10)
    )
    recent_runs_rows = (await session.execute(recent_runs_query)).all()
    return [
        {
            "id": str(row.id),
            "run_number": row.run_number,
            "pipeline_name": row.pipeline_name,
            "status": row.status,
            "created_at": row.created_at.isoformat(),
            "trigger_type": row.trigger_type,
            # Nullable column: pre-FAR-1141 rows and Modulo-executed runs read
            # NULL, dispatched runs read 'dispatched' — never omitted. Composed
            # from the shared run-provenance serializer (FAR-1565), reading the
            # column this projection explicitly SELECTs above.
            **run_provenance_fields(row),
        }
        for row in recent_runs_rows
    ]


async def _load_config_warnings(session: AsyncSession, org_id: uuid.UUID) -> list[dict[str, Any]]:
    """Collect non-blocking configuration warnings shown on the dashboard."""
    config_warnings: list[dict[str, Any]] = []

    try:
        mb_count_result = await session.execute(select(func.count()).select_from(ModelBackend).where(ModelBackend.organisation_id == org_id))
        mb_count = int(mb_count_result.scalar_one())
    except Exception:
        _log.exception("dashboard.dashboard_summary.model_backend_count")
        mb_count = 0

    if mb_count == 0:
        config_warnings.append(
            {
                "type": "no_model_backends",
                "severity": "high",
                "message": ("No AI providers configured. Add a model backend with API credentials to run pipelines."),
                "action_label": "Configure provider",
                "action_url": "/admin/model-backends",
            }
        )
        return config_warnings

    try:
        assistant_config = await AssistantConfigService(session).get_config(org_id)
        default_provider = assistant_config.default_provider
        default_provider_result = await session.execute(
            select(func.count())
            .select_from(ModelBackend)
            .where(
                ModelBackend.organisation_id == org_id,
                ModelBackend.provider == default_provider,
                ModelBackend.credentials_ciphertext != b"",
            )
        )
        default_provider_count = int(default_provider_result.scalar_one())
        if default_provider_count == 0 and mb_count > 1:
            config_warnings.append(
                {
                    "type": "assistant_provider_not_configured",
                    "severity": "low",
                    "message": (f"Assistant is configured to use {default_provider} but no API key is set for that provider. Assistant will auto-detect the first configured provider. Change the default in Assistant Config."),
                    "action_label": f"Configure {default_provider}",
                    "action_url": "/admin/model-backends",
                }
            )
    except Exception:
        _log.warning("dashboard.config_warnings.assistant_failed", exc_info=True)
    return config_warnings


@router.get("/summary")
@handle_db_errors(_CODE_DASHBOARD_DASHBOARD_SUMMARY)
async def dashboard_summary(
    days: int | None = Query(None, ge=1, le=90),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("dashboard.summary"),
    plan: PlanContext = Depends(get_plan_context),
) -> dict[str, Any]:
    """Org-level dashboard summary with counts, team breakdown, check pass rate, and 7-day trend.

    Optional ``days`` (1..90) adds a period-scoped ``{current, previous, delta_pct}``
    block per metric (FAR-92); ignored — the legacy all-time shape is preserved —
    when the ``analytics_page`` feature flag is off.
    """
    return await build_dashboard_summary(session=session, principal=principal, plan=plan, days=days)


async def build_dashboard_summary(
    *,
    session: AsyncSession,
    principal: TenantPrincipal,
    plan: PlanContext,
    days: int | None,
) -> dict[str, Any]:
    """Build the org dashboard summary payload.

    Shared by ``GET /api/v1/dashboard/summary`` and the admin alias
    ``GET /api/v1/admin/dashboard/summary`` (FAR-2860). The alias must call THIS
    function, never the route handler: a route handler called as a plain Python
    function keeps its FastAPI defaults unresolved (``days`` was the ``Query``
    marker, so the range check raised ``TypeError`` and the alias answered 500),
    and its ``Depends`` are only resolved for the route it is registered on. Both
    routes therefore inject their dependencies explicitly and share this body.
    """
    try:
        if days is not None and not (1 <= days <= 90):
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="days must be between 1 and 90.",
            )

        org_id_str = str(principal.organisation_id)

        # FAR-92: the rolling-window period block is gated on analytics_page.
        # Flag off → the endpoint keeps the legacy all-time shape: `days` is
        # ignored (no period block) and the cache entry is flag-scoped so a
        # flag-off response is never served to a flag-on caller.
        analytics_enabled = plan.feature_enabled("analytics_page")
        if not analytics_enabled:
            days = None

        cached = await _get_cached_dashboard(org_id_str, days, analytics_enabled)
        if cached is not None:
            return cached

        period_metrics: dict[str, Any] | None = None
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            org_id = principal.organisation_id

            if days is not None:
                period_metrics = await _compute_period_metrics(session, org_id, days)

            # --- Queries that can all run independently (no dependencies between them) ---
            active_pipelines = await _count_active_pipelines(session, org_id)
            status_counts = await _load_status_counts(session, org_id)
            teams = await _load_teams(session, org_id)
            team_metrics = await _load_team_metrics(session, org_id, teams)
            check_pass_rate, per_team_check = await _load_check_stats(session, org_id)
            _attach_team_check_rates(team_metrics, per_team_check)
            trend = await _load_daily_trend(session, org_id)
            recent_runs = await _load_recent_runs(session, org_id)
            config_warnings = await _load_config_warnings(session, org_id)

        total_runs = sum(v for k, v in status_counts.items() if k not in _IDLE_STATUSES)
        result: dict[str, Any] = {
            "total_runs": total_runs,
            "active_pipelines": active_pipelines,
            "run_counts_by_status": status_counts,
            "teams": team_metrics,
            "check_pass_rate": check_pass_rate,
            "trend": trend,
            "recent_runs": recent_runs,
            "config_warnings": config_warnings,
        }
        if period_metrics is not None:
            result["period"] = period_metrics

        await _set_cached_dashboard(org_id_str, result, days, analytics_enabled)
        return result
    except ProgrammingError as exc:
        _log.exception(_CODE_DASHBOARD_DASHBOARD_SUMMARY)
        raise HTTPException(
            status_code=http_status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from exc
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_DASHBOARD_DASHBOARD_SUMMARY)
        _log.exception(_CODE_DASHBOARD_DASHBOARD_SUMMARY)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from exc
    except HTTPException:
        # Preserve the intended status for the days validation (422) instead of
        # collapsing it into a 500 via the generic handler below.
        raise
    except Exception as exc:
        _log.exception("dashboard.summary_failed")
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while loading the dashboard.",
        ) from exc


async def _load_trend_check_rates(session: AsyncSession, org_id: uuid.UUID, start_date: date) -> list[dict[str, Any]]:
    not_error = CheckResult.outcome.is_distinct_from("error")
    check_query = (
        select(
            cast(CheckResult.evaluated_at, Date).label("check_date"),
            func.sum(case((not_error, 1), else_=0)).label("total"),
            func.sum(case((and_(not_error, CheckResult.passed.is_(True)), 1), else_=0)).label("passed"),
            func.sum(case((CheckResult.outcome == "error", 1), else_=0)).label("error_count"),
        )
        .where(
            CheckResult.organisation_id == org_id,
            CheckResult.evaluated_at >= start_date,
            non_guardrail_rows_clause(),
        )
        .group_by(cast(CheckResult.evaluated_at, Date))
        .order_by(cast(CheckResult.evaluated_at, Date))
    )
    check_result = await session.execute(check_query)
    check_rates: list[dict[str, Any]] = []
    for row in check_result.all():
        total = int(row.total)
        passed = int(row.passed)
        error_count = _row_error_count(row)
        all_outcomes = total + error_count
        check_rates.append(
            {
                "date": str(row.check_date),
                "total_checks": total,
                "passed_checks": passed,
                "error_count": error_count,
                "pass_rate": round(passed / total * 100, 1) if total > 0 else None,
                "error_rate": round(error_count / all_outcomes * 100, 1) if all_outcomes > 0 else None,
            }
        )
    return check_rates


async def _load_trend_run_and_spend(session: AsyncSession, org_id: uuid.UUID, start_date: date) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    daily_query = (
        select(
            OrgDailyRunCount.run_date,
            func.sum(OrgDailyRunCount.run_count).label("run_count"),
            func.sum(OrgDailyRunCount.total_spend_usd).label("total_spend"),
        )
        .where(
            OrgDailyRunCount.organisation_id == org_id,
            org_level_predicate(),
            OrgDailyRunCount.run_date >= start_date,
        )
        .group_by(OrgDailyRunCount.run_date)
        .order_by(OrgDailyRunCount.run_date)
    )
    daily_result = await session.execute(daily_query)
    all_rows = daily_result.all()
    run_counts = [{"date": str(row.run_date), "run_count": int(row.run_count)} for row in all_rows]
    token_spend = [{"date": str(row.run_date), "total_spend_usd": float(row.total_spend) if row.total_spend else 0.0} for row in all_rows]
    return run_counts, token_spend


async def _load_hitl_series(
    session: AsyncSession,
    org_id: uuid.UUID,
    start_date: date,
    days: int,
    check_rates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the HITL volume / rejection-rate / correlation series for the trend window (§8.20)."""
    hitl_decision_query = (
        select(
            cast(HitlClaim.decision_at, Date).label("decision_date"),
            func.count().label("total_decisions"),
            func.sum(case((HitlClaim.decision == "approved", 1), else_=0)).label("approved_count"),
            func.sum(case((HitlClaim.decision == "rejected", 1), else_=0)).label("rejected_count"),
            func.avg(func.extract("epoch", HitlClaim.decision_at - HitlClaim.created_at) * 1000).label("avg_time_to_approve_ms"),
        )
        .where(
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_not(None),
            HitlClaim.decision_at.is_not(None),
            HitlClaim.created_at >= start_date,
        )
        .group_by(cast(HitlClaim.decision_at, Date))
        .order_by(cast(HitlClaim.decision_at, Date))
    )
    hitl_rows = (await session.execute(hitl_decision_query)).all()

    hitl_by_date: dict[str, dict[str, Any]] = {}
    for row in hitl_rows:
        d = str(row.decision_date)
        total = int(row.total_decisions)
        approved = int(row.approved_count)
        rejected = int(row.rejected_count)
        hitl_by_date[d] = {
            "total_decisions": total,
            "approved_count": approved,
            "rejected_count": rejected,
            "rejection_rate": round(rejected / total * 100, 1) if total > 0 else 0.0,
            "avg_time_to_approve_ms": (round(float(row.avg_time_to_approve_ms), 1) if row.avg_time_to_approve_ms else None),
        }

    hitl_volume: list[dict[str, Any]] = []
    for i in range(min(days, 90)):
        d = (start_date + timedelta(days=i)).isoformat()
        entry = hitl_by_date.get(
            d,
            {
                "total_decisions": 0,
                "approved_count": 0,
                "rejected_count": 0,
                "rejection_rate": 0.0,
                "avg_time_to_approve_ms": None,
            },
        )
        entry["date"] = d
        hitl_volume.append(entry)

    # Rejection-rate trend (rolling 3-day average for smoothing)
    raw_rates = [h["rejection_rate"] for h in hitl_volume]
    rejection_trend: list[dict[str, Any]] = []
    for i, h in enumerate(hitl_volume):
        window = raw_rates[max(0, i - 2) : i + 1]
        smoothed = round(sum(window) / len(window), 1) if window else 0.0
        rejection_trend.append(
            {
                "date": h["date"],
                "rolling_rejection_rate": smoothed,
                "raw_rejection_rate": h["rejection_rate"],
            }
        )

    # Correlation: check pass rate vs rejection rate per day
    check_rate_map: dict[str, float | None] = {r["date"]: r.get("pass_rate") for r in check_rates}
    correlation = [
        {
            "date": h["date"],
            "rejection_rate": h["rejection_rate"],
            "check_pass_rate": check_rate_map.get(h["date"]),
        }
        for h in hitl_volume
    ]
    return hitl_volume, rejection_trend, correlation


async def _load_feedback_volume(session: AsyncSession, org_id: uuid.UUID, start_date: date, days: int) -> list[dict[str, Any]]:
    feedback_volume_query = (
        select(
            cast(FeedbackRecord.created_at, Date).label("feedback_date"),
            func.count().label("feedback_count"),
            func.sum(case((FeedbackRecord.feedback_status == "resolved", 1), else_=0)).label("resolved_count"),
            func.sum(case((FeedbackRecord.feedback_status == "correcting", 1), else_=0)).label("correcting_count"),
        )
        .where(
            FeedbackRecord.organisation_id == org_id,
            FeedbackRecord.created_at >= start_date,
        )
        .group_by(cast(FeedbackRecord.created_at, Date))
        .order_by(cast(FeedbackRecord.created_at, Date))
    )
    feedback_rows = (await session.execute(feedback_volume_query)).all()

    feedback_by_date: dict[str, dict[str, Any]] = {}
    for row in feedback_rows:
        feedback_by_date[str(row.feedback_date)] = {
            "feedback_count": int(row.feedback_count),
            "resolved_count": int(row.resolved_count),
            "correcting_count": int(row.correcting_count),
        }

    feedback_volume: list[dict[str, Any]] = []
    for i in range(min(days, 90)):
        d = (start_date + timedelta(days=i)).isoformat()
        entry = feedback_by_date.get(
            d,
            {
                "feedback_count": 0,
                "resolved_count": 0,
                "correcting_count": 0,
            },
        )
        entry["date"] = d
        feedback_volume.append(entry)
    return feedback_volume


@router.get("/trends")
@handle_db_errors(_CODE_DASHBOARD_DASHBOARD_TRENDS)
async def dashboard_trends(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("dashboard.trends"),
) -> dict[str, Any]:
    """Trend data over the specified number of days — run counts, check pass rate, token spend."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)

            org_id = principal.organisation_id
            today = datetime.now(UTC).date()
            start_date = today - timedelta(days=days - 1)

            check_rates = await _load_trend_check_rates(session, org_id, start_date)
            run_counts, token_spend = await _load_trend_run_and_spend(session, org_id, start_date)
            hitl_volume, rejection_trend, correlation = await _load_hitl_series(session, org_id, start_date, days, check_rates)
            feedback_volume = await _load_feedback_volume(session, org_id, start_date, days)

        return {
            "days": days,
            "run_counts": run_counts,
            "check_pass_rates": check_rates,
            "token_spend": token_spend,
            "hitl_volume": hitl_volume,
            "rejection_trend": rejection_trend,
            "correlation": correlation,
            "feedback_volume": feedback_volume,
        }
    except ProgrammingError as exc:
        _log.exception(_CODE_DASHBOARD_DASHBOARD_TRENDS)
        raise HTTPException(
            status_code=http_status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from exc
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_DASHBOARD_DASHBOARD_TRENDS)
        _log.exception(_CODE_DASHBOARD_DASHBOARD_TRENDS)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from exc
    except Exception as exc:
        _log.exception("dashboard.trends_failed")
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while loading trends.",
        ) from exc


@router.get("/daily-run-counts")
@handle_db_errors(_CODE_DASHBOARD_DAILY_RUN_COUNTS)
async def daily_run_counts(
    days: int = Query(30, ge=1, le=365),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_DASHBOARD_DAILY_RUN_COUNTS),
) -> dict[str, Any]:
    """Return daily run counts for the last N days, grouped by status."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)

            cutoff = datetime.now(UTC) - timedelta(days=days)

            result = await session.execute(
                select(
                    cast(Run.created_at, Date).label("day"),
                    Run.status,
                    func.count().label("cnt"),
                )
                .where(
                    Run.organisation_id == principal.organisation_id,
                    Run.created_at >= cutoff,
                )
                .group_by(cast(Run.created_at, Date), Run.status)
                .order_by(cast(Run.created_at, Date))
            )

        daily: dict[str, dict[str, int]] = {}
        for dr_row in result:
            day = dr_row.day.isoformat()
            if day not in daily:
                daily[day] = {}
            daily[day][dr_row.status] = dr_row.cnt

        return {"daily_counts": daily, "days": days}
    except ProgrammingError as exc:
        _log.exception(_CODE_DASHBOARD_DAILY_RUN_COUNTS)
        raise HTTPException(
            status_code=http_status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from exc
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "dashboard.daily_run_counts")
        _log.exception(_CODE_DASHBOARD_DAILY_RUN_COUNTS)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from exc
    except Exception as exc:
        _log.exception("dashboard.daily_run_counts_failed")
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while loading daily run counts.",
        ) from exc
