"""PostgreSQL proof for migration 0386's bidirectional column-pair trigger.

Review regression: ``r1_sync_column_pair()`` evaluated ``to_jsonb(OLD)`` in its
DECLARE block, which PostgreSQL evaluates on BEFORE INSERT too - so every
INSERT into the nine pair-synced tables raised "record 'old' is not assigned
yet". These tests insert and update through both the legacy and Check column
spellings on a real migrated database (``variant_groups``: ``degraded_evals``
<-> ``degraded_checks``).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration


async def _seed_pipeline(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, workspace_id) VALUES (:pid, :oid, :name, :uid, 1"
                "0, 30, 300, '{}'::json, '[]'::json, test_default_workspace(:oid))"
            ),
            {"pid": str(pipeline_id), "oid": str(org_id), "name": f"compat-{pipeline_id.hex[:8]}", "uid": str(account_id)},
        )
    return pipeline_id


async def _insert_legacy_group(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, degraded: bool) -> uuid.UUID:
    group_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO variant_groups (id, organisation_id, pipeline_id, name, variants, degraded_evals) VALUES (:id, :oid, :pid, :name, '[]'::jsonb, :degraded)"),
            {"id": str(group_id), "oid": str(org_id), "pid": str(pipeline_id), "name": f"vg-{group_id.hex[:8]}", "degraded": degraded},
        )
    return group_id


async def _insert_check_group(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, degraded: bool) -> uuid.UUID:
    group_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO variant_groups (id, organisation_id, pipeline_id, name, variants, degraded_checks) VALUES (:id, :oid, :pid, :name, '[]'::jsonb, :degraded)"),
            {"id": str(group_id), "oid": str(org_id), "pid": str(pipeline_id), "name": f"vg-{group_id.hex[:8]}", "degraded": degraded},
        )
    return group_id


async def _degraded_pair(db_engine: AsyncEngine, group_id: uuid.UUID) -> tuple[bool, bool]:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT degraded_evals, degraded_checks FROM variant_groups WHERE id = :id"),
                {"id": str(group_id)},
            )
        ).one()
    return bool(row[0]), bool(row[1])


async def test_insert_through_legacy_column_populates_check_column(db_engine: AsyncEngine, test_org: uuid.UUID, test_user: uuid.UUID) -> None:
    pipeline_id = await _seed_pipeline(db_engine, test_org, test_user)
    group_id = await _insert_legacy_group(db_engine, test_org, pipeline_id, True)
    assert await _degraded_pair(db_engine, group_id) == (True, True)


async def test_insert_through_check_column_populates_legacy_column(db_engine: AsyncEngine, test_org: uuid.UUID, test_user: uuid.UUID) -> None:
    pipeline_id = await _seed_pipeline(db_engine, test_org, test_user)
    group_id = await _insert_check_group(db_engine, test_org, pipeline_id, True)
    assert await _degraded_pair(db_engine, group_id) == (True, True)


async def test_update_either_column_mirrors_to_the_other(db_engine: AsyncEngine, test_org: uuid.UUID, test_user: uuid.UUID) -> None:
    pipeline_id = await _seed_pipeline(db_engine, test_org, test_user)
    group_id = await _insert_legacy_group(db_engine, test_org, pipeline_id, False)

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE variant_groups SET degraded_checks = true WHERE id = :id"), {"id": str(group_id)})
    assert await _degraded_pair(db_engine, group_id) == (True, True)

    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE variant_groups SET degraded_evals = false WHERE id = :id"), {"id": str(group_id)})
    assert await _degraded_pair(db_engine, group_id) == (False, False)
