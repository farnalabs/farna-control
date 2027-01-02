"""FAR-1626: per-pipeline lost-run policy — end to end on real Postgres."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.api.routes.runs import _do_get_lost_run_history
from farna.core.run_admission import reconcile_pipeline_slots
from farna.lost_run_policy import RUN_REQUEUED_EVENT, RUN_WORKER_LOST_EVENT

pytestmark = pytest.mark.integration

_STALE_SECONDS = 60
_OLD_MINUTES = 60


class _Env(NamedTuple):
    org: uuid.UUID
    pipeline: uuid.UUID
    snapshot: uuid.UUID
    account: uuid.UUID


async def _seed_env(db_engine: AsyncEngine, *, lost_run_policy: str | None = None, limit: int | None = None) -> _Env:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": "FAR-1626 Org", "slug": f"far1626-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"far1626-{account_id.hex[:8]}@test.local", "name": "FAR-1626 User"},
        )
        pipeline_columns = (
            "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, "
            "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
            "default_autonomy_level, visibility, workspace_id) "
            "VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org', "
            "test_default_workspace(:oid))"
        )
        await conn.execute(
            text(pipeline_columns),
            {"id": str(pipeline_id), "oid": str(org_id), "name": f"far1626-{pipeline_id.hex[:8]}", "aid": str(account_id)},
        )
        if lost_run_policy is not None or limit is not None:
            await conn.execute(
                text("UPDATE pipelines SET lost_run_policy = COALESCE(:pol, lost_run_policy), lost_run_requeue_limit = COALESCE(:lim, lost_run_requeue_limit) WHERE id = :pid"),
                {"pol": lost_run_policy, "lim": limit, "pid": str(pipeline_id)},
            )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, "
                "graph_json, connector_bindings_json, schema_pins_json, prompt_pins_json, "
                "model_backend_pins_json, run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, 1, '{}'::json, '[]'::json, '[]'::json, '[]'::json, "
                "'[]'::json, '{}'::json, '{}'::json)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id)},
        )
    return _Env(org=org_id, pipeline=pipeline_id, snapshot=snapshot_id, account=account_id)


async def _seed_running_run(
    db_engine: AsyncEngine,
    env: _Env,
    *,
    claim_count: int,
    run_number: int = 1,
    cold_minutes: int = _OLD_MINUTES,
    dispatch_phase: str | None = "claimed",
) -> uuid.UUID:
    run_id = uuid.uuid4()
    old = datetime.now(UTC) - timedelta(minutes=cold_minutes)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, account_id, trigger_type, status, "
                "input_hash, langgraph_thread_id, run_number, claim_count, dispatcher, saq_job_id, heartbeat_at, "
                "dispatched_at, started_at, dispatch_phase, created_at) "
                "VALUES (:id, :oid, :pid, :sid, :uid, 'manual', 'running', 'hash', :thread, :rn, :claims, 'saq', "
                "'job-1', :hb, :disp, :st, :phase, :created)"
            ),
            {
                "id": str(run_id),
                "oid": str(env.org),
                "pid": str(env.pipeline),
                "sid": str(env.snapshot),
                "uid": str(env.account),
                "thread": f"{env.org}:{run_id}",
                "rn": run_number,
                "claims": claim_count,
                "hb": old,
                "disp": old,
                "st": old,
                "phase": dispatch_phase,
                "created": old,
            },
        )
    return run_id


async def _fetch_run(db_engine: AsyncEngine, run_id: uuid.UUID) -> dict[str, object]:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, error_code, error_detail, claim_count, dispatched_at, dispatcher, heartbeat_at FROM runs WHERE id = :id"),
                {"id": str(run_id)},
            )
        ).one()
    return {
        "status": row.status,
        "error_code": row.error_code,
        "error_detail": row.error_detail,
        "claim_count": row.claim_count,
        "dispatched_at": row.dispatched_at,
        "dispatcher": row.dispatcher,
        "heartbeat_at": row.heartbeat_at,
    }


async def _reconcile_org(db_engine: AsyncEngine, org_id: uuid.UUID) -> dict[str, int]:
    with patch("farna.core.run_admission._sweep_org_ids", new=AsyncMock(return_value=[org_id])):
        return await reconcile_pipeline_slots(db_engine, stale_seconds=_STALE_SECONDS)


async def _teardown_env(db_engine: AsyncEngine, env: _Env) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM org_daily_run_counts WHERE organisation_id = :oid"), {"oid": str(env.org)})
        await conn.execute(text("DELETE FROM runs WHERE organisation_id = :oid"), {"oid": str(env.org)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE organisation_id = :oid"), {"oid": str(env.org)})
        await conn.execute(text("DELETE FROM pipelines WHERE organisation_id = :oid"), {"oid": str(env.org)})
        await conn.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": str(env.account)})
        await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(env.org)})


@pytest_asyncio.fixture
async def far1626_env(db_engine: AsyncEngine) -> AsyncGenerator[_Env, None]:
    env = await _seed_env(db_engine)
    try:
        yield env
    finally:
        await _teardown_env(db_engine, env)


async def _history(db_engine: AsyncEngine, env: _Env, run_id: uuid.UUID) -> list[dict[str, object]]:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    history = await _do_get_lost_run_history(factory, SimpleNamespace(organisation_id=env.org), run_id)
    assert history is not None
    return history


async def test_default_policy_terminal_fails_stale_run_with_truthful_detail(
    db_engine: AsyncEngine,
    far1626_env: _Env,
) -> None:
    run_id = await _seed_running_run(db_engine, far1626_env, claim_count=1)

    result = await _reconcile_org(db_engine, far1626_env.org)

    assert result["released"] == 1
    assert result["reaped"] == 0
    assert result["retried"] == 0
    after = await _fetch_run(db_engine, run_id)
    assert after["status"] == "failed"
    assert after["error_code"] == "harness.worker_lost"
    assert "Worker lost: the worker executing this run was lost" in str(after["error_detail"])
    assert "dispatcher=saq" in str(after["error_detail"])
    assert "saq_job_id=job-1" in str(after["error_detail"])
    assert "terminal-failed without re-dispatch" in str(after["error_detail"])
    assert "lost_run_policy=fail" in str(after["error_detail"])
    history = await _history(db_engine, far1626_env, run_id)
    assert [entry["event_type"] for entry in history] == [RUN_WORKER_LOST_EVENT]
    assert history[0]["action"] == "failed"


async def test_requeue_policy_resets_within_limit_and_fails_at_the_bound(
    db_engine: AsyncEngine,
    far1626_env: _Env,
) -> None:
    await _set_policy(db_engine, far1626_env.pipeline, "requeue", 1)
    run_id = await _seed_running_run(db_engine, far1626_env, claim_count=1)

    first = await _reconcile_org(db_engine, far1626_env.org)

    assert first["released"] == 0
    assert first["retried"] == 1
    after_reset = await _fetch_run(db_engine, run_id)
    assert after_reset["status"] == "pending"
    assert after_reset["error_code"] == "harness.worker_lost"
    assert "requeued for re-dispatch" in str(after_reset["error_detail"])
    assert "lost_run_policy=requeue" in str(after_reset["error_detail"])
    assert after_reset["dispatcher"] is None
    assert after_reset["dispatched_at"] is None
    history = await _history(db_engine, far1626_env, run_id)
    assert sorted(entry["event_type"] for entry in history) == sorted([RUN_WORKER_LOST_EVENT, RUN_REQUEUED_EVENT])

    old = datetime.now(UTC) - timedelta(minutes=_OLD_MINUTES)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE runs SET status = 'running', claim_count = 2, dispatcher = 'saq', saq_job_id = 'job-2', heartbeat_at = :hb, dispatched_at = :hb WHERE id = :id"),
            {"hb": old, "id": str(run_id)},
        )
    second = await _reconcile_org(db_engine, far1626_env.org)

    assert second["released"] == 1
    assert second["retried"] == 0
    after_bound = await _fetch_run(db_engine, run_id)
    assert after_bound["status"] == "failed"
    assert after_bound["error_code"] == "harness.worker_lost"
    assert "terminal-failed without re-dispatch" in str(after_bound["error_detail"])
    assert "lost_run_requeue_limit=1, claim_count=2" in str(after_bound["error_detail"])
    history_after = await _history(db_engine, far1626_env, run_id)
    assert len(history_after) == 3
    assert history_after[-1]["action"] == "failed"
    assert history_after[-1]["claim_count"] == 2


async def test_requeue_policy_still_refuses_a_node_started_stale_run(
    db_engine: AsyncEngine,
    far1626_env: _Env,
) -> None:
    await _set_policy(db_engine, far1626_env.pipeline, "requeue", 5)
    run_id = await _seed_running_run(db_engine, far1626_env, claim_count=1, dispatch_phase="first_node_dispatched")

    result = await _reconcile_org(db_engine, far1626_env.org)

    assert result["reaped"] == 1
    assert result["released"] == 0
    assert result["retried"] == 0
    after = await _fetch_run(db_engine, run_id)
    assert after["status"] == "failed"
    assert after["error_code"] == "harness.worker_lost"
    assert "terminal-failed without re-dispatch" in str(after["error_detail"])


async def _set_policy(db_engine: AsyncEngine, pipeline_id: uuid.UUID, policy: str, limit: int) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE pipelines SET lost_run_policy = :pol, lost_run_requeue_limit = :lim WHERE id = :pid"),
            {"pol": policy, "lim": limit, "pid": str(pipeline_id)},
        )
