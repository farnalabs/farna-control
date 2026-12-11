"""Real-Postgres proof that RLS scopes the paths the ORM filter cannot (FAR-3118).

The unit sweep (``tests/unit/test_tenancy_sweep_property.py``) proves the
*gateway* tenant filter on the generic backend, and pins the two shapes it does
not cover: Core bulk ``UPDATE``/``DELETE`` (its update/delete arm keys off an
attribute SQLAlchemy 2.1 no longer exposes) and a bare ``count(*)`` via
``select(func.count()).select_from(Model)`` (no column entity to anchor on).

Those shapes are the ones where cross-org leakage and double-counting would hide
if the generic filter were the only defence. It is not: on the runtime database
(PostgreSQL 16) row-level security scopes every statement — SELECT, COUNT, SUM,
UPDATE and DELETE — at the database. This module proves that on a real migrated
Postgres with a NON-superuser app role, using raw connections (no ORM filter in
the path), for two independent organisations.

Lane: ``tests/integration/`` — this genuinely needs real RLS enforcement, so it is
CI/Docker-owned rather than a per-PR local lane.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.db.models.daily_run_count import OrgDailyRunCount
from farna.db.models.secret import Secret
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration


async def _seed_org(db_engine: AsyncEngine, name: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": name, "slug": f"{name}-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_daily_count(db_engine: AsyncEngine, org_id: uuid.UUID, run_day: date, spend: Decimal) -> None:
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO org_daily_run_counts (id, organisation_id, run_date, team_id, run_count, total_spend_usd, clamped, refused_spend_usd) VALUES (gen_random_uuid(), :oid, :run_date, NULL, 1, :spend, false, 0)",
            ),
            {"oid": str(org_id), "run_date": run_day, "spend": spend},
        )


async def _seed_secret(db_engine: AsyncEngine, org_id: uuid.UUID, key: str) -> uuid.UUID:
    secret_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO secrets (id, organisation_id, key, encrypted_value) VALUES (:id, :oid, :key, :value)"),
            {"id": str(secret_id), "oid": str(org_id), "key": key, "value": b"ciphertext"},
        )
    return secret_id


async def test_bare_count_star_is_scoped_by_rls(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    """A bare ``count(*)`` over an org-scoped table counts only the caller's org.

    This is precisely the shape the generic ORM filter cannot scope; under real
    RLS the database scopes it, so org A sees its three rows and never org B's
    five.
    """
    org_a = await _seed_org(db_engine, "RlsCount-OrgA")
    org_b = await _seed_org(db_engine, "RlsCount-OrgB")
    for day in range(1, 4):
        await _seed_daily_count(db_engine, org_a, date(2026, 1, day), Decimal(1))
    for day in range(1, 6):
        await _seed_daily_count(db_engine, org_b, date(2026, 1, day), Decimal(1))

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_org(conn, org_a)
        bare_count = (await conn.execute(select(func.count()).select_from(OrgDailyRunCount))).scalar_one()

    assert bare_count == 3, f"RLS did not scope a bare count — org A saw {bare_count} rows, expected its own 3"


async def test_sum_aggregate_is_scoped_by_rls(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    """A ``SUM`` over an org-scoped table never includes another org's spend."""
    org_a = await _seed_org(db_engine, "RlsSum-OrgA")
    org_b = await _seed_org(db_engine, "RlsSum-OrgB")
    await _seed_daily_count(db_engine, org_a, date(2026, 2, 1), Decimal(10))
    await _seed_daily_count(db_engine, org_b, date(2026, 2, 1), Decimal(20))

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_org(conn, org_a)
        total = (await conn.execute(select(func.sum(OrgDailyRunCount.total_spend_usd)))).scalar_one()

    assert Decimal(str(total)) == Decimal(10), f"SUM leaked another org's spend under RLS: {total!r}"


async def test_bulk_delete_cannot_touch_a_foreign_org_row(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    """A Core ``DELETE`` under org A's context deletes 0 of org B's rows (RLS)."""
    org_a = await _seed_org(db_engine, "RlsDel-OrgA")
    org_b = await _seed_org(db_engine, "RlsDel-OrgB")
    await _seed_secret(db_engine, org_a, "a-key")
    b_secret = await _seed_secret(db_engine, org_b, "b-key")

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_org(conn, org_a)
        result = await conn.execute(delete(Secret).where(Secret.id == b_secret))

    assert result.rowcount == 0, f"org A mutated org B's row — RLS did not filter DELETE (rowcount={result.rowcount})"

    # Import-independent truth: the row survives, read as the superuser.
    async with db_engine.connect() as conn:
        survivors = (await conn.execute(text("SELECT count(*) FROM secrets WHERE id = :id"), {"id": str(b_secret)})).scalar_one()
    assert survivors == 1, "org B's secret was deleted across the tenant boundary"


async def test_bulk_update_cannot_touch_a_foreign_org_row(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    """A Core ``UPDATE`` under org A's context updates 0 of org B's rows (RLS)."""
    org_a = await _seed_org(db_engine, "RlsUpd-OrgA")
    org_b = await _seed_org(db_engine, "RlsUpd-OrgB")
    await _seed_secret(db_engine, org_a, "a-key")
    b_secret = await _seed_secret(db_engine, org_b, "b-key")

    async with app_engine.connect() as conn, conn.begin():
        await set_rls_org(conn, org_a)
        result = await conn.execute(update(Secret).where(Secret.id == b_secret).values(key="hijacked"))

    assert result.rowcount == 0, f"org A mutated org B's row — RLS did not filter UPDATE (rowcount={result.rowcount})"

    async with db_engine.connect() as conn:
        key = (await conn.execute(text("SELECT key FROM secrets WHERE id = :id"), {"id": str(b_secret)})).scalar_one()
    assert key == "b-key", f"org B's secret key was overwritten across the tenant boundary: {key!r}"
