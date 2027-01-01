"""Integration test: a materialised cron trigger persists and the REAL due scan
selects it (FAR-2931 review finding 5).

The unit suites materialise triggers only against a ``MagicMock`` session, which
cannot prove the ``Trigger`` row satisfies the table's NOT NULL / FK / CHECK
constraints or that the real ``fire_due_triggers`` cron due scan
(``next_fire_at IS NOT NULL AND next_fire_at <= now()``) picks it up. This test
uses the real Postgres schema, the same ``_materialise_bundle_triggers`` the
install path calls, and the real due scan.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.core import cron_helpers as ch
from farna.core.library_service.install import _materialise_bundle_triggers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
]


async def _seed_pipeline(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    """Insert a real pipeline row so the trigger's FK is satisfiable."""
    from sqlalchemy import NullPool
    from sqlalchemy.ext.asyncio import create_async_engine

    url = db_engine.url.render_as_string(hide_password=False)
    eng = create_async_engine(url, poolclass=NullPool)
    pipeline_id = uuid.uuid4()
    try:
        async with eng.connect() as conn, conn.begin():
            await conn.execute(
                text("INSERT INTO pipelines (id, organisation_id, account_id, name, graph_nodes_json, run_context_defaults, visibility, max_concurrent_runs, workspace_id) VALUES (:id, :oid, :uid, :pname, '[]'::json, '{}'::json, 'org', 5, test_default_workspace(:oid))"),
                {
                    "id": str(pipeline_id),
                    "oid": str(org_id),
                    "uid": str(account_id),
                    "pname": f"installed-trigger-{uuid.uuid4().hex[:10]}",
                },
            )
        return pipeline_id
    finally:
        await eng.dispose()


async def _count_trigger_jobs(redis_url: str, trigger_id: uuid.UUID) -> int:
    from redis import asyncio as aioredis

    r = aioredis.from_url(redis_url)
    try:
        job_ids = await r.lrange("saq:runs:queued", 0, -1)
        return len([jid for jid in job_ids if (jid.decode() if isinstance(jid, bytes) else str(jid)).startswith(f"saq:job:runs:fire:{trigger_id}:")])
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_materialised_cron_trigger_persists_and_is_selected_by_due_scan(
    saq_settings_env: str,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    pipeline_id = await _seed_pipeline(db_engine, test_org, test_user)

    async with db_session.begin():
        from farna.db.rls import set_rls_org

        await set_rls_org(db_session, test_org)
        entities = await _materialise_bundle_triggers(
            db_session,
            org_id=test_org,
            created_by=test_user,
            pipeline_id=pipeline_id,
            declarations=[
                {
                    "name": "Installed Yearly",
                    "trigger_type": "cron",
                    "cron_expression": "0 0 1 1 *",
                    "cron_timezone": "UTC",
                }
            ],
            owner="Integration Co",
        )

    assert len(entities) == 1
    trigger_id = uuid.UUID(entities[0]["entity_id"])

    # The row PERSISTS with the NOT NULL fields the real cron due scan requires.
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT organisation_id, pipeline_id, account_id, active, cron_expression, next_fire_at, deleted_at FROM triggers WHERE id = :tid"),
                {"tid": str(trigger_id)},
            )
        ).first()
    assert row is not None, "materialised trigger row did not persist"
    assert row[0] == test_org
    assert row[1] == pipeline_id
    assert row[2] == test_user
    assert row[3] is True
    assert row[4] == "0 0 1 1 *"
    assert row[5] is not None, "next_fire_at must be set or the due scan skips the trigger"
    assert row[6] is None

    # Make the epoch due, then run the REAL due scan and prove it selects the row.
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE triggers SET next_fire_at = now() - interval '1 second' WHERE id = :tid"),
            {"tid": str(trigger_id)},
        )

    summary = await ch.fire_due_triggers()
    assert summary["cron_enqueued"] >= 1
    assert await _count_trigger_jobs(saq_settings_env, trigger_id) == 1
