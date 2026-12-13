"""Differential proof that org-level cost attribution never double-counts.

FAR-3249 property 3. The daily ledger (``org_daily_run_counts``) is keyed
``(organisation_id, team_id, run_date)`` and the WRITER records a team-owned
run TWICE: once on the org-level row (``team_id IS NULL``) and once on the
team-scoped row. So the org-level row already includes every team-owned run,
and any ORG-LEVEL aggregate that omits the org-level predicate
(:func:`farna.db.crud.daily_run_count.org_level_predicate` — ``team_id IS
NULL``) double-counts every team run. Two sites were once shipped with the
omission, so the prior is "there may be more".

This module seeds a mixed org/team dataset in a real (in-memory SQLite)
database and runs an INDEPENDENT reference implementation of the sum and the
attribution beside every session-callable aggregate site, asserting they agree:

* ``get_org_spend_total`` (crud)                  — org-level SUM
* ``get_daily_run_counts``                        — org-only rows
* ``_sum_created_at_day``                         — the limit-check SUM
* ``get_cost_report(group_by="org" | "team")``    — the report aggregate
* ``get_cost_export_rows(group_by="team")``       — the export aggregate
* ``_load_org_run_count``                         — the report's run count
* ``_load_annotations_by_team``                   — refused/clamped annotations
* ``dashboard._ledger_spend_window``              — the dashboard spend figure
* ``dashboard._load_trend_run_and_spend``         — the dashboard trend series
* ``quality_report._query_weekly_agg``            — the weekly quality summary
* ``weekly_digest._load_cost_fact``               — the digest spend fact
* ``probe._org_row_watch``                        — the ledger health watch

The empty case is deliberately NOT asserted: with no team rows, a predicate
omission is invisible, so every assertion below runs against a dataset that
HAS team rows.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.dashboard import _ledger_spend_window, _load_trend_run_and_spend
from farna.core.cost_controller import (
    _load_annotations_by_team,
    _load_org_run_count,
    _sum_created_at_day,
    check_and_record_spend,
    get_cost_export_rows,
    get_cost_report,
)
from farna.core.cost_controller.probe import _org_row_watch
from farna.core.reports.quality_report import _query_weekly_agg
from farna.core.reports.weekly_digest import _load_cost_fact
from farna.db.crud.daily_run_count import get_daily_run_counts, get_org_spend_total
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.organisation import Organisation
from farna.db.models.team import Team

#: Only the tables this proof reads or seeds. ``create_all`` is filtered to
#: them so the fixture cannot drag the whole schema (and its Postgres-only
#: DDL) into an in-memory SQLite database.
_TABLE_NAMES = frozenset({"accounts", "organisations", "teams", "org_daily_run_counts"})

#: Amounts are 2dp so a Decimal -> float -> Decimal round trip through the
#: reporting surfaces (``_safe_float``) is exact and the comparison is a real
#: equality rather than a tolerance test.
_DAY_ZERO = Decimal("100.25")
_TEAM_STEP = Decimal("7.75")


@dataclass(frozen=True)
class LedgerRow:
    """One seeded ledger row (the reference implementation's input)."""

    day: date
    team_id: uuid.UUID | None
    run_count: int
    spend: Decimal
    refused: Decimal = Decimal(0)
    clamped: bool = False


@dataclass(frozen=True)
class SeededLedger:
    """The seeded dataset plus the bounds a test needs to build a reference."""

    org_id: uuid.UUID
    team_a: uuid.UUID
    team_b: uuid.UUID
    today: date
    rows: tuple[LedgerRow, ...]

    def window(self, *, start: date | None = None, end: date | None = None, end_exclusive: bool = False) -> list[LedgerRow]:
        """Rows inside ``[start, end]`` (or ``[start, end)`` when exclusive)."""
        selected: list[LedgerRow] = []
        for row in self.rows:
            if start is not None and row.day < start:
                continue
            if end is not None:
                if end_exclusive and row.day >= end:
                    continue
                if not end_exclusive and row.day > end:
                    continue
            selected.append(row)
        return selected

    @property
    def org_rows(self) -> list[LedgerRow]:
        return [row for row in self.rows if row.team_id is None]

    @property
    def team_rows(self) -> list[LedgerRow]:
        return [row for row in self.rows if row.team_id is not None]


def _spend(rows: Iterable[LedgerRow]) -> Decimal:
    """Reference SUM of ``total_spend_usd`` over *rows*."""
    return sum((row.spend for row in rows), Decimal(0))


def _runs(rows: Iterable[LedgerRow]) -> int:
    """Reference SUM of ``run_count`` over *rows*."""
    return sum(row.run_count for row in rows)


def _refused(rows: Iterable[LedgerRow]) -> Decimal:
    return sum((row.refused for row in rows), Decimal(0))


def _clamped_spend(rows: Iterable[LedgerRow]) -> Decimal:
    return sum((row.spend for row in rows if row.clamped), Decimal(0))


def _as_decimal(value: Any) -> Decimal:
    """Compare a reporting float against a Decimal without a tolerance."""
    assert value is not None
    return Decimal(str(value))


async def _seed_org_and_team(session: AsyncSession) -> tuple[Organisation, Account, Team]:
    """Seed one organisation, one account and one team (the minimum the writer reads)."""
    org = Organisation(
        id=uuid.uuid4(),
        name="Cost Attribution Org",
        slug=f"cost-attr-{uuid.uuid4().hex[:10]}",
        settings_json={},
        otel_config_json={},
    )
    account = Account(
        id=uuid.uuid4(),
        email=f"cost-attr-{uuid.uuid4().hex[:10]}@example.test",
        display_name="Cost Seed",
        password_hash="not-a-real-hash",
    )
    session.add_all([org, account])
    await session.flush()
    team = Team(
        id=uuid.uuid4(),
        organisation_id=org.id,
        name=f"Team {uuid.uuid4().hex[:6]}",
        account_id=account.id,
        notification_endpoints=[],
        settings={},
    )
    session.add(team)
    await session.flush()
    return org, account, team


async def _seed_mixed_ledger(session: AsyncSession) -> SeededLedger:
    """Seed org-level rows for six days plus two teams' rows on disjoint days.

    The org row of every day carries the WHOLE day's spend (org-only runs plus
    the same day's team-owned runs), which is exactly what the writer records.
    The team rows break that same spend out by team, so a SUM over all rows
    counts every team-owned run twice.
    """
    org, _account, team_a = await _seed_org_and_team(session)
    team_b = Team(
        id=uuid.uuid4(),
        organisation_id=org.id,
        name=f"Team {uuid.uuid4().hex[:6]}",
        account_id=_account.id,
        notification_endpoints=[],
        settings={},
    )
    session.add(team_b)
    await session.flush()

    today = datetime.now(UTC).date()
    rows: list[LedgerRow] = []
    for offset in range(6):
        day = today - timedelta(days=offset)
        # Team rows exist on disjoint days, so the reference attribution can
        # tell "org-only spend" apart from "team-owned spend".
        team_id: uuid.UUID | None = None
        if offset < 3:
            team_id = team_a.id
        elif offset >= 3:
            team_id = team_b.id
        team_spend = _TEAM_STEP * Decimal(offset + 1)

        if team_id is not None:
            rows.append(
                LedgerRow(
                    day=day,
                    team_id=team_id,
                    run_count=1,
                    spend=team_spend,
                    refused=Decimal("0.50") if offset == 0 else Decimal(0),
                    clamped=offset == 1,
                )
            )
        # The org-level row includes an org-only portion ON TOP of the team
        # portion, so no team sum can ever equal the org total.
        org_only = _DAY_ZERO + Decimal(offset)
        rows.append(
            LedgerRow(
                day=day,
                team_id=None,
                run_count=1 + (1 if team_id is not None else 0),
                spend=org_only + team_spend,
                refused=Decimal("1.25") if offset == 2 else Decimal(0),
                clamped=offset == 4,
            )
        )

    for row in rows:
        session.add(
            OrgDailyRunCount(
                organisation_id=org.id,
                team_id=row.team_id,
                run_date=row.day,
                run_count=row.run_count,
                total_spend_usd=row.spend,
                refused_spend_usd=row.refused,
                clamped=row.clamped,
            )
        )
    await session.flush()

    return SeededLedger(
        org_id=org.id,
        team_a=team_a.id,
        team_b=team_b.id,
        today=today,
        rows=tuple(rows),
    )


@pytest.fixture
async def seeded() -> AsyncGenerator[tuple[AsyncSession, SeededLedger], None]:
    """An in-memory SQLite database with the mixed org/team ledger seeded."""
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        tables = [table for table in Base.metadata.sorted_tables if table.name in _TABLE_NAMES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        ledger = await _seed_mixed_ledger(session)
        yield session, ledger
    await engine.dispose()


class TestOrgLevelAggregatesNeverCountTeamRows:
    """Every org-level aggregate equals the reference org-row sum, not the naive total."""

    async def test_org_spend_total_equals_reference_org_rows(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded

        total = await get_org_spend_total(session, org_id=ledger.org_id)

        expected = _spend(ledger.org_rows)
        naive = _spend(ledger.rows)
        assert isinstance(total, Decimal)
        assert total == expected
        # The naive all-rows sum is the double count the predicate removes.
        assert naive > expected
        assert naive - expected == _spend(ledger.team_rows)

    async def test_org_spend_total_since_window(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        since = ledger.today - timedelta(days=3)

        total = await get_org_spend_total(session, org_id=ledger.org_id, since=since)

        expected = _spend(row for row in ledger.org_rows if row.day >= since)
        assert total == expected

    async def test_get_daily_run_counts_org_only_returns_org_rows(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded

        rows = await get_daily_run_counts(session, org_id=ledger.org_id, team_id=None)

        assert len(rows) == len(ledger.org_rows)
        assert all(row.team_id is None for row in rows)
        assert sum((row.total_spend_usd for row in rows), Decimal(0)) == _spend(ledger.org_rows)

    async def test_created_at_day_sum_reads_the_org_row(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        total = await _sum_created_at_day(session, org_id=ledger.org_id, day_start=day_start, _run_id=None)

        today_org = [row for row in ledger.org_rows if row.day == ledger.today]
        assert len(today_org) == 1
        assert total == today_org[0].spend
        # A SUM without the org-level predicate would add today's team row too.
        today_all = [row for row in ledger.rows if row.day == ledger.today]
        assert _spend(today_all) > total

    async def test_cost_report_org_group_matches_reference(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        month_start = ledger.today.replace(day=1)

        report = await get_cost_report(session, org_id=ledger.org_id, group_by="org", period="month")

        org_in_month = [row for row in ledger.org_rows if row.day >= month_start]
        assert len(report) == 1
        assert _as_decimal(report[0]["total_spend_usd"]) == _spend(org_in_month)
        assert report[0]["total_runs"] == _runs(org_in_month)
        assert report[0]["entity_id"] == str(ledger.org_id)

    async def test_cost_report_team_group_is_each_team_only(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        month_start = ledger.today.replace(day=1)

        report = await get_cost_report(session, org_id=ledger.org_id, group_by="team", period="month")
        by_team = {row["entity_id"]: row for row in report}

        # The independent reference: each team's own rows inside the window.
        expected: dict[str, tuple[Decimal, int]] = {}
        for row in ledger.team_rows:
            if row.day < month_start:
                continue
            key = str(row.team_id)
            spend, runs = expected.get(key, (Decimal(0), 0))
            expected[key] = (spend + row.spend, runs + row.run_count)

        assert set(by_team) == set(expected)
        for key, (spend, runs) in expected.items():
            assert _as_decimal(by_team[key]["total_spend_usd"]) == spend
            assert by_team[key]["total_runs"] == runs
        # The team report never contains the org-level row ...
        assert str(ledger.org_id) not in by_team
        # ... and its total is team-owned spend, never the org total (which also
        # carries the org-only portion).
        team_total = sum((_as_decimal(row["total_spend_usd"]) for row in report), Decimal(0))
        org_total = _spend(row for row in ledger.org_rows if row.day >= month_start)
        assert team_total < org_total

    async def test_cost_export_team_group_equals_the_team_report(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded

        export_rows = await get_cost_export_rows(session, org_id=ledger.org_id, group_by="team", period="month")
        report_rows = await get_cost_report(session, org_id=ledger.org_id, group_by="team", period="month")

        assert export_rows == report_rows

    async def test_org_run_count_reads_org_rows_only(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        since = ledger.today - timedelta(days=5)

        run_count = await _load_org_run_count(session, org_id=ledger.org_id, since=since)

        expected = _runs(row for row in ledger.org_rows if row.day >= since)
        naive = _runs(row for row in ledger.rows if row.day >= since)
        assert run_count == expected
        assert naive > expected

    async def test_annotations_split_org_and_team_keys(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        since = ledger.today - timedelta(days=5)

        annotations = await _load_annotations_by_team(session, org_id=ledger.org_id, since=since)

        org_rows = [row for row in ledger.org_rows if row.day >= since]
        org_refused = _refused(org_rows)
        org_clamped = _clamped_spend(org_rows)
        assert _as_decimal(annotations["__org__"]["refused_total_usd"]) == org_refused
        assert _as_decimal(annotations["__org__"]["clamped_total_usd"]) == org_clamped
        # Each team's annotation is that team's rows, not the org row's figure.
        for team_id in (ledger.team_a, ledger.team_b):
            team_rows = [row for row in ledger.team_rows if row.team_id == team_id and row.day >= since]
            entry = annotations[str(team_id)]
            expected_refused = _refused(team_rows)
            if expected_refused > 0:
                assert _as_decimal(entry["refused_total_usd"]) == expected_refused
            else:
                assert entry["refused_total_usd"] is None


class TestDashboardAndReportSurfaces:
    """The dashboard, quality report and weekly digest agree with the reference."""

    async def test_ledger_spend_window_is_org_level(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        start = ledger.today - timedelta(days=5)
        end = ledger.today + timedelta(days=1)

        value = await _ledger_spend_window(session, ledger.org_id, start, end)

        expected = _spend(row for row in ledger.org_rows if start <= row.day < end)
        assert _as_decimal(value) == expected

    async def test_trend_series_carries_one_org_point_per_day(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        start = ledger.today - timedelta(days=5)

        run_counts, token_spend = await _load_trend_run_and_spend(session, ledger.org_id, start)

        reference = sorted((row for row in ledger.org_rows if row.day >= start), key=lambda row: row.day)
        assert [point["date"] for point in run_counts] == [str(row.day) for row in reference]
        assert [point["run_count"] for point in run_counts] == [row.run_count for row in reference]
        assert [_as_decimal(point["total_spend_usd"]) for point in token_spend] == [row.spend for row in reference]
        # One point per DAY — a team row leaking in would duplicate a date.
        assert len({point["date"] for point in run_counts}) == len(reference)

    async def test_weekly_quality_summary_is_org_level(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        start = ledger.today - timedelta(days=5)
        end = ledger.today

        summary = await _query_weekly_agg(session, ledger.org_id, start, end)

        window = [row for row in ledger.org_rows if start <= row.day <= end]
        assert summary["run_count"] == _runs(window)
        assert _as_decimal(summary["total_spend"]) == _spend(window)

    async def test_weekly_digest_cost_fact_is_org_level(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        month_start = ledger.today.replace(day=1)
        period = {
            "start": datetime.combine(month_start, datetime.min.time(), tzinfo=UTC).isoformat(),
            "end": datetime.combine(ledger.today + timedelta(days=1), datetime.min.time(), tzinfo=UTC).isoformat(),
        }

        fact = await _load_cost_fact(session, ledger.org_id, period)

        expected = _spend(row for row in ledger.org_rows if row.day >= month_start)
        assert _as_decimal(fact["value"]) == expected
        # The source names the org-level scope, so the fact is self-describing.
        assert "org-level rows" in fact["source"]


class TestLedgerHealthWatchReadsTheOrgRow:
    """The probe's ledger watch must be satisfied by the ORG row, never a team row."""

    async def test_missing_org_row_is_a_mismatch_even_when_a_team_row_exists(
        self,
        seeded: tuple[AsyncSession, SeededLedger],
    ) -> None:
        session, ledger = seeded
        day_with_team_only = (ledger.today - timedelta(days=7)).isoformat()
        sample = SimpleNamespace(
            ledger_written=True,
            ledger_refused_at=None,
            started_at=datetime.fromisoformat(day_with_team_only).replace(tzinfo=UTC),
            total_cost_usd=Decimal("5.00"),
        )

        # Seed a team row for that date but NO org row: a watch that summed all
        # rows would be satisfied by the team row and report no mismatch.
        session.add(
            OrgDailyRunCount(
                organisation_id=ledger.org_id,
                team_id=ledger.team_a,
                run_date=date.fromisoformat(day_with_team_only),
                run_count=1,
                total_spend_usd=Decimal("5.00"),
            )
        )
        await session.flush()

        assert await _org_row_watch(session, ledger.org_id, [sample]) == 1

    async def test_sufficient_org_row_is_not_a_mismatch(self, seeded: tuple[AsyncSession, SeededLedger]) -> None:
        session, ledger = seeded
        day = ledger.today.isoformat()
        sample = SimpleNamespace(
            ledger_written=True,
            ledger_refused_at=None,
            started_at=datetime.fromisoformat(day).replace(tzinfo=UTC),
            total_cost_usd=Decimal("1.00"),
        )

        assert await _org_row_watch(session, ledger.org_id, [sample]) == 0


class TestWriterContract:
    """The writer's org row includes team spend, so a reader must count it once."""

    async def test_team_run_is_written_to_both_rows_and_counted_once(self) -> None:
        engine = create_async_engine("sqlite+aiosqlite://", echo=False)
        async with engine.begin() as conn:
            tables = [table for table in Base.metadata.sorted_tables if table.name in _TABLE_NAMES]
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with maker() as session:
                org, _account, team = await _seed_org_and_team(session)

                approved_org_only, reason_org_only = await check_and_record_spend(
                    session,
                    org_id=org.id,
                    cost_usd=Decimal("10.00"),
                    team_id=None,
                )
                approved_team, reason_team = await check_and_record_spend(
                    session,
                    org_id=org.id,
                    cost_usd=Decimal("7.50"),
                    team_id=team.id,
                )
                await session.flush()

                assert approved_org_only is True
                assert reason_org_only is None
                assert approved_team is True
                assert reason_team is None

                rows = await get_daily_run_counts(session, org_id=org.id)
                org_rows = [row for row in rows if row.team_id is None]
                team_rows = [row for row in rows if row.team_id is not None]
                assert len(org_rows) == 1
                assert len(team_rows) == 1
                # Writer contract: the org row accumulates BOTH costs ...
                assert org_rows[0].total_spend_usd == Decimal("17.50")
                # ... and the team row carries only the team-owned cost.
                assert team_rows[0].total_spend_usd == Decimal("7.50")

                org_total = await get_org_spend_total(session, org_id=org.id)
                naive_total = org_rows[0].total_spend_usd + team_rows[0].total_spend_usd
                assert org_total == Decimal("17.50")
                # The naive all-rows sum double-counts the team run.
                assert naive_total == Decimal("25.00")
                assert naive_total - org_total == Decimal("7.50")
        finally:
            await engine.dispose()
