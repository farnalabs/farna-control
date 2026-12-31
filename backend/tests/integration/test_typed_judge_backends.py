"""Real-Postgres integration tests for the typed judge backend registry (ADR 066 S3)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

pytestmark = pytest.mark.integration

_TABLE = "typed_judge_backends"


async def _seed_org(conn: AsyncConnection, org_id: uuid.UUID, slug: str) -> None:
    await conn.execute(
        text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
        {"id": str(org_id), "name": slug, "slug": slug},
    )


async def _seed_row(
    conn: AsyncConnection,
    *,
    row_id: uuid.UUID,
    org_id: uuid.UUID,
    name: str,
    kind: str = "decision_model",
    vendor: str | None = "jev",
    model_class: str | None = "system_one",
    credential_secret_key: str | None = "secretref://jev-key",
) -> None:
    await conn.execute(
        text("INSERT INTO typed_judge_backends (id, organisation_id, name, kind, vendor, model_class, credential_secret_key, status) VALUES (:id, :org, :name, :kind, :vendor, :mc, :cred, 'inactive')"),
        {
            "id": str(row_id),
            "org": str(org_id),
            "name": name,
            "kind": kind,
            "vendor": vendor,
            "mc": model_class,
            "cred": credential_secret_key,
        },
    )


async def test_table_has_force_rls_and_org_policy(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT c.relrowsecurity, c.relforcerowsecurity, c.relowner::regrole::text FROM pg_class c WHERE c.relname = :table AND c.relnamespace = 'public'::regnamespace"),
                {"table": _TABLE},
            )
        ).one()
        policies = [
            r[0]
            for r in (
                await conn.execute(
                    text("SELECT policyname FROM pg_policies WHERE tablename = :table"),
                    {"table": _TABLE},
                )
            ).fetchall()
        ]
    assert row[0] is True
    assert row[1] is True
    assert "rls_org_isolation" in policies


async def test_rows_are_isolated_per_org_and_cross_org_insert_is_blocked(
    db_engine: AsyncEngine,
    non_superuser_role: str,
) -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    row_a = uuid.uuid4()
    row_b = uuid.uuid4()
    try:
        async with db_engine.connect() as conn, conn.begin():
            await _seed_org(conn, org_a, f"judge-rls-a-{org_a.hex[:8]}")
            await _seed_org(conn, org_b, f"judge-rls-b-{org_b.hex[:8]}")
            await _seed_row(conn, row_id=row_a, org_id=org_a, name="Org A Judge")
            await _seed_row(conn, row_id=row_b, org_id=org_b, name="Org B Judge")

        async def _visible_ids(org_id: uuid.UUID) -> set[str]:
            async with db_engine.connect() as conn, conn.begin():
                await conn.execute(text(f'SET LOCAL ROLE "{non_superuser_role}"'))
                await conn.execute(
                    text("SELECT set_config('app.organisation_id', :oid, true)"),
                    {"oid": str(org_id)},
                )
                rows = await conn.execute(text("SELECT id::text, credential_secret_key FROM typed_judge_backends"))
                collected = rows.fetchall()
            return {item[0] for item in collected}

        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text(f'SET LOCAL ROLE "{non_superuser_role}"'))
            await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
            rows = (await conn.execute(text("SELECT id::text, credential_secret_key FROM typed_judge_backends"))).fetchall()
        assert {item[0] for item in rows} == {str(row_a)}
        assert rows[0][1] == "secretref://jev-key"
        assert await _visible_ids(org_b) == {str(row_b)}

        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text(f'SET LOCAL ROLE "{non_superuser_role}"'))
            await conn.execute(text("SELECT set_config('app.organisation_id', :oid, false)"), {"oid": ""})
            unset_rows = (await conn.execute(text("SELECT id FROM typed_judge_backends"))).fetchall()
        assert not unset_rows

        async def _attempt_cross_org_insert() -> None:
            async with db_engine.connect() as conn, conn.begin():
                await conn.execute(text(f'SET LOCAL ROLE "{non_superuser_role}"'))
                await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
                await _seed_row(conn, row_id=uuid.uuid4(), org_id=org_b, name="Cross Org Insert")

        with pytest.raises(DBAPIError):
            await _attempt_cross_org_insert()
    finally:
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text("DELETE FROM typed_judge_backends WHERE id = ANY(:ids)"), {"ids": [str(row_a), str(row_b)]})
            await conn.execute(text("DELETE FROM organisations WHERE id = ANY(:ids)"), {"ids": [str(org_a), str(org_b)]})


async def test_model_backend_check_forbids_model_class(db_engine: AsyncEngine) -> None:
    org_id = uuid.uuid4()
    try:
        async with db_engine.connect() as conn, conn.begin():
            await _seed_org(conn, org_id, f"judge-check-{org_id.hex[:8]}")
        with pytest.raises(IntegrityError):
            async with db_engine.connect() as conn, conn.begin():
                await conn.execute(
                    text("INSERT INTO typed_judge_backends (organisation_id, name, kind, vendor, model_class, credential_secret_key, status) VALUES (:org, 'bad', 'model_backend', NULL, 'system_one', NULL, 'inactive')"),
                    {"org": str(org_id)},
                )
    finally:
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": str(org_id)})
