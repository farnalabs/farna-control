"""FAR-3700: real-Postgres retention prune and run-purge integration."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.db.crud.daily_run_count import (
    prune_terminal_budget_reservations,
    reserve_run_budget,
    settle_run_budget,
)
from farna.db.crud.run import batch_delete_old_terminal_runs, purge_runs
from farna.db.crud.run_retention import purge_terminal_runs

pytestmark = pytest.mark.integration


@dataclass
class _OrgSeed:
    org_id: uuid.UUID
    account_id: uuid.UUID
    pipeline_id: uuid.UUID | None = None
    snapshot_id: uuid.UUID | None = None


async def _seed_org(engine: AsyncEngine, limit: Decimal, *, with_run_context: bool = False) -> _OrgSeed:
    seed = _OrgSeed(org_id=uuid.uuid4(), account_id=uuid.uuid4())
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json, daily_spend_limit) VALUES (:id, :name, :slug, '{}'::json, :limit)"),
            {"id": str(seed.org_id), "name": "Budget Prune", "slug": f"budget-prune-{seed.org_id.hex[:8]}", "limit": limit},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(seed.account_id), "email": f"budget-prune-{seed.org_id.hex[:8]}@test.local", "name": "Budget Prune"},
        )
        if with_run_context:
            seed.pipeline_id = uuid.uuid4()
            seed.snapshot_id = uuid.uuid4()
            await conn.execute(
                text(
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
                    "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                    "workspace_id) VALUES (:id, :org, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, "
                    "test_default_workspace(:org))"
                ),
                {"id": str(seed.pipeline_id), "org": str(seed.org_id), "name": "Budget Prune Pipeline", "aid": str(seed.account_id)},
            )
            await conn.execute(
                text(
                    "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, graph_json, "
                    "connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, "
                    "run_context_defaults, config_json) VALUES (:id, :pid, :org, 1, '{}'::json, '[]'::json, "
                    "'[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)"
                ),
                {"id": str(seed.snapshot_id), "pid": str(seed.pipeline_id), "org": str(seed.org_id)},
            )
    return seed


async def _seed_run(
    engine: AsyncEngine,
    seed: _OrgSeed,
    *,
    status: str,
    created_at: datetime,
    completed_at: datetime | None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, input_hash, langgraph_thread_id, run_number, created_at, completed_at) VALUES (:id, :org, :pid, :sid, 'manual', :status, :hash, :thread, :num, :created, :completed)"),
            {
                "id": str(run_id),
                "org": str(seed.org_id),
                "pid": str(seed.pipeline_id),
                "sid": str(seed.snapshot_id),
                "status": status,
                "hash": run_id.hex + run_id.hex,
                "thread": f"{seed.org_id}:{run_id}",
                "num": int(run_id.int % 10**9) + 1,
                "created": created_at,
                "completed": completed_at,
            },
        )
    return run_id


async def _cleanup_org(engine: AsyncEngine, seed: _OrgSeed) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM run_budget_reservations WHERE organisation_id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM daily_budget_reservations WHERE organisation_id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM runs WHERE organisation_id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE organisation_id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM pipelines WHERE organisation_id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM organisations WHERE id = :org"), {"org": str(seed.org_id)})
        await conn.execute(text("DELETE FROM accounts WHERE id = :aid"), {"aid": str(seed.account_id)})


async def _bind_org_rls_context(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(text('SET LOCAL ROLE "farna_control_app"'))
    await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})


async def _reservation_run_ids(engine: AsyncEngine, seed: _OrgSeed) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT run_id::text FROM run_budget_reservations WHERE organisation_id = :org"),
            {"org": str(seed.org_id)},
        )
    return {row[0] for row in rows}


async def _reserved_usd(engine: AsyncEngine, seed: _OrgSeed) -> Decimal:
    async with engine.connect() as conn:
        value = (
            await conn.execute(
                text("SELECT reserved_usd FROM daily_budget_reservations WHERE organisation_id = :org"),
                {"org": str(seed.org_id)},
            )
        ).scalar_one()
    return Decimal(str(value))


@pytest.mark.asyncio
async def test_prune_deletes_only_old_terminal_reservations_on_postgres(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    seed = await _seed_org(engine, Decimal("10.00"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        old_settled = uuid.uuid4()
        old_released = uuid.uuid4()
        old_active = uuid.uuid4()
        recent_settled = uuid.uuid4()
        async with factory() as session, session.begin():
            for run_id in (old_settled, old_released, old_active, recent_settled):
                await reserve_run_budget(session, org_id=seed.org_id, team_id=None, run_id=run_id)
        async with factory() as session, session.begin():
            await settle_run_budget(session, run_id=old_settled, actual_usd=Decimal("0.250000"))
            await settle_run_budget(session, run_id=old_released)
            await settle_run_budget(session, run_id=recent_settled, actual_usd=Decimal("0.250000"))
        async with engine.begin() as conn:
            for run_id in (old_settled, old_released):
                await conn.execute(
                    text("UPDATE run_budget_reservations SET created_at = now() - interval '100 days', settled_at = now() - interval '100 days' WHERE run_id = :run"),
                    {"run": str(run_id)},
                )
            for run_id in (old_active, recent_settled):
                await conn.execute(
                    text("UPDATE run_budget_reservations SET created_at = now() - interval '100 days' WHERE run_id = :run"),
                    {"run": str(run_id)},
                )

        async with factory() as session, session.begin():
            deleted = await prune_terminal_budget_reservations(session, batch_size=1)

        assert deleted == 2
        assert await _reservation_run_ids(engine, seed) == {str(old_active), str(recent_settled)}
        assert await _reserved_usd(engine, seed) == Decimal("1.000000")
    finally:
        await _cleanup_org(engine, seed)
        await engine.dispose()


@pytest.mark.asyncio
async def test_prune_skips_locked_rows_and_deletes_on_next_pass(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    seed = await _seed_org(engine, Decimal("10.00"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        run_id = uuid.uuid4()
        async with factory() as session, session.begin():
            await reserve_run_budget(session, org_id=seed.org_id, team_id=None, run_id=run_id)
        async with factory() as session, session.begin():
            await settle_run_budget(session, run_id=run_id, actual_usd=Decimal("0.250000"))
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE run_budget_reservations SET settled_at = now() - interval '100 days' WHERE run_id = :run"),
                {"run": str(run_id)},
            )

        locker = factory()
        await locker.begin()
        try:
            await locker.execute(
                text("SELECT id FROM run_budget_reservations WHERE run_id = :run FOR UPDATE"),
                {"run": str(run_id)},
            )
            async with factory() as blocked, blocked.begin():
                assert await prune_terminal_budget_reservations(blocked) == 0
            await locker.commit()
        finally:
            await locker.close()

        async with factory() as session, session.begin():
            assert await prune_terminal_budget_reservations(session) == 1
        assert not await _reservation_run_ids(engine, seed)
    finally:
        await _cleanup_org(engine, seed)
        await engine.dispose()


@pytest.mark.asyncio
async def test_purge_runs_removes_reservation_rows_and_releases_counter_on_postgres(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    seed = await _seed_org(engine, Decimal("10.00"), with_run_context=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        now = datetime.now(UTC)
        old_run = await _seed_run(
            engine,
            seed,
            status="complete",
            created_at=now - timedelta(days=20),
            completed_at=now - timedelta(days=10),
        )
        kept_run = await _seed_run(
            engine,
            seed,
            status="complete",
            created_at=now - timedelta(days=20),
            completed_at=now - timedelta(days=1),
        )
        async with factory() as session, session.begin():
            for run_id in (old_run, kept_run):
                await reserve_run_budget(session, org_id=seed.org_id, team_id=None, run_id=run_id)

        async with factory() as session, session.begin():
            await _bind_org_rls_context(session, seed.org_id)
            result = await purge_runs(session, older_than=(now - timedelta(days=5)).date().isoformat())

        assert result == {"deleted_run_count": 1}
        assert await _reservation_run_ids(engine, seed) == {str(kept_run)}
        assert await _reserved_usd(engine, seed) == Decimal("1.000000")
        async with engine.connect() as conn:
            run_ids = {
                row[0]
                for row in await conn.execute(
                    text("SELECT id::text FROM runs WHERE organisation_id = :org"),
                    {"org": str(seed.org_id)},
                )
            }
        assert run_ids == {str(kept_run)}
    finally:
        await _cleanup_org(engine, seed)
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_delete_old_terminal_runs_removes_reservation_rows_on_postgres(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    seed = await _seed_org(engine, Decimal("10.00"), with_run_context=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        now = datetime.now(UTC)
        old_run = await _seed_run(
            engine,
            seed,
            status="complete",
            created_at=now - timedelta(days=10),
            completed_at=now - timedelta(days=9),
        )
        async with factory() as session, session.begin():
            await reserve_run_budget(session, org_id=seed.org_id, team_id=None, run_id=old_run)

        async with factory() as session, session.begin():
            await _bind_org_rls_context(session, seed.org_id)
            deleted = await batch_delete_old_terminal_runs(session, max_age_days=1)

        assert deleted == 1
        assert not await _reservation_run_ids(engine, seed)
        assert await _reserved_usd(engine, seed) == Decimal("0.000000")
    finally:
        await _cleanup_org(engine, seed)
        await engine.dispose()


@pytest.mark.asyncio
async def test_purge_terminal_runs_removes_reservation_rows_on_postgres(migrated_db_url: str) -> None:
    engine = create_async_engine(migrated_db_url, echo=False, poolclass=NullPool)
    seed = await _seed_org(engine, Decimal("10.00"), with_run_context=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        now = datetime.now(UTC)
        old_run = await _seed_run(
            engine,
            seed,
            status="complete",
            created_at=now - timedelta(days=10),
            completed_at=now - timedelta(days=9),
        )
        async with factory() as session, session.begin():
            await reserve_run_budget(session, org_id=seed.org_id, team_id=None, run_id=old_run)

        async with factory() as session, session.begin():
            result = await purge_terminal_runs(session, org_id=seed.org_id)

        assert result["purged_runs"] == 1
        assert not await _reservation_run_ids(engine, seed)
        assert await _reserved_usd(engine, seed) == Decimal("0.000000")
        async with engine.connect() as conn:
            run_ids = {
                row[0]
                for row in await conn.execute(
                    text("SELECT id::text FROM runs WHERE organisation_id = :org"),
                    {"org": str(seed.org_id)},
                )
            }
        assert not run_ids
    finally:
        await _cleanup_org(engine, seed)
        await engine.dispose()
