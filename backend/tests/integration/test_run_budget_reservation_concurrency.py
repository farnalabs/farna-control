"""FAR-3613: real-Postgres budget reservation concurrency and reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.core.cost_controller import check_and_record_spend
from farna.db.crud.daily_run_count import (
    BudgetReservationExceededError,
    reserve_run_budget,
    settle_run_budget,
)

pytestmark = pytest.mark.integration


async def _seed_org(engine, limit: Decimal) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json, daily_spend_limit) VALUES (:id, :name, :slug, '{}'::json, :limit)"),
            {"id": str(org_id), "name": "Budget Concurrency", "slug": f"budget-{org_id.hex[:8]}", "limit": limit},
        )
    return org_id


async def _cleanup_org(engine, org_id: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": str(org_id)})


@pytest.mark.asyncio
async def test_concurrent_admission_blocks_second_until_first_commits_then_refuses(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    org_id = await _seed_org(engine, Decimal("1.00"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        first_run = uuid.uuid4()
        second_run = uuid.uuid4()
        session_a: AsyncSession = factory()
        await session_a.begin()
        try:
            await reserve_run_budget(session_a, org_id=org_id, team_id=None, run_id=first_run)

            async def _second() -> str:
                async with factory() as session_b, session_b.begin():
                    try:
                        await reserve_run_budget(session_b, org_id=org_id, team_id=None, run_id=second_run)
                    except BudgetReservationExceededError as exc:
                        return exc.code
                    return "admitted"

            task = asyncio.create_task(_second())
            await asyncio.sleep(0.25)
            assert not task.done()
            await session_a.commit()
            outcome = await asyncio.wait_for(task, timeout=10)
        finally:
            if session_a.in_transaction():
                await session_a.rollback()
            await session_a.close()

        assert outcome == "budget.reservation_exceeded"
        async with factory() as check:
            reserved = (await check.execute(text("SELECT reserved_usd FROM daily_budget_reservations WHERE organisation_id = :org"), {"org": str(org_id)})).scalar_one()
            rows = (await check.execute(text("SELECT count(*) FROM run_budget_reservations WHERE organisation_id = :org"), {"org": str(org_id)})).scalar_one()
        assert Decimal(str(reserved)) == Decimal("1.000000")
        assert rows == 1
    finally:
        await _cleanup_org(engine, org_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_terminal_spend_waits_for_in_flight_reservation_then_commits(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    org_id = await _seed_org(engine, Decimal("2.00"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        run_id = uuid.uuid4()
        now = datetime.now(UTC)
        day = now.date()
        session_a: AsyncSession = factory()
        await session_a.begin()
        try:
            await reserve_run_budget(session_a, org_id=org_id, team_id=None, run_id=run_id, now=now)

            async def _terminal_spend() -> tuple[bool, str | None]:
                async with factory() as session_b, session_b.begin():
                    return await check_and_record_spend(
                        session_b,
                        org_id=org_id,
                        cost_usd=Decimal("0.500000"),
                        team_id=None,
                        run_date=day,
                    )

            task = asyncio.create_task(_terminal_spend())
            await asyncio.sleep(0.25)
            assert not task.done()
            await session_a.commit()
            outcome = await asyncio.wait_for(task, timeout=10)
        finally:
            if session_a.in_transaction():
                await session_a.rollback()
            await session_a.close()

        assert outcome == (True, None)
        async with factory() as check:
            reserved = (
                await check.execute(
                    text("SELECT reserved_usd FROM daily_budget_reservations WHERE organisation_id = :org"),
                    {"org": str(org_id)},
                )
            ).scalar_one()
            spent = (
                await check.execute(
                    text("SELECT total_spend_usd FROM org_daily_run_counts WHERE organisation_id = :org AND run_date = :day"),
                    {"org": str(org_id), "day": day},
                )
            ).scalar_one()
        assert Decimal(str(reserved)) == Decimal("1.000000")
        assert Decimal(str(spent)) == Decimal("0.500000")
    finally:
        await _cleanup_org(engine, org_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_settle_releases_counter_on_postgres(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    org_id = await _seed_org(engine, Decimal("5.00"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        run_id = uuid.uuid4()
        async with factory() as session, session.begin():
            await reserve_run_budget(session, org_id=org_id, team_id=None, run_id=run_id)
        async with factory() as session, session.begin():
            settled = await settle_run_budget(session, run_id=run_id, actual_usd=Decimal("0.250000"))
        assert settled == 1
        async with factory() as check:
            reserved = (await check.execute(text("SELECT reserved_usd FROM daily_budget_reservations WHERE organisation_id = :org"), {"org": str(org_id)})).scalar_one()
            row = (await check.execute(text("SELECT state, settled_usd FROM run_budget_reservations WHERE run_id = :run"), {"run": str(run_id)})).one()
        assert Decimal(str(reserved)) == Decimal("0.000000")
        assert row[0] == "settled"
        assert Decimal(str(row[1])) == Decimal("0.250000")
    finally:
        await _cleanup_org(engine, org_id)
        await engine.dispose()
