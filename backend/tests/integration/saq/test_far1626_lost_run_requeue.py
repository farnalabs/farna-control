"""FAR-1626: lost-run requeue through the real dispatcher and claim path."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from farna.core import cron_helpers as ch
from farna.core import pipeline_execution as pe
from farna.core.run_admission import reconcile_pipeline_slots

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def _seed_lost_pipeline_run(
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    policy: str,
    limit: int,
    status: str = "running",
    claim_count: int = 1,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_id = uuid.uuid4()
    run_number = int(run_id.int % 10**9) + 1
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, account_id, name, graph_nodes_json, "
                "run_context_defaults, visibility, max_concurrent_runs, lost_run_policy, "
                "lost_run_requeue_limit, workspace_id) VALUES (:id, :oid, :uid, :name, '[]'::json, "
                "'{}'::json, 'org', 5, :pol, :lim, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "uid": str(account_id),
                "name": f"far1626-saq-{run_id.hex[:10]}",
                "pol": policy,
                "lim": limit,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, organisation_id, pipeline_id, snapshot_version, "
                "account_id, graph_json, connector_bindings_json, schema_pins_json, prompt_pins_json, "
                "model_backend_pins_json, composite_bindings_json, run_context_defaults) "
                "VALUES (:id, :oid, :pid, 1, :uid, '{}'::json, '[]'::json, '[]'::json, '[]'::json, "
                "'[]'::json, '[]'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "oid": str(org_id), "pid": str(pipeline_id), "uid": str(account_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, account_id, trigger_type, "
                "status, input_hash, langgraph_thread_id, run_number, dispatcher, claim_count, "
                "heartbeat_at, dispatched_at, saq_job_id, claim_token, execution_attempt_count, "
                "dispatch_phase, error_code, error_detail, started_at) "
                "VALUES (:id, :oid, :pid, :sid, :uid, 'manual', CAST(:status AS text), 'hash', :thread, :rn, "
                "CASE WHEN CAST(:status AS text) = 'running' THEN 'saq' ELSE NULL END, :claims, "
                "now() - interval '30 minutes', now() - interval '30 minutes', :job_id, :tok, 0, "
                "'claimed', CAST(:err_code AS text), CAST(:err_detail AS text), now() - interval '60 minutes')"
            ),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "uid": str(account_id),
                "status": status,
                "thread": f"{org_id}:{run_id}",
                "rn": run_number,
                "claims": claim_count,
                "job_id": f"saq:job:runs:run:{run_id}",
                "tok": f"tok-{run_id}",
                "err_code": error_code,
                "err_detail": error_detail,
            },
        )
    return run_id


async def _run_row(db_engine: Any, run_id: uuid.UUID) -> Any:
    async with db_engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT status, error_code, error_detail, claim_count, dispatcher, saq_job_id, dispatched_at FROM runs WHERE id=:rid"),
                {"rid": str(run_id)},
            )
        ).one()


async def _delete_jobs(redis_url: str, run_id: uuid.UUID) -> None:
    from redis import asyncio as aioredis

    client = aioredis.from_url(redis_url)
    try:
        keys = [key async for key in client.scan_iter(match=f"saq:job:runs:run:{run_id}*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


async def _job_exists(redis_url: str, run_id: uuid.UUID) -> bool:
    from redis import asyncio as aioredis

    client = aioredis.from_url(redis_url)
    try:
        return bool(await client.keys(f"saq:job:runs:run:{run_id}*"))
    finally:
        await client.aclose()


async def _slot_reconcile_org(db_engine: Any, org_id: uuid.UUID) -> dict[str, int]:
    from unittest.mock import AsyncMock, patch

    with patch("farna.core.run_admission._sweep_org_ids", new=AsyncMock(return_value=[org_id])):
        return await reconcile_pipeline_slots(db_engine, stale_seconds=60)


@pytest.mark.asyncio
async def test_requeue_limit_three_loops_through_slot_sweep_and_real_claim(
    saq_settings_env: str,
    db_engine: Any,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _seed_lost_pipeline_run(db_engine, test_org, test_user, policy="requeue", limit=3)

    for expected_claim in (2, 3, 4):
        swept = await _slot_reconcile_org(db_engine, test_org)
        assert swept["retried"] >= 1, swept
        await ch.dispatcher_reconcile()
        assert await _job_exists(saq_settings_env, run_id)
        token = await pe.claim_run_async(db_engine, str(run_id), str(test_org))
        assert token is not None
        row = await _run_row(db_engine, run_id)
        assert row.claim_count == expected_claim
        await _delete_jobs(saq_settings_env, run_id)
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET heartbeat_at = now() - interval '30 minutes' WHERE id=:rid"),
                {"rid": str(run_id)},
            )

    final_sweep = await _slot_reconcile_org(db_engine, test_org)
    assert final_sweep["released"] >= 1, final_sweep
    final = await _run_row(db_engine, run_id)
    assert final.status == "failed"
    assert final.error_code == "harness.worker_lost"
    assert "lost_run_requeue_limit=3, claim_count=4" in str(final.error_detail)
    assert "terminal-failed without re-dispatch" in str(final.error_detail)


@pytest.mark.asyncio
async def test_pending_lost_marker_at_bound_terminal_fails_as_worker_lost_with_audit(
    saq_settings_env: str,
    db_engine: Any,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.api.routes.runs import _do_get_lost_run_history

    run_id = await _seed_lost_pipeline_run(
        db_engine,
        test_org,
        test_user,
        policy="requeue",
        limit=2,
        status="pending",
        claim_count=3,
        error_code="harness.worker_lost",
        error_detail="Worker lost: dispatcher=saq; requeued for re-dispatch.",
    )

    await ch.dispatcher_reconcile()

    final = await _run_row(db_engine, run_id)
    assert final.status == "failed"
    assert final.error_code == "harness.worker_lost"
    assert "lost-run requeue limit reached" in str(final.error_detail)
    assert "lost_run_requeue_limit=2, claim_count=3" in str(final.error_detail)
    assert "retry_budget_exhausted" not in str(final.error_detail)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    history = await _do_get_lost_run_history(factory, type("P", (), {"organisation_id": test_org})(), run_id)
    assert history is not None
    assert any(entry["event_type"] == "run.worker_lost" for entry in history)
    assert history[-1]["action"] == "failed"
    assert history[-1]["claim_count"] == 3


@pytest.mark.asyncio
async def test_pre_upgrade_heartbeat_stale_pending_marker_fails_as_worker_lost(
    saq_settings_env: str,
    db_engine: Any,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    run_id = await _seed_lost_pipeline_run(
        db_engine,
        test_org,
        test_user,
        policy="fail",
        limit=1,
        status="pending",
        claim_count=1,
        error_code="harness.heartbeat_stale",
        error_detail="Slot reconciliation: heartbeat stale.",
    )
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET dispatched_at = NULL WHERE id=:rid"), {"rid": str(run_id)})

    await ch.dispatcher_reconcile()

    final = await _run_row(db_engine, run_id)
    assert final.status == "failed"
    assert final.error_code == "harness.worker_lost"
    assert "lost_run_policy=fail" in str(final.error_detail)
    assert "terminal-failed without re-dispatch" in str(final.error_detail)
