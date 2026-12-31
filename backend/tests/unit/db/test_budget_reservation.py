"""FAR-3613: admission-time daily spend budget reservations and reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.daily_run_count import (
    DEFAULT_BUDGET_OVERSHOOT_TOLERANCE_USD,
    DEFAULT_BUDGET_RESERVATION_USD,
    ENV_BUDGET_OVERSHOOT_TOLERANCE_USD,
    ENV_BUDGET_RESERVATION_USD,
    RUN_BUDGET_RESERVATION_RETENTION_DAYS,
    BudgetReservationExceededError,
    budget_team_scope_key,
    delete_run_budget_reservations_for_runs,
    prune_terminal_budget_reservations,
    release_abandoned_budget_reservations,
    reserve_run_budget,
    resolve_budget_reservation_config,
    settle_run_budget,
    sum_created_at_day_spend,
)
from farna.db.crud.run import (
    _GuardrailInterception,
    batch_delete_old_terminal_runs,
    create_run,
    purge_runs,
    request_cancellation,
)
from farna.db.models.base import Base
from farna.db.models.budget_reservation import (
    BUDGET_SCOPE_ORGANISATION,
    RESERVATION_STATE_ACTIVE,
    RESERVATION_STATE_RELEASED,
    RESERVATION_STATE_SETTLED,
    DailyBudgetReservation,
    RunBudgetReservation,
)
from farna.db.models.check import Check
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.db.models.variant_group import VariantGroup

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OTHER_ORG = uuid.UUID("00000000-0000-0000-0000-000000000009")
_TEAM = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_NOW = datetime(2026, 12, 28, 10, 30, 0, tzinfo=UTC)
_TODAY = _NOW.date()

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Team.__table__,
        OrgDailyRunCount.__table__,
        DailyBudgetReservation.__table__,
        RunBudgetReservation.__table__,
        Pipeline.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        PipelineSnapshot.__table__,
        EnvironmentProfile.__table__,
        Journey.__table__,
        VariantGroup.__table__,
        Check.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        RunBindingSnapshot.__table__,
    ],
)


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed_org(
    session: AsyncSession,
    *,
    daily_spend_limit: Decimal | None = None,
    org_id: uuid.UUID = _ORG,
) -> None:
    session.add(
        Organisation(
            id=org_id,
            name="budget org",
            slug=f"budget-{org_id.hex[:8]}",
            daily_spend_limit=daily_spend_limit,
        )
    )
    await session.flush()


async def _seed_team(session: AsyncSession, *, daily_spend_limit: Decimal | None = None) -> None:
    session.add(
        Team(
            id=_TEAM,
            organisation_id=_ORG,
            name="budget team",
            account_id=_ORG,
            daily_spend_limit=daily_spend_limit,
        )
    )
    await session.flush()


async def _seed_ledger_spend(session: AsyncSession, amount: Decimal, *, team_id: uuid.UUID | None = None, run_date: date = _TODAY) -> None:
    session.add(
        OrgDailyRunCount(
            organisation_id=_ORG,
            team_id=team_id,
            run_date=run_date,
            run_count=1,
            total_spend_usd=amount,
        )
    )
    await session.flush()


async def _seed_run(
    session: AsyncSession,
    *,
    status: str = "pending",
    created_at: datetime | None = None,
    completed_at: datetime | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    timestamps: dict[str, datetime] = {}
    if created_at is not None:
        timestamps["created_at"] = created_at
    if completed_at is not None:
        timestamps["completed_at"] = completed_at
    session.add(
        Run(
            id=run_id,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=_SNAPSHOT,
            stored_trigger_type="manual",
            status=status,
            input_hash=f"hash-{run_id.hex}",
            langgraph_thread_id=f"{_ORG}:{run_id}",
            run_number=int(run_id.int % 10**9) + 1,
            **timestamps,
        )
    )
    await session.flush()
    return run_id


async def _reserved_for(session: AsyncSession, *, org_id: uuid.UUID = _ORG, scope_key: str = BUDGET_SCOPE_ORGANISATION, run_date: date = _TODAY) -> Decimal:
    result = await session.execute(
        select(DailyBudgetReservation.reserved_usd).where(
            DailyBudgetReservation.organisation_id == org_id,
            DailyBudgetReservation.scope_key == scope_key,
            DailyBudgetReservation.run_date == run_date,
        )
    )
    value = result.scalar_one_or_none()
    assert value is not None
    return Decimal(value)


async def _reservation_rows(session: AsyncSession, *, run_id: uuid.UUID | None = None) -> list[RunBudgetReservation]:
    stmt = select(RunBudgetReservation).where(RunBudgetReservation.organisation_id == _ORG)
    if run_id is not None:
        stmt = stmt.where(RunBudgetReservation.run_id == run_id)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _seed_terminal_row(
    session: AsyncSession,
    *,
    state: str,
    created_at: datetime,
    settled_at: datetime | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    session.add(
        RunBudgetReservation(
            organisation_id=_ORG,
            run_id=run_id,
            scope_key=BUDGET_SCOPE_ORGANISATION,
            run_date=_TODAY,
            estimated_usd=Decimal("1.000000"),
            state=state,
            settled_at=settled_at,
            created_at=created_at,
        )
    )
    await session.flush()
    return run_id


def _raise_error(**overrides: object) -> BudgetReservationExceededError:
    fields: dict[str, object] = {
        "scope": "organisation",
        "limit_usd": Decimal("2.000000"),
        "spent_usd": Decimal("0.500000"),
        "reserved_usd": Decimal("1.000000"),
        "estimate_usd": Decimal("1.000000"),
        "tolerance_usd": Decimal("0.250000"),
        "day": _TODAY,
    }
    fields.update(overrides)
    return BudgetReservationExceededError(**fields)  # type: ignore[arg-type]


async def test_budget_reservation_refuses_overshoot_and_releases_when_settled(session: AsyncSession) -> None:
    await _seed_org(session, daily_spend_limit=Decimal("1.00"))
    run_id = uuid.uuid4()

    estimated = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)
    assert estimated == Decimal("1.000000")
    with pytest.raises(BudgetReservationExceededError):
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
    assert await _reserved_for(session) == Decimal("1.000000")
    await settle_run_budget(session, run_id=run_id, actual_usd=Decimal("0.250000"))
    assert await _reserved_for(session) == Decimal("0.000000")
    rows = await _reservation_rows(session, run_id=run_id)
    assert rows[0].state == RESERVATION_STATE_SETTLED
    assert rows[0].settled_usd == Decimal("0.250000")


class TestReservationConfig:
    def test_defaults_used_when_env_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ENV_BUDGET_RESERVATION_USD, raising=False)
        monkeypatch.delenv(ENV_BUDGET_OVERSHOOT_TOLERANCE_USD, raising=False)

        estimate, tolerance = resolve_budget_reservation_config()

        assert estimate == DEFAULT_BUDGET_RESERVATION_USD
        assert tolerance == DEFAULT_BUDGET_OVERSHOOT_TOLERANCE_USD

    def test_env_overrides_are_read_per_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_BUDGET_RESERVATION_USD, "0.25")
        monkeypatch.setenv(ENV_BUDGET_OVERSHOOT_TOLERANCE_USD, "2.5")

        estimate, tolerance = resolve_budget_reservation_config()

        assert estimate == Decimal("0.250000")
        assert tolerance == Decimal("2.500000")

    def test_blank_env_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_BUDGET_RESERVATION_USD, "")

        estimate, _tolerance = resolve_budget_reservation_config()

        assert estimate == DEFAULT_BUDGET_RESERVATION_USD

    def test_malformed_env_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_BUDGET_RESERVATION_USD, "not-a-number")

        estimate, _tolerance = resolve_budget_reservation_config()

        assert estimate == DEFAULT_BUDGET_RESERVATION_USD

    @pytest.mark.parametrize("raw", ["-1", "nan", "inf"])
    def test_out_of_range_env_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
        monkeypatch.setenv(ENV_BUDGET_RESERVATION_USD, raw)

        estimate, _tolerance = resolve_budget_reservation_config()

        assert estimate == DEFAULT_BUDGET_RESERVATION_USD


class TestBudgetReservationAdmission:
    async def test_no_limit_creates_no_reservation(self, session: AsyncSession) -> None:
        await _seed_org(session)

        reserved = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        assert reserved is None
        assert not await _reservation_rows(session)

    async def test_sequential_admissions_cannot_jointly_overshoot_the_org_limit(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("2.00"))

        first = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        second = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        assert first == Decimal("1.000000")
        assert second == Decimal("1.000000")
        assert await _reserved_for(session) == Decimal("2.000000")
        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        exc = excinfo.value
        assert exc.code == "budget.reservation_exceeded"
        assert exc.scope == "organisation"
        assert exc.detail["error"] == "budget.reservation_exceeded"
        assert exc.detail["scope"] == "organisation"
        assert exc.detail["limit_usd"] == "2.000000"
        assert exc.detail["spent_usd"] == "0.000000"
        assert exc.detail["reserved_usd"] == "2.000000"
        assert exc.detail["estimate_usd"] == "1.000000"
        assert exc.detail["tolerance_usd"] == "0.000000"
        assert exc.detail["day"] == _TODAY.isoformat()
        assert "scope=organisation" in exc.event_detail()
        assert await _reserved_for(session) == Decimal("2.000000")

    async def test_configured_tolerance_allows_only_the_configured_overshoot(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_BUDGET_OVERSHOOT_TOLERANCE_USD, "1.00")
        await _seed_org(session, daily_spend_limit=Decimal("1.00"))

        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        second = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        assert second == Decimal("1.000000")
        assert await _reserved_for(session) == Decimal("2.000000")
        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        assert excinfo.value.detail["tolerance_usd"] == "1.000000"

    async def test_configured_estimate_is_reserved(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_BUDGET_RESERVATION_USD, "0.25")
        await _seed_org(session, daily_spend_limit=Decimal("0.50"))

        first = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        second = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        assert first == Decimal("0.250000")
        assert second == Decimal("0.250000")
        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        assert excinfo.value.detail["estimate_usd"] == "0.250000"

    async def test_recorded_ledger_spend_counts_towards_the_budget(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("3.00"))
        await _seed_ledger_spend(session, Decimal("2.00"))

        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)
        assert excinfo.value.detail["spent_usd"] == "2.000000"
        assert excinfo.value.detail["reserved_usd"] == "1.000000"

    async def test_team_limit_enforces_team_scope_and_org_limit_absent_skips_org_scope(self, session: AsyncSession) -> None:
        await _seed_org(session)
        await _seed_team(session, daily_spend_limit=Decimal("1.00"))

        await reserve_run_budget(session, org_id=_ORG, team_id=_TEAM, run_id=uuid.uuid4(), now=_NOW)

        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=_TEAM, run_id=uuid.uuid4(), now=_NOW)
        assert excinfo.value.scope == "team"
        assert excinfo.value.detail["scope"] == "team"
        assert excinfo.value.detail["reserved_usd"] == "1.000000"
        rows = await _reservation_rows(session)
        assert len(rows) == 1
        assert rows[0].scope_key == budget_team_scope_key(_TEAM)
        assert await _reserved_for(session, scope_key=budget_team_scope_key(_TEAM)) == Decimal("1.000000")

    async def test_team_denial_rolls_back_the_org_scope_reservation(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        await _seed_team(session, daily_spend_limit=Decimal("1.00"))
        await reserve_run_budget(session, org_id=_ORG, team_id=_TEAM, run_id=uuid.uuid4(), now=_NOW)

        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await reserve_run_budget(session, org_id=_ORG, team_id=_TEAM, run_id=uuid.uuid4(), now=_NOW)

        assert excinfo.value.scope == "team"
        assert await _reserved_for(session) == Decimal("1.000000")
        assert await _reserved_for(session, scope_key=budget_team_scope_key(_TEAM)) == Decimal("1.000000")
        rows = await _reservation_rows(session)
        assert len(rows) == 2
        assert {row.scope_key for row in rows} == {BUDGET_SCOPE_ORGANISATION, budget_team_scope_key(_TEAM)}

    async def test_team_scope_absent_when_run_has_no_team(self, session: AsyncSession) -> None:
        await _seed_org(session)
        await _seed_team(session, daily_spend_limit=Decimal("0.50"))

        reserved = await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=uuid.uuid4(), now=_NOW)

        assert reserved is None
        assert not await _reservation_rows(session)

    async def test_sum_created_at_day_spend_scopes_to_day_and_team(self, session: AsyncSession) -> None:
        await _seed_org(session)
        await _seed_ledger_spend(session, Decimal("1.50"))
        await _seed_ledger_spend(session, Decimal("0.75"), team_id=_TEAM)
        await _seed_ledger_spend(session, Decimal("9.00"), run_date=_TODAY - timedelta(days=1))

        org_total = await sum_created_at_day_spend(session, org_id=_ORG, day_start=_NOW.replace(hour=0, minute=0, second=0, microsecond=0))
        team_total = await sum_created_at_day_spend(session, org_id=_ORG, day_start=_NOW.replace(hour=0, minute=0, second=0, microsecond=0), team_id=_TEAM)

        assert org_total == Decimal("1.500000")
        assert team_total == Decimal("0.750000")


class TestBudgetReconciliation:
    async def test_settle_records_actual_spend_and_decrements_the_counter(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("5.00"))
        run_id = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)

        settled = await settle_run_budget(session, run_id=run_id, actual_usd=Decimal("0.400000"))

        assert settled == 1
        rows = await _reservation_rows(session, run_id=run_id)
        assert rows[0].state == RESERVATION_STATE_SETTLED
        assert rows[0].settled_usd == Decimal("0.400000")
        assert rows[0].settled_at is not None
        assert await _reserved_for(session) == Decimal("0.000000")
        assert await settle_run_budget(session, run_id=run_id, actual_usd=Decimal("0.400000")) == 0

    async def test_release_without_actual_spend_marks_released(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("5.00"))
        run_id = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)

        released = await settle_run_budget(session, run_id=run_id)

        assert released == 1
        rows = await _reservation_rows(session, run_id=run_id)
        assert rows[0].state == RESERVATION_STATE_RELEASED
        assert rows[0].settled_usd is None
        assert await _reserved_for(session) == Decimal("0.000000")

    async def test_release_abandoned_reservations_releases_terminal_and_missing_runs(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        completed_run = await _seed_run(session, status="complete")
        failed_run = await _seed_run(session, status="failed")
        pending_run = await _seed_run(session, status="pending")
        missing_run = uuid.uuid4()
        for run_id in (completed_run, failed_run, pending_run, missing_run):
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)

        released = await release_abandoned_budget_reservations(session)

        assert released == 3
        assert await _reserved_for(session) == Decimal("1.000000")
        states = {row.run_id: row.state for row in await _reservation_rows(session)}
        assert states[completed_run] == RESERVATION_STATE_RELEASED
        assert states[failed_run] == RESERVATION_STATE_RELEASED
        assert states[missing_run] == RESERVATION_STATE_RELEASED
        assert states[pending_run] == RESERVATION_STATE_ACTIVE

    def test_error_detail_and_message_serialize_money(self) -> None:
        exc = _raise_error()

        assert exc.detail["error"] == "budget.reservation_exceeded"
        assert exc.detail["limit_usd"] == "2.000000"
        assert exc.detail["spent_usd"] == "0.500000"
        assert exc.detail["reserved_usd"] == "1.000000"
        assert exc.detail["estimate_usd"] == "1.000000"
        assert exc.detail["tolerance_usd"] == "0.250000"
        assert exc.detail["day"] == _TODAY.isoformat()
        assert "budget reservation exceeded" in exc.detail["detail"]
        assert str(exc) == exc.detail["detail"]


class TestBudgetReservationRetention:
    async def test_prune_deletes_only_terminal_rows_older_than_the_window(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        old = _NOW - timedelta(days=RUN_BUDGET_RESERVATION_RETENTION_DAYS + 1)
        recent = _NOW - timedelta(days=1)

        old_settled = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=old_settled, now=_NOW)
        await settle_run_budget(session, run_id=old_settled, actual_usd=Decimal("0.250000"))
        old_released = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=old_released, now=_NOW)
        await settle_run_budget(session, run_id=old_released)
        old_active = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=old_active, now=_NOW)
        recent_settled = uuid.uuid4()
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=recent_settled, now=_NOW)
        await settle_run_budget(session, run_id=recent_settled, actual_usd=Decimal("0.250000"))

        for run_id, created_at, settled_at in (
            (old_settled, old, old),
            (old_released, old, old),
            (old_active, old, None),
            (recent_settled, old, recent),
        ):
            row = (await _reservation_rows(session, run_id=run_id))[0]
            row.created_at = created_at
            if settled_at is not None:
                row.settled_at = settled_at
        await session.flush()
        old_terminal_no_settled_at = await _seed_terminal_row(
            session,
            state=RESERVATION_STATE_RELEASED,
            created_at=old,
        )
        recent_terminal_no_settled_at = await _seed_terminal_row(
            session,
            state=RESERVATION_STATE_SETTLED,
            created_at=recent,
        )

        deleted = await prune_terminal_budget_reservations(session, now=_NOW)

        assert deleted == 3
        remaining = {row.run_id for row in await _reservation_rows(session)}
        assert remaining == {old_active, recent_settled, recent_terminal_no_settled_at}
        assert old_terminal_no_settled_at not in remaining
        assert await _reserved_for(session) == Decimal("1.000000")

    async def test_prune_drains_in_batches_and_is_idempotent(self, session: AsyncSession) -> None:
        await _seed_org(session)
        old = _NOW - timedelta(days=RUN_BUDGET_RESERVATION_RETENTION_DAYS + 1)
        for _ in range(5):
            await _seed_terminal_row(
                session,
                state=RESERVATION_STATE_RELEASED,
                created_at=old,
                settled_at=old,
            )

        deleted = await prune_terminal_budget_reservations(session, batch_size=2, now=_NOW)

        assert deleted == 5
        assert not await _reservation_rows(session)
        assert await prune_terminal_budget_reservations(session, batch_size=2, now=_NOW) == 0

    async def test_prune_caps_batches_per_tick_and_resumes_next_tick(self, session: AsyncSession) -> None:
        await _seed_org(session)
        old = _NOW - timedelta(days=RUN_BUDGET_RESERVATION_RETENTION_DAYS + 1)
        for _ in range(3):
            await _seed_terminal_row(
                session,
                state=RESERVATION_STATE_SETTLED,
                created_at=old,
                settled_at=old,
            )

        first = await prune_terminal_budget_reservations(session, batch_size=2, max_batches=1, now=_NOW)
        assert first == 2
        assert len(await _reservation_rows(session)) == 1
        second = await prune_terminal_budget_reservations(session, batch_size=2, max_batches=1, now=_NOW)
        assert second == 1
        assert not await _reservation_rows(session)

    async def test_prune_rejects_non_positive_retention(self, session: AsyncSession) -> None:
        await _seed_org(session)

        with pytest.raises(ValueError, match="retention_days"):
            await prune_terminal_budget_reservations(session, retention_days=0)

    async def test_delete_reservations_for_runs_releases_active_rows_and_keeps_other_runs(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        run_a = uuid.uuid4()
        run_b = uuid.uuid4()
        run_c = uuid.uuid4()
        for run_id in (run_a, run_b, run_c):
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)
        await settle_run_budget(session, run_id=run_b, actual_usd=Decimal("0.500000"))

        deleted = await delete_run_budget_reservations_for_runs(session, run_ids=[run_a, run_b])

        assert deleted == 2
        remaining = await _reservation_rows(session)
        assert len(remaining) == 1
        assert remaining[0].run_id == run_c
        assert remaining[0].state == RESERVATION_STATE_ACTIVE
        assert await _reserved_for(session) == Decimal("1.000000")
        assert await delete_run_budget_reservations_for_runs(session, run_ids=[]) == 0

    async def test_purge_runs_removes_reservation_rows_and_releases_counter(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        old_run = await _seed_run(
            session,
            status="complete",
            created_at=_NOW - timedelta(days=20),
            completed_at=_NOW - timedelta(days=10),
        )
        kept_run = await _seed_run(
            session,
            status="complete",
            created_at=_NOW - timedelta(days=20),
            completed_at=_NOW - timedelta(days=1),
        )
        for run_id in (old_run, kept_run):
            await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=run_id, now=_NOW)

        result = await purge_runs(session, older_than=(_NOW - timedelta(days=5)).date().isoformat())

        assert result == {"deleted_run_count": 1}
        assert {row.run_id for row in await _reservation_rows(session)} == {kept_run}
        assert await _reserved_for(session) == Decimal("1.000000")

    async def test_batch_delete_old_terminal_runs_removes_reservation_rows_and_releases_counter(self, session: AsyncSession) -> None:
        await _seed_org(session, daily_spend_limit=Decimal("10.00"))
        old_run = await _seed_run(
            session,
            status="complete",
            created_at=datetime.now(UTC) - timedelta(days=10),
        )
        await reserve_run_budget(session, org_id=_ORG, team_id=None, run_id=old_run, now=_NOW)

        deleted = await batch_delete_old_terminal_runs(session, max_age_days=1)

        assert deleted == 1
        assert not await _reservation_rows(session)
        assert await _reserved_for(session) == Decimal("0.000000")


async def _seed_create_run_context(session: AsyncSession, *, daily_spend_limit: Decimal | None) -> None:
    from tests.helpers.run_binding import seed_bound_local_profile

    await _seed_org(session, daily_spend_limit=daily_spend_limit)
    await _seed_team(session)
    session.add(
        Pipeline(
            id=_PIPELINE,
            organisation_id=_ORG,
            name="budget pipeline",
            account_id=_ORG,
            visibility="org",
            owner_team_id=_TEAM,
        )
    )
    await session.flush()
    profile_id = await seed_bound_local_profile(session, org_id=_ORG, account_id=_ORG)
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json={"nodes": [], "edges": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            run_context_defaults={},
            environment_profile_id=profile_id,
        )
    )
    await session.flush()


async def _create(session: AsyncSession) -> Run:
    return await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={"data": 1},
    )


class TestCreateRunBudgetGate:
    async def test_create_run_reserves_and_refuses_the_second_run_over_the_limit(self, session: AsyncSession) -> None:
        await _seed_create_run_context(session, daily_spend_limit=Decimal("1.00"))

        run = await _create(session)

        rows = await _reservation_rows(session, run_id=run.id)
        assert len(rows) == 1
        assert rows[0].scope_key == BUDGET_SCOPE_ORGANISATION
        assert rows[0].state == RESERVATION_STATE_ACTIVE
        assert rows[0].estimated_usd == Decimal("1.000000")
        with pytest.raises(BudgetReservationExceededError) as excinfo:
            await _create(session)
        assert excinfo.value.detail["scope"] == "organisation"
        run_count = int((await session.execute(select(func.count()).select_from(Run))).scalar_one())
        assert run_count == 1

    async def test_cancellation_releases_the_reservation(self, session: AsyncSession) -> None:
        await _seed_create_run_context(session, daily_spend_limit=Decimal("5.00"))
        run = await _create(session)

        await request_cancellation(session, run.id)

        rows = await _reservation_rows(session, run_id=run.id)
        assert rows[0].state == RESERVATION_STATE_RELEASED
        assert await _reserved_for(session, run_date=rows[0].run_date) == Decimal("0.000000")

    async def test_guardrail_blocked_terminal_run_releases_the_reservation(self, session: AsyncSession) -> None:
        await _seed_create_run_context(session, daily_spend_limit=Decimal("5.00"))
        interception = _GuardrailInterception(
            payload={"data": 1},
            results=[],
            redactions=[],
            blocked=True,
            block_message="blocked by guardrail",
            blocking_check_name="guard",
            observed_by_check={},
            summary_json=None,
        )
        with patch("farna.db.crud.run._run_ingestion_guardrails", new=AsyncMock(return_value=(interception, []))):
            run = await _create(session)

        assert run.status == "check_failed"
        rows = await _reservation_rows(session, run_id=run.id)
        assert rows[0].state == RESERVATION_STATE_RELEASED
        assert await _reserved_for(session, run_date=rows[0].run_date) == Decimal("0.000000")


class TestHelperEdges:
    def test_money_text_falls_back_to_zero_when_quantize_overflows(self) -> None:
        from farna.db.crud import daily_run_count as drc

        assert drc._money_text(Decimal("1e50")) == "0.000000"

    def test_decimal_or_none_parses_and_rejects(self) -> None:
        from farna.db.crud import daily_run_count as drc

        assert drc._decimal_or_none(True) is None
        assert drc._decimal_or_none("abc") is None
        assert drc._decimal_or_none(object()) is None
        assert drc._decimal_or_none(Decimal("NaN")) is None
        assert drc._decimal_or_none("1.5") == Decimal("1.5")
        assert drc._decimal_or_none(2) == Decimal(2)
        assert drc._decimal_or_none(Decimal("3.0")) == Decimal("3.0")

    def test_dialect_name_logs_and_defaults_to_postgresql_when_bind_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        from farna.db.crud import daily_run_count as drc

        session = AsyncMock()
        session.get_bind = lambda: (_ for _ in ()).throw(RuntimeError("no bind"))
        with caplog.at_level("WARNING", logger="farna.db.crud.daily_run_count"):
            assert drc._dialect_name(session) == "postgresql"
        assert any(record.message == "budget_reservation.dialect_detection_failed" for record in caplog.records)

    def test_coerce_decimal_or_none_non_negative_bound(self) -> None:
        from farna.db.crud.daily_run_count import coerce_decimal_or_none

        assert coerce_decimal_or_none("-1") == Decimal(-1)
        assert coerce_decimal_or_none("-1", non_negative=True) is None
        assert coerce_decimal_or_none("1.5", non_negative=True) == Decimal("1.5")
        assert coerce_decimal_or_none(Decimal(2), non_negative=True) == Decimal(2)
        assert coerce_decimal_or_none(False, non_negative=True) is None

    def test_postgres_bindings_keep_native_types(self) -> None:
        from farna.db.crud import daily_run_count as drc

        uid = uuid.uuid4()
        assert drc._numeric_bind("postgresql", Decimal("1.5")) == Decimal("1.5")
        assert drc._uuid_bind("postgresql", uid) == str(uid)
        assert drc._date_bind("postgresql", date(2026, 12, 28)) == date(2026, 12, 28)

    def test_reservation_actual_usd_normalises_values(self) -> None:
        from farna.db.crud import run as run_crud

        assert run_crud._reservation_actual_usd(Decimal("1.5")) == Decimal("1.5")
        assert run_crud._reservation_actual_usd(Decimal(-1)) is None
        assert run_crud._reservation_actual_usd(Decimal("NaN")) is None
        assert run_crud._reservation_actual_usd(True) is None
        assert run_crud._reservation_actual_usd("bad") is None
        assert run_crud._reservation_actual_usd("2.5") == Decimal("2.5")
        assert run_crud._reservation_actual_usd(3) == Decimal(3)
        assert run_crud._reservation_actual_usd(object()) is None

    @staticmethod
    def _nested_session() -> MagicMock:
        session = AsyncMock()
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=None)
        cm.__aexit__ = AsyncMock(return_value=False)
        session.begin_nested = MagicMock(return_value=cm)
        return session

    async def test_settle_best_effort_calls_settle(self) -> None:
        from farna.db.crud import run as run_crud

        session = self._nested_session()
        settle = AsyncMock()
        with patch.object(run_crud, "settle_run_budget", new=settle):
            await run_crud._settle_reservation_best_effort(session, run_id=uuid.uuid4(), actual_usd=None)

        settle.assert_awaited_once()

    async def test_settle_best_effort_reraises_cancelled(self) -> None:
        from farna.db.crud import run as run_crud

        session = self._nested_session()
        with (
            patch.object(run_crud, "settle_run_budget", new=AsyncMock(side_effect=asyncio.CancelledError())),
            pytest.raises(asyncio.CancelledError),
        ):
            await run_crud._settle_reservation_best_effort(session, run_id=uuid.uuid4(), actual_usd=None)

    async def test_settle_best_effort_swallows_failure(self) -> None:
        from farna.db.crud import run as run_crud

        session = self._nested_session()
        settle = AsyncMock(side_effect=RuntimeError("db down"))
        with patch.object(run_crud, "settle_run_budget", new=settle):
            await run_crud._settle_reservation_best_effort(session, run_id=uuid.uuid4(), actual_usd=None)
        settle.assert_awaited_once()

    async def test_release_terminal_run_skips_non_uuid_and_settles_uuid(self) -> None:
        from farna.db.crud import run as run_crud

        session = AsyncMock()
        settle = AsyncMock()
        with patch.object(run_crud, "_settle_reservation_best_effort", new=settle):
            await run_crud._release_reservation_for_terminal_run(session, MagicMock(id="not-a-uuid"))
            settle.assert_not_awaited()
            await run_crud._release_reservation_for_terminal_run(session, MagicMock(id=uuid.uuid4(), total_cost_usd=Decimal("0.750000")))
        settle.assert_awaited_once()
        assert settle.await_args.kwargs["actual_usd"] == Decimal("0.750000")

    async def test_cancel_run_row_found_releases_reservation(self) -> None:
        from farna.db.crud import run as run_crud

        session = AsyncMock()
        result = MagicMock()
        result.fetchone = MagicMock(return_value=(uuid.uuid4(),))
        session.execute = AsyncMock(return_value=result)
        settle = AsyncMock()
        with patch.object(run_crud, "_settle_reservation_best_effort", new=settle):
            cancelled = await run_crud.cancel_run(session, uuid.uuid4())

        assert cancelled is not None
        settle.assert_awaited_once()
        assert settle.await_args.kwargs["actual_usd"] is None

    async def test_cancel_run_row_missing_returns_none(self) -> None:
        from farna.db.crud import run as run_crud

        session = AsyncMock()
        result = MagicMock()
        result.fetchone = MagicMock(return_value=None)
        session.execute = AsyncMock(return_value=result)
        settle = AsyncMock()
        with patch.object(run_crud, "_settle_reservation_best_effort", new=settle):
            assert await run_crud.cancel_run(session, uuid.uuid4()) is None
        settle.assert_not_awaited()
