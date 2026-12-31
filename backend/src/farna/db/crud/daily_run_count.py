"""CRUD for OrgDailyRunCount records.

All functions require RLS org context to be set by the caller.
"""

import logging
import os
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import ColumnElement, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.budget_reservation import (
    BUDGET_SCOPE_ORGANISATION,
    BUDGET_SCOPE_TEAM,
    RESERVATION_STATE_ACTIVE,
    RESERVATION_STATE_RELEASED,
    RESERVATION_STATE_SETTLED,
    TEAM_SCOPE_PREFIX,
    RunBudgetReservation,
)
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.organisation import Organisation
from farna.db.models.run import Run
from farna.db.models.team import Team
from farna.lifecycle import TERMINAL_STATUSES

_UNSET = object()

_log = logging.getLogger(__name__)

ENV_BUDGET_RESERVATION_USD = "FARNA_CONTROL_RUN_BUDGET_RESERVATION_USD"
ENV_BUDGET_OVERSHOOT_TOLERANCE_USD = "FARNA_CONTROL_RUN_BUDGET_OVERSHOOT_TOLERANCE_USD"
DEFAULT_BUDGET_RESERVATION_USD = Decimal("1.000000")
DEFAULT_BUDGET_OVERSHOOT_TOLERANCE_USD = Decimal("0.000000")
BUDGET_RESERVATION_REFUSAL_CODE = "budget.reservation_exceeded"
BUDGET_RESERVATION_SKIP_REASON = "budget_reservation_exceeded"
BUDGET_RESERVATION_REFUSAL_ERROR_DETAIL = "Daily spend budget reservation exceeded — delivery not executed"

_MONEY_QUANT = Decimal("0.000001")
_ABANDONED_RESERVATION_LIMIT = 500
RUN_BUDGET_RESERVATION_RETENTION_DAYS = 90
_TERMINAL_RESERVATION_PRUNE_BATCH_SIZE = 500
_TERMINAL_RESERVATION_PRUNE_MAX_BATCHES = 4
_TERMINAL_RESERVATION_STATES: tuple[str, ...] = (RESERVATION_STATE_SETTLED, RESERVATION_STATE_RELEASED)


def org_level_predicate() -> ColumnElement[bool]:
    """SQL predicate selecting the ORG-LEVEL ledger row (``team_id IS NULL``).

    Ledger-level predicate ONLY: the caller still supplies its own
    ``organisation_id`` filter (or runs under RLS). The org-level row already
    includes team-owned runs (``check_and_record_spend`` writes it for every
    terminal run *in addition to* a team row), so an ORG-LEVEL total must use
    this predicate and never also sum the team rows.
    """
    return OrgDailyRunCount.team_id.is_(None)


async def upsert_daily_run_count(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_date: date | None = None,
    team_id: uuid.UUID | None = None,
    increment_count: int = 1,
    increment_spend: Decimal = Decimal(0),
) -> OrgDailyRunCount:
    """Upsert a daily run count row, atomically incrementing counts.

    Does NOT use SELECT FOR UPDATE — for that, use cost_controller.
    This is a convenience wrapper for non-critical updates (e.g. batch backfill).
    """
    if run_date is None:
        run_date = datetime.now(UTC).date()

    q = (
        select(OrgDailyRunCount)
        .where(
            OrgDailyRunCount.organisation_id == org_id,
            OrgDailyRunCount.run_date == run_date,
            OrgDailyRunCount.team_id == team_id,
        )
        .with_for_update()
    )
    result = await session.execute(q)
    row = result.scalar_one_or_none()

    if row is None:
        row = OrgDailyRunCount(
            organisation_id=org_id,
            run_date=run_date,
            team_id=team_id,
            run_count=0,
            total_spend_usd=Decimal(0),
        )
        session.add(row)

    row.run_count += increment_count
    row.total_spend_usd += increment_spend
    await session.flush()
    return row


async def get_daily_run_counts(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    team_id: uuid.UUID | object | None = _UNSET,
    since: date | None = None,
    until: date | None = None,
) -> list[OrgDailyRunCount]:
    """List daily run counts for an org, optionally filtered by team and date range.

    Pass team_id=None to filter for org-level rows only (team_id IS NULL).
    Omit team_id entirely to return all rows for the org.
    """
    q = select(OrgDailyRunCount).where(
        OrgDailyRunCount.organisation_id == org_id,
    )
    if team_id is _UNSET:
        pass  # No team filter — return all rows
    elif team_id is None:
        q = q.where(org_level_predicate())  # Org-level rows only
    else:
        q = q.where(OrgDailyRunCount.team_id == team_id)
    if since is not None:
        q = q.where(OrgDailyRunCount.run_date >= since)
    if until is not None:
        q = q.where(OrgDailyRunCount.run_date <= until)

    result = await session.execute(q.order_by(OrgDailyRunCount.run_date.desc()))
    return list(result.scalars().all())


async def get_org_spend_total(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    since: date | None = None,
) -> Decimal:
    """Get the total spend for an org (excluding team-scoped rows) in a period."""
    q = select(func.sum(OrgDailyRunCount.total_spend_usd)).where(
        OrgDailyRunCount.organisation_id == org_id,
        org_level_predicate(),
    )
    if since is not None:
        q = q.where(OrgDailyRunCount.run_date >= since)

    result = await session.execute(q)
    return result.scalar_one_or_none() or Decimal(0)


_RESERVE_ORG_SCOPE_SQL = text(
    """INSERT INTO daily_budget_reservations
       (organisation_id, scope_key, run_date, reserved_usd)
       SELECT :organisation_id, :scope_key, :run_date, CAST(:amount AS numeric)
       WHERE CAST(:amount AS numeric) + (
           SELECT COALESCE(SUM(total_spend_usd), 0) FROM org_daily_run_counts
           WHERE organisation_id = :organisation_id
             AND run_date = :run_date
             AND team_id IS NULL
       ) <= CAST(:cap AS numeric)
       ON CONFLICT (organisation_id, scope_key, run_date)
       DO UPDATE SET reserved_usd = daily_budget_reservations.reserved_usd + CAST(:amount AS numeric)
       WHERE daily_budget_reservations.reserved_usd + CAST(:amount AS numeric) + (
           SELECT COALESCE(SUM(total_spend_usd), 0) FROM org_daily_run_counts
           WHERE organisation_id = :organisation_id
             AND run_date = :run_date
             AND team_id IS NULL
       ) <= CAST(:cap AS numeric)
       RETURNING reserved_usd"""
)

_RESERVE_TEAM_SCOPE_SQL = text(
    """INSERT INTO daily_budget_reservations
       (organisation_id, scope_key, run_date, reserved_usd)
       SELECT :organisation_id, :scope_key, :run_date, CAST(:amount AS numeric)
       WHERE CAST(:amount AS numeric) + (
           SELECT COALESCE(SUM(total_spend_usd), 0) FROM org_daily_run_counts
           WHERE organisation_id = :organisation_id
             AND run_date = :run_date
             AND team_id = :team_id
       ) <= CAST(:cap AS numeric)
       ON CONFLICT (organisation_id, scope_key, run_date)
       DO UPDATE SET reserved_usd = daily_budget_reservations.reserved_usd + CAST(:amount AS numeric)
       WHERE daily_budget_reservations.reserved_usd + CAST(:amount AS numeric) + (
           SELECT COALESCE(SUM(total_spend_usd), 0) FROM org_daily_run_counts
           WHERE organisation_id = :organisation_id
             AND run_date = :run_date
             AND team_id = :team_id
       ) <= CAST(:cap AS numeric)
       RETURNING reserved_usd"""
)

_RELEASE_SCOPE_SQL = text(
    """UPDATE daily_budget_reservations
       SET reserved_usd = reserved_usd - CAST(:amount AS numeric)
       WHERE organisation_id = :organisation_id
         AND scope_key = :scope_key
         AND run_date = :run_date"""
)

_READ_SCOPE_SQL = text(
    """SELECT reserved_usd FROM daily_budget_reservations
       WHERE organisation_id = :organisation_id
         AND scope_key = :scope_key
         AND run_date = :run_date"""
)


class BudgetReservationExceededError(Exception):
    def __init__(
        self,
        *,
        scope: str,
        limit_usd: Decimal,
        spent_usd: Decimal,
        reserved_usd: Decimal,
        estimate_usd: Decimal,
        tolerance_usd: Decimal,
        day: date,
    ) -> None:
        self.scope = scope
        self.limit_usd = limit_usd
        self.spent_usd = spent_usd
        self.reserved_usd = reserved_usd
        self.estimate_usd = estimate_usd
        self.tolerance_usd = tolerance_usd
        self.day = day
        self.code = BUDGET_RESERVATION_REFUSAL_CODE
        self.detail: dict[str, Any] = {
            "error": BUDGET_RESERVATION_REFUSAL_CODE,
            "scope": scope,
            "limit_usd": _money_text(limit_usd),
            "spent_usd": _money_text(spent_usd),
            "reserved_usd": _money_text(reserved_usd),
            "estimate_usd": _money_text(estimate_usd),
            "tolerance_usd": _money_text(tolerance_usd),
            "day": day.isoformat(),
            "detail": self.event_detail(),
        }
        super().__init__(self.detail["detail"])

    def event_detail(self) -> str:
        return f"budget reservation exceeded: scope={self.scope} limit={_money_text(self.limit_usd)} spent={_money_text(self.spent_usd)} reserved={_money_text(self.reserved_usd)} estimate={_money_text(self.estimate_usd)} tolerance={_money_text(self.tolerance_usd)} day={self.day.isoformat()}"


def _money_text(value: Decimal) -> str:
    try:
        return format(value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP), "f")
    except (TypeError, ValueError, ArithmeticError):
        return "0.000000"


def coerce_decimal_or_none(value: object, *, non_negative: bool = False) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float, str)):
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
    else:
        return None
    if not parsed.is_finite():
        return None
    if non_negative and parsed < 0:
        return None
    return parsed


def _decimal_or_none(value: object) -> Decimal | None:
    return coerce_decimal_or_none(value)


def _env_decimal(name: str, default: Decimal, *, minimum: Decimal) -> Decimal:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        _log.warning("budget_reservation.malformed_env_decimal_ignored", extra={"env": name})
        return default
    if not value.is_finite() or value < minimum:
        _log.warning("budget_reservation.out_of_range_env_decimal_ignored", extra={"env": name})
        return default
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


def resolve_budget_reservation_config() -> tuple[Decimal, Decimal]:
    return (
        _env_decimal(ENV_BUDGET_RESERVATION_USD, DEFAULT_BUDGET_RESERVATION_USD, minimum=Decimal(0)),
        _env_decimal(ENV_BUDGET_OVERSHOOT_TOLERANCE_USD, DEFAULT_BUDGET_OVERSHOOT_TOLERANCE_USD, minimum=Decimal(0)),
    )


def budget_team_scope_key(team_id: uuid.UUID) -> str:
    return f"{TEAM_SCOPE_PREFIX}{team_id}"


def budget_day_start(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)


def _dialect_name(session: Any) -> str:
    try:
        return str(session.get_bind().dialect.name)
    except Exception:
        _log.warning("budget_reservation.dialect_detection_failed", exc_info=True)
        return "postgresql"


def _numeric_bind(dialect: str, value: Decimal) -> Decimal | str:
    return value if dialect.startswith("postgres") else format(value, "f")


def _uuid_bind(dialect: str, value: uuid.UUID) -> str:
    return str(value) if dialect.startswith("postgres") else value.hex


def _date_bind(dialect: str, value: date) -> date | str:
    return value if dialect.startswith("postgres") else value.isoformat()


async def sum_created_at_day_spend(
    session: Any,
    *,
    org_id: uuid.UUID,
    day_start: datetime,
    team_id: uuid.UUID | None = None,
) -> Decimal:
    stmt = select(func.coalesce(func.sum(OrgDailyRunCount.total_spend_usd), 0)).where(
        OrgDailyRunCount.organisation_id == org_id,
        OrgDailyRunCount.run_date == day_start.date(),
    )
    stmt = stmt.where(OrgDailyRunCount.team_id == team_id) if team_id is not None else stmt.where(org_level_predicate())
    result = await session.execute(stmt)
    return Decimal(result.scalar_one() or 0)


async def _reserve_scope_or_raise(
    session: Any,
    *,
    dialect: str,
    org_id: uuid.UUID,
    scope: str,
    scope_key: str,
    run_date: date,
    limit_usd: Decimal,
    spent_usd: Decimal,
    estimate_usd: Decimal,
    tolerance_usd: Decimal,
    team_id: uuid.UUID | None = None,
) -> None:
    cap = limit_usd + tolerance_usd
    params: dict[str, Any] = {
        "organisation_id": _uuid_bind(dialect, org_id),
        "scope_key": scope_key,
        "run_date": _date_bind(dialect, run_date),
        "amount": _numeric_bind(dialect, estimate_usd),
        "cap": _numeric_bind(dialect, cap),
    }
    if team_id is not None:
        params["team_id"] = _uuid_bind(dialect, team_id)
        reserve_sql = _RESERVE_TEAM_SCOPE_SQL
    else:
        reserve_sql = _RESERVE_ORG_SCOPE_SQL
    result = await session.execute(reserve_sql, params)
    if result.first() is not None:
        return
    read_params = {
        "organisation_id": _uuid_bind(dialect, org_id),
        "scope_key": scope_key,
        "run_date": _date_bind(dialect, run_date),
    }
    reserved_row = await session.execute(_READ_SCOPE_SQL, read_params)
    reserved_raw = reserved_row.scalar_one_or_none()
    reserved_usd = _decimal_or_none(reserved_raw) or Decimal(0)
    raise BudgetReservationExceededError(
        scope=scope,
        limit_usd=limit_usd,
        spent_usd=spent_usd,
        reserved_usd=reserved_usd,
        estimate_usd=estimate_usd,
        tolerance_usd=tolerance_usd,
        day=run_date,
    )


async def _read_limit(
    session: Any,
    *,
    model: Any,
    entity_id: uuid.UUID,
) -> Decimal | None:
    result = await session.execute(select(model.daily_spend_limit).where(model.id == entity_id))
    return _decimal_or_none(result.scalar_one_or_none())


async def reserve_run_budget(
    session: Any,
    *,
    org_id: uuid.UUID,
    team_id: uuid.UUID | None,
    run_id: uuid.UUID,
    now: datetime | None = None,
) -> Decimal | None:
    org_limit = await _read_limit(session, model=Organisation, entity_id=org_id)
    team_limit = await _read_limit(session, model=Team, entity_id=team_id) if team_id is not None else None
    if org_limit is None and team_limit is None:
        return None
    # Serialize with terminal spend recording on the per-org cost-state
    # advisory lock (check_and_record_spend takes the same lock before
    # reading/writing the daily ledger), so a concurrent terminalisation cannot
    # commit spend between this admission's ledger read and its commit. The
    # organisations row is NOT locked: that reintroduced the FAR-1624/FAR-1833
    # org-row lock cycle against concurrent finalisations and org-row writers.
    from farna.db.crud.org_cost_state_lock import lock_org_cost_state

    await lock_org_cost_state(session, org_id)
    # Re-read under the lock so a concurrent limit change cannot slip between
    # the limit read and the reservation check.
    org_limit = await _read_limit(session, model=Organisation, entity_id=org_id)
    team_limit = await _read_limit(session, model=Team, entity_id=team_id) if team_id is not None else None
    if org_limit is None and team_limit is None:
        return None
    day_start = budget_day_start(now)
    run_date = day_start.date()
    estimate, tolerance = resolve_budget_reservation_config()
    dialect = _dialect_name(session)
    org_spent = await sum_created_at_day_spend(session, org_id=org_id, day_start=day_start) if org_limit is not None else Decimal(0)
    team_spent = await sum_created_at_day_spend(session, org_id=org_id, day_start=day_start, team_id=team_id) if team_limit is not None and team_id is not None else Decimal(0)
    async with session.begin_nested():
        scope_keys: list[str] = []
        if org_limit is not None:
            await _reserve_scope_or_raise(
                session,
                dialect=dialect,
                org_id=org_id,
                scope=BUDGET_SCOPE_ORGANISATION,
                scope_key=BUDGET_SCOPE_ORGANISATION,
                run_date=run_date,
                limit_usd=org_limit,
                spent_usd=org_spent,
                estimate_usd=estimate,
                tolerance_usd=tolerance,
            )
            scope_keys.append(BUDGET_SCOPE_ORGANISATION)
        if team_limit is not None and team_id is not None:
            team_key = budget_team_scope_key(team_id)
            await _reserve_scope_or_raise(
                session,
                dialect=dialect,
                org_id=org_id,
                scope=BUDGET_SCOPE_TEAM,
                scope_key=team_key,
                run_date=run_date,
                limit_usd=team_limit,
                spent_usd=team_spent,
                estimate_usd=estimate,
                tolerance_usd=tolerance,
                team_id=team_id,
            )
            scope_keys.append(team_key)
        for scope_key in scope_keys:
            session.add(
                RunBudgetReservation(
                    organisation_id=org_id,
                    run_id=run_id,
                    scope_key=scope_key,
                    run_date=run_date,
                    estimated_usd=estimate,
                    state=RESERVATION_STATE_ACTIVE,
                )
            )
        await session.flush()
    return estimate


async def _decrement_scope_counter(
    session: Any,
    *,
    dialect: str,
    org_id: uuid.UUID,
    scope_key: str,
    run_date: date,
    amount: Decimal,
) -> None:
    await session.execute(
        _RELEASE_SCOPE_SQL,
        {
            "organisation_id": _uuid_bind(dialect, org_id),
            "scope_key": scope_key,
            "run_date": _date_bind(dialect, run_date),
            "amount": _numeric_bind(dialect, amount),
        },
    )


async def _settle_reservation_rows(
    session: Any,
    rows: list[RunBudgetReservation],
    *,
    actual_usd: Decimal | None,
) -> int:
    if not rows:
        return 0
    dialect = _dialect_name(session)
    final_state = RESERVATION_STATE_SETTLED if actual_usd is not None else RESERVATION_STATE_RELEASED
    now = datetime.now(UTC)
    for row in rows:
        row.state = final_state
        row.settled_at = now
        row.settled_usd = actual_usd if actual_usd is not None else None
        await _decrement_scope_counter(
            session,
            dialect=dialect,
            org_id=row.organisation_id,
            scope_key=row.scope_key,
            run_date=row.run_date,
            amount=_decimal_or_none(row.estimated_usd) or Decimal(0),
        )
    await session.flush()
    return len(rows)


async def settle_run_budget(
    session: Any,
    *,
    run_id: uuid.UUID,
    actual_usd: Decimal | None = None,
) -> int:
    result = await session.execute(
        select(RunBudgetReservation)
        .where(
            RunBudgetReservation.run_id == run_id,
            RunBudgetReservation.state == RESERVATION_STATE_ACTIVE,
        )
        .with_for_update()
    )
    rows = list(result.scalars().all())
    return await _settle_reservation_rows(session, rows, actual_usd=actual_usd)


async def release_abandoned_budget_reservations(
    session: Any,
    *,
    limit: int = _ABANDONED_RESERVATION_LIMIT,
) -> int:
    result = await session.execute(
        select(RunBudgetReservation)
        .outerjoin(Run, Run.id == RunBudgetReservation.run_id)
        .where(
            RunBudgetReservation.state == RESERVATION_STATE_ACTIVE,
            or_(Run.id.is_(None), Run.status.in_(sorted(TERMINAL_STATUSES))),
        )
        .with_for_update(of=RunBudgetReservation, skip_locked=True)
        .limit(limit)
    )
    rows = list(result.scalars().all())
    return await _settle_reservation_rows(session, rows, actual_usd=None)


async def prune_terminal_budget_reservations(
    session: Any,
    *,
    retention_days: int = RUN_BUDGET_RESERVATION_RETENTION_DAYS,
    batch_size: int = _TERMINAL_RESERVATION_PRUNE_BATCH_SIZE,
    max_batches: int = _TERMINAL_RESERVATION_PRUNE_MAX_BATCHES,
    now: datetime | None = None,
) -> int:
    if retention_days < 1:
        raise ValueError(f"retention_days must be >= 1, got {retention_days}")
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    predicate = (
        RunBudgetReservation.state.in_(_TERMINAL_RESERVATION_STATES),
        func.coalesce(RunBudgetReservation.settled_at, RunBudgetReservation.created_at) < cutoff,
    )
    deleted_total = 0
    for _ in range(max_batches):
        ids = list((await session.execute(select(RunBudgetReservation.id).where(*predicate).order_by(RunBudgetReservation.id).with_for_update(skip_locked=True).limit(batch_size))).scalars().all())
        if not ids:
            break
        await session.execute(delete(RunBudgetReservation).where(RunBudgetReservation.id.in_(ids), *predicate))
        deleted_total += len(ids)
        if len(ids) < batch_size:
            break
    return deleted_total


async def delete_run_budget_reservations_for_runs(
    session: Any,
    *,
    run_ids: list[uuid.UUID],
) -> int:
    if not run_ids:
        return 0
    result = await session.execute(
        select(RunBudgetReservation)
        .where(
            RunBudgetReservation.run_id.in_(run_ids),
            RunBudgetReservation.state == RESERVATION_STATE_ACTIVE,
        )
        .with_for_update()
    )
    await _settle_reservation_rows(session, list(result.scalars().all()), actual_usd=None)
    deleted = await session.execute(delete(RunBudgetReservation).where(RunBudgetReservation.run_id.in_(run_ids)))
    return int(deleted.rowcount or 0)
