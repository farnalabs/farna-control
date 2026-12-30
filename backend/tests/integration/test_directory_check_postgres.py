"""Directory membership checks on real Postgres: RLS isolation and one running run.

The integration suite applies the real migrations, so the org-isolation policies
(FORCE RLS) and the partial unique index ``uq_directory_check_runs_one_running``
run against their shipped definitions rather than a test double.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration

_TABLES: tuple[str, ...] = ("directory_connections", "directory_group_links", "directory_check_runs")

_COUNT_QUERIES: dict[str, str] = {
    "directory_connections": "SELECT count(*) FROM directory_connections",
    "directory_group_links": "SELECT count(*) FROM directory_group_links",
    "directory_check_runs": "SELECT count(*) FROM directory_check_runs",
}

_SELECT_IDS: dict[str, str] = {
    "directory_connections": "SELECT id FROM directory_connections",
    "directory_group_links": "SELECT id FROM directory_group_links",
    "directory_check_runs": "SELECT id FROM directory_check_runs",
}

_INSERT_ORG = text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)")
_INSERT_ACCOUNT = text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')")
_INSERT_TEAM = text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings) VALUES (:id, :oid, :name, :aid, '[]'::json, '{}'::json)")
_INSERT_CONNECTION = text("INSERT INTO directory_connections (id, organisation_id, provider, tenant_id, client_id, credential_ciphertext, match_attribute) VALUES (:id, :oid, 'entra', :tenant_id, :client_id, :credential, 'id')")
_INSERT_LINK = text("INSERT INTO directory_group_links (id, organisation_id, team_id, group_id) VALUES (:id, :oid, :tid, :gid)")
_INSERT_RUN = text("INSERT INTO directory_check_runs (id, organisation_id, status, started_at, counts_json, findings_json) VALUES (:id, :oid, :status, now(), '{}'::json, '[]'::json)")


async def _seed_org_with_directory_rows(engine: AsyncEngine, label: str) -> dict[str, uuid.UUID]:
    ids = {
        "org": uuid.uuid4(),
        "account": uuid.uuid4(),
        "team": uuid.uuid4(),
        "connection": uuid.uuid4(),
        "link": uuid.uuid4(),
        "run": uuid.uuid4(),
    }
    slug = f"dircheck-{label}-{ids['org'].hex[:8]}"
    async with engine.connect() as conn, conn.begin():
        await conn.execute(_INSERT_ORG, {"id": str(ids["org"]), "name": f"Directory Check {label}", "slug": slug})
        await conn.execute(_INSERT_ACCOUNT, {"id": str(ids["account"]), "email": f"{slug}@example.com", "name": slug})
        await conn.execute(_INSERT_TEAM, {"id": str(ids["team"]), "oid": str(ids["org"]), "name": f"{slug}-team", "aid": str(ids["account"])})
        await conn.execute(
            _INSERT_CONNECTION,
            {
                "id": str(ids["connection"]),
                "oid": str(ids["org"]),
                "tenant_id": str(uuid.uuid4()),
                "client_id": f"client-{label}",
                "credential": b"ciphertext",
            },
        )
        await conn.execute(_INSERT_LINK, {"id": str(ids["link"]), "oid": str(ids["org"]), "tid": str(ids["team"]), "gid": f"group-{label}"})
        await conn.execute(_INSERT_RUN, {"id": str(ids["run"]), "oid": str(ids["org"]), "status": "succeeded"})
    return ids


async def _cleanup_orgs(engine: AsyncEngine, orgs: list[uuid.UUID], accounts: list[uuid.UUID]) -> None:
    async with engine.connect() as conn, conn.begin():
        for org_id in orgs:
            await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(org_id)})
        for account_id in accounts:
            await conn.execute(text("DELETE FROM accounts WHERE id = :aid"), {"aid": str(account_id)})


async def _visible_ids(engine: AsyncEngine, role: str, table: str, org_id: uuid.UUID | None) -> set[str]:
    """Row ids visible to a non-superuser under *org_id* (``None`` = no context)."""
    async with engine.connect() as conn, conn.begin():
        await conn.execute(text(f'SET LOCAL ROLE "{role}"'))
        if org_id is not None:
            await set_rls_org(conn, org_id)
        rows = (await conn.execute(text(_SELECT_IDS[table]))).scalars().all()
    return {str(row) for row in rows}


async def _count(engine: AsyncEngine, role: str, table: str) -> int:
    async with engine.connect() as conn, conn.begin():
        await conn.execute(text(f'SET LOCAL ROLE "{role}"'))
        return int((await conn.execute(text(_COUNT_QUERIES[table]))).scalar_one())


async def test_directory_check_tables_are_isolated_by_organisation(
    db_engine: AsyncEngine,
    non_superuser_role: str,
) -> None:
    """Each table shows an org only its own rows, and leaks none without context."""
    org_a = await _seed_org_with_directory_rows(db_engine, "a")
    org_b = await _seed_org_with_directory_rows(db_engine, "b")
    try:
        expected_a = {
            "directory_connections": str(org_a["connection"]),
            "directory_group_links": str(org_a["link"]),
            "directory_check_runs": str(org_a["run"]),
        }
        expected_b = {
            "directory_connections": str(org_b["connection"]),
            "directory_group_links": str(org_b["link"]),
            "directory_check_runs": str(org_b["run"]),
        }
        for table in _TABLES:
            visible_a = await _visible_ids(db_engine, non_superuser_role, table, org_a["org"])
            visible_b = await _visible_ids(db_engine, non_superuser_role, table, org_b["org"])
            assert visible_a == {expected_a[table]}, f"{table}: org A saw {sorted(visible_a)}"
            assert visible_b == {expected_b[table]}, f"{table}: org B saw {sorted(visible_b)}"
            assert await _count(db_engine, non_superuser_role, table) == 0, f"{table}: empty org context leaked rows"
    finally:
        await _cleanup_orgs(db_engine, [org_a["org"], org_b["org"]], [org_a["account"], org_b["account"]])


async def test_one_running_run_per_organisation_and_finished_runs_do_not_block(db_engine: AsyncEngine) -> None:
    """The partial unique index rejects a second running run for one org only."""
    org_a = await _seed_org_with_directory_rows(db_engine, "uniq-a")
    org_b = await _seed_org_with_directory_rows(db_engine, "uniq-b")
    try:
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(_INSERT_RUN, {"id": str(uuid.uuid4()), "oid": str(org_a["org"]), "status": "running"})

        with pytest.raises(IntegrityError):
            async with db_engine.connect() as conn, conn.begin():
                await conn.execute(_INSERT_RUN, {"id": str(uuid.uuid4()), "oid": str(org_a["org"]), "status": "running"})

        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(_INSERT_RUN, {"id": str(uuid.uuid4()), "oid": str(org_b["org"]), "status": "running"})

        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text("UPDATE directory_check_runs SET status = 'succeeded', finished_at = now() WHERE organisation_id = :oid AND status = 'running'"),
                {"oid": str(org_a["org"])},
            )
            await conn.execute(_INSERT_RUN, {"id": str(uuid.uuid4()), "oid": str(org_a["org"]), "status": "running"})
    finally:
        await _cleanup_orgs(db_engine, [org_a["org"], org_b["org"]], [org_a["account"], org_b["account"]])
