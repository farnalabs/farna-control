"""FAR-3841: the claim-time deploy-drain gate against a REAL Postgres.

The deploy drain used to stop only ADMISSION: a sandbox-graph run already
queued (or re-enqueued) could still be claimed by the SAQ runs worker and START
a sandbox execution while the drain was active, racing the deploy workflow's
active-run wait gate. The claim-time gate
(``farna.core.deploy_drain_gate.defer_sandbox_run_by_deploy_drain``) parks a
pending sandbox-graph run (``admission_deferred_at`` stamped, dispatch fields
cleared) instead of claiming it.

These tests run against a REAL Postgres with the real migrations and drive the
REAL gate through the real background RLS grant (a non-superuser app engine,
so the org + execution-context grant is what makes the ``runs`` family
readable/writable):

* an active ``deployment_drain`` system_config row defers a pending
  sandbox-graph run — ``admission_deferred_at`` stamped, ``dispatched_at`` /
  ``dispatcher`` / ``heartbeat_at`` cleared, status still ``pending``, claim
  count unchanged;
* a non-sandbox graph and an inactive drain are NOT deferred;
* the deferred row is admitted by the real ``dispatcher_reconcile`` predicate,
  is NOT terminalised by the real ``never_dispatched`` sweep (with a control
  run proving the sweep fires), is NOT a capacity-defer candidate, is held by
  ``dispatch_run``'s drain hold while the drain is active, and has its marker
  cleared once the drain releases.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.core.cron_helpers import _build_re_dispatch_predicate, _row_is_capacity_defer_candidate
from farna.core.deploy_drain_gate import defer_sandbox_run_by_deploy_drain
from farna.core.dispatch import _held_by_deploy_drain
from farna.core.pipeline_execution import _sweep_org_stale_runs
from farna.db.background import background_session
from farna.db.models.run import Run

pytestmark = pytest.mark.integration

_OLD_MINUTES = 35
_ND_WINDOW = 300
_SANDBOX_GRAPH = {"nodes": [{"id": "sandbox", "node_type": "sandbox_agent"}], "edges": []}
_AGENT_GRAPH = {"nodes": [{"id": "agent", "node_type": "agent"}], "edges": []}


class _Env(NamedTuple):
    """A dedicated org + pipeline + snapshots + account for one test."""

    org_id: uuid.UUID
    pipeline_id: uuid.UUID
    sandbox_snapshot_id: uuid.UUID
    agent_snapshot_id: uuid.UUID
    account_id: uuid.UUID


async def _seed_snapshot(db_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID, graph: dict[str, Any], *, version: int) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, snapshot_version, "
                "graph_json, connector_bindings_json, schema_pins_json, prompt_pins_json, "
                "model_backend_pins_json, run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, :version, CAST(:graph AS jsonb), '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, "
                "'[]'::jsonb, '{}'::jsonb, '{}'::jsonb)"
            ),
            {"id": str(snapshot_id), "pid": str(pipeline_id), "oid": str(org_id), "version": version, "graph": json.dumps(graph)},
        )
    return snapshot_id


async def _seed_env(db_engine: AsyncEngine) -> _Env:
    org_id, account_id, pipeline_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": "FAR-3841 Org", "slug": f"far3841-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"far3841-{account_id.hex[:8]}@test.local", "name": "FAR-3841 User"},
        )
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, workspace_id) "
                "VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org', test_default_workspace(:oid))"
            ),
            {"id": str(pipeline_id), "oid": str(org_id), "name": f"far3841-{pipeline_id.hex[:8]}", "aid": str(account_id)},
        )
    sandbox_snapshot_id = await _seed_snapshot(db_engine, org_id, pipeline_id, _SANDBOX_GRAPH, version=1)
    agent_snapshot_id = await _seed_snapshot(db_engine, org_id, pipeline_id, _AGENT_GRAPH, version=2)
    return _Env(
        org_id=org_id,
        pipeline_id=pipeline_id,
        sandbox_snapshot_id=sandbox_snapshot_id,
        agent_snapshot_id=agent_snapshot_id,
        account_id=account_id,
    )


async def _teardown_env(db_engine: AsyncEngine, env: _Env) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM runs WHERE organisation_id = :oid"), {"oid": str(env.org_id)})
        await conn.execute(text("DELETE FROM pipeline_snapshots WHERE organisation_id = :oid"), {"oid": str(env.org_id)})
        await conn.execute(text("DELETE FROM pipelines WHERE organisation_id = :oid"), {"oid": str(env.org_id)})
        await conn.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": str(env.account_id)})
        await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(env.org_id)})


async def _set_drain(db_engine: AsyncEngine, *, active: bool) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO system_config (key, value) VALUES ('deployment_drain', CAST(:value AS jsonb)) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
            {"value": json.dumps({"active": active})},
        )


async def _clear_drain_config(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM system_config WHERE key = 'deployment_drain'"))


@pytest_asyncio.fixture
async def drain_env(db_engine: AsyncEngine) -> AsyncGenerator[_Env, None]:
    """A dedicated org seeded fresh per test, torn down with the drain flag."""
    await _clear_drain_config(db_engine)
    env = await _seed_env(db_engine)
    try:
        yield env
    finally:
        await _clear_drain_config(db_engine)
        await _teardown_env(db_engine, env)


async def _seed_pending_run(
    db_engine: AsyncEngine,
    env: _Env,
    *,
    snapshot_id: uuid.UUID,
    run_number: int,
    dispatched: bool,
    created_at: datetime | None = None,
    status: str = "pending",
) -> uuid.UUID:
    """Insert one run row; ``dispatched`` gives it the queued-job dispatch shape."""
    run_id = uuid.uuid4()
    now = datetime.now(UTC) if created_at is None else created_at
    dispatched_at = now if dispatched else None
    dispatcher = "saq" if dispatched else None
    heartbeat_at = now if dispatched else None
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, account_id, "
                "trigger_type, status, input_hash, langgraph_thread_id, run_number, claim_count, "
                "dispatcher, dispatched_at, heartbeat_at, created_at, started_at) "
                "VALUES (:id, :oid, :pid, :sid, :uid, 'webhook', :status, 'hash', :thread, :rn, "
                "0, :dispatcher, :dispatched_at, :heartbeat_at, :created_at, NULL)"
            ),
            {
                "id": str(run_id),
                "oid": str(env.org_id),
                "pid": str(env.pipeline_id),
                "sid": str(snapshot_id),
                "uid": str(env.account_id),
                "status": status,
                "thread": f"{env.org_id}:{run_id}",
                "rn": run_number,
                "dispatcher": dispatcher,
                "dispatched_at": dispatched_at,
                "heartbeat_at": heartbeat_at,
                "created_at": now,
            },
        )
    return run_id


async def _fetch_run(db_engine: AsyncEngine, run_id: uuid.UUID) -> dict[str, Any]:
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, admission_deferred_at, dispatched_at, dispatcher, heartbeat_at, claim_count, error_code FROM runs WHERE id = :id"),
                {"id": str(run_id)},
            )
        ).one()
    return dict(row._mapping)


async def _run_matches_re_dispatch_predicate(db_engine: AsyncEngine, run_id: uuid.UUID) -> bool:
    predicate = _build_re_dispatch_predicate(reenqueue_window=60, stale_window=60, capacity_redispatch_seconds=60)
    async with db_engine.connect() as conn:
        matched = (await conn.execute(select(Run.id).where(predicate, Run.id == run_id))).scalar_one_or_none()
    return matched is not None


async def test_active_drain_defers_pending_sandbox_run(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    drain_env: _Env,
) -> None:
    """Active drain + pending sandbox run: parked, not claimed."""
    run_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.sandbox_snapshot_id, run_number=1, dispatched=True)
    await _set_drain(db_engine, active=True)

    deferred = await defer_sandbox_run_by_deploy_drain(app_engine, run_id=str(run_id), org_id=str(drain_env.org_id))

    assert deferred is True
    after = await _fetch_run(db_engine, run_id)
    assert after["status"] == "pending"
    assert after["admission_deferred_at"] is not None
    assert after["dispatched_at"] is None
    assert after["dispatcher"] is None
    assert after["heartbeat_at"] is None
    assert after["claim_count"] == 0
    assert after["error_code"] is None


async def test_non_sandbox_run_is_not_deferred_by_active_drain(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    drain_env: _Env,
) -> None:
    run_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.agent_snapshot_id, run_number=1, dispatched=True)
    await _set_drain(db_engine, active=True)

    deferred = await defer_sandbox_run_by_deploy_drain(app_engine, run_id=str(run_id), org_id=str(drain_env.org_id))

    assert deferred is False
    after = await _fetch_run(db_engine, run_id)
    assert after["admission_deferred_at"] is None
    assert after["dispatched_at"] is not None
    assert after["dispatcher"] == "saq"


async def test_inactive_drain_does_not_defer_a_sandbox_run(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    drain_env: _Env,
) -> None:
    run_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.sandbox_snapshot_id, run_number=1, dispatched=True)
    await _set_drain(db_engine, active=False)

    deferred = await defer_sandbox_run_by_deploy_drain(app_engine, run_id=str(run_id), org_id=str(drain_env.org_id))

    assert deferred is False
    after = await _fetch_run(db_engine, run_id)
    assert after["admission_deferred_at"] is None
    assert after["dispatched_at"] is not None


async def test_deferred_row_survives_the_never_dispatched_sweep_and_is_reconciled(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    drain_env: _Env,
) -> None:
    """The parked row is queued behind the drain, never killed or capacity-marked.

    The run is seeded aged (past the 300s never-dispatched window) so the real
    sweep WOULD collect it if the deferral marker did not exclude it — a
    control sibling without the marker proves the sweep actually fires.
    """
    aged = datetime.now(UTC) - timedelta(minutes=_OLD_MINUTES)
    deferred_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.sandbox_snapshot_id, run_number=1, dispatched=True, created_at=aged)
    control_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.sandbox_snapshot_id, run_number=2, dispatched=False, created_at=aged)
    await _set_drain(db_engine, active=True)

    deferred = await defer_sandbox_run_by_deploy_drain(app_engine, run_id=str(deferred_id), org_id=str(drain_env.org_id))
    assert deferred is True

    # Admitted by the real dispatcher_reconcile re-dispatch predicate.
    assert await _run_matches_re_dispatch_predicate(db_engine, deferred_id)

    # Not a capacity-defer candidate: the drain hold outranks capacity.
    after_deferred = await _fetch_run(db_engine, deferred_id)
    row_view = SimpleNamespace(
        status=after_deferred["status"],
        dispatched_at=after_deferred["dispatched_at"],
        admission_deferred_at=after_deferred["admission_deferred_at"],
    )
    assert _row_is_capacity_defer_candidate(row_view) is False

    # The real never-dispatched sweep leaves the deferred row alone and still
    # collects the control row (so the sweep genuinely fires in this fixture).
    sweep_ids: list[tuple[uuid.UUID, uuid.UUID]] = []
    expired_ids: list[tuple[uuid.UUID, uuid.UUID]] = []
    async with db_engine.connect() as conn, conn.begin():
        await _sweep_org_stale_runs(
            conn,
            org_id=drain_env.org_id,
            nd_window=_ND_WINDOW,
            wl_window=600,
            stranded_rows=[],
            terminalised_run_ids=sweep_ids,
            queue_expired_run_ids=expired_ids,
        )
    swept = {run_id for run_id, _ in sweep_ids} | {run_id for run_id, _ in expired_ids}
    assert deferred_id not in swept
    assert control_id in swept
    remaining = await _fetch_run(db_engine, deferred_id)
    assert remaining["status"] == "pending"
    assert remaining["admission_deferred_at"] is not None


async def test_dispatch_hold_keeps_the_marker_while_active_and_clears_it_on_release(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    drain_env: _Env,
) -> None:
    """``dispatch_run``'s hold keeps the marker while active; release clears it."""
    run_id = await _seed_pending_run(db_engine, drain_env, snapshot_id=drain_env.sandbox_snapshot_id, run_number=1, dispatched=True)
    await _set_drain(db_engine, active=True)
    assert await defer_sandbox_run_by_deploy_drain(app_engine, run_id=str(run_id), org_id=str(drain_env.org_id)) is True

    async with background_session(drain_env.org_id, engine=app_engine) as session:
        run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
        held = await _held_by_deploy_drain(session, run, run_id)
    assert held is True
    still_held = await _fetch_run(db_engine, run_id)
    assert still_held["admission_deferred_at"] is not None
    assert still_held["dispatched_at"] is None

    await _set_drain(db_engine, active=False)
    async with background_session(drain_env.org_id, engine=app_engine) as session:
        run = (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()
        released = await _held_by_deploy_drain(session, run, run_id)
    assert released is False
    after_release = await _fetch_run(db_engine, run_id)
    assert after_release["admission_deferred_at"] is None
    assert after_release["status"] == "pending"
