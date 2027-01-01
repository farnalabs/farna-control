"""FAR-2938: the triage fallback boundary cannot fail open through a hidden pipeline.

Real Postgres (Testcontainers), under the non-superuser RLS role. The unit
twin (``tests/unit/core/test_triage.py``) runs on SQLite, where there is no
``rls_team_isolation`` and its pipeline defaults to ``visibility='org'`` — so
it cannot exercise the FAR-1513 shape this module pins:

* ``pipelines`` carries ``rls_team_isolation``. A caller-facing session sets
  only ``app.organisation_id`` (no user/execution context), so another team's
  ``visibility='team'`` pipeline is HIDDEN;
* the boundary predicate falls back to ``coalesce(Run.owner_team_id,
  Pipeline.owner_team_id)``. Hidden pipeline ⇒ NULL pipeline owner ⇒ a legacy
  NULL-stamp run resolves to "org-level" and is counted for EVERY team-scoped
  viewer;
* a run explicitly marked ``owner_unresolved = TRUE`` (ADR 070 §4 legacy) must
  also stay admin-only regardless of the pipeline's current owner.

The query is expected to read the pipeline owner team-blind (within the org),
keeping the explicit team predicate as the boundary. Both guards are required:
removing either one makes the assertions below fail.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.triage import query_fallback_rate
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


async def _seed_account(db_engine: AsyncEngine, org_id: uuid.UUID, email: str) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": email, "name": f"Account {email}"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return account_id


async def _seed_team(db_engine: AsyncEngine, org_id: uuid.UUID, account_id: uuid.UUID, name: str) -> uuid.UUID:
    team_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO teams (id, organisation_id, name, account_id, notification_endpoints, settings) VALUES (:id, :oid, :name, :aid, '[]'::json, '{}'::json)"),
            {"id": str(team_id), "oid": str(org_id), "name": name, "aid": str(account_id)},
        )
    return team_id


async def _seed_pipeline(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    name: str,
    visibility: str,
    owner_team_id: uuid.UUID | None,
) -> tuple[uuid.UUID, uuid.UUID]:
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, visibility, owner_team_id, workspace_id) VALUES "
                "(:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, :vis, :tid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": name,
                "aid": str(account_id),
                "vis": visibility,
                "tid": str(owner_team_id) if owner_team_id is not None else None,
            },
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
    return pipeline_id, snapshot_id


async def _seed_run(
    db_engine: AsyncEngine,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    completed_at: datetime,
    requires_human: bool,
    owner_team_id: uuid.UUID | None,
    owner_unresolved: bool | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, "
                "run_number, input_hash, langgraph_thread_id, completed_at, run_classification, "
                "owner_team_id, owner_unresolved) "
                "VALUES (:id, :oid, :pid, :sid, 'manual', 'complete', :num, :hash, :thread, :completed, "
                "CAST(:cls AS jsonb), :tid, :unresolved)"
            ),
            {
                "id": str(run_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "sid": str(snapshot_id),
                "num": int(run_id.int % 10**9) + 1,
                "hash": uuid.uuid4().hex,
                "thread": f"triage-scope-{run_id.hex}",
                "completed": completed_at,
                "cls": json.dumps({"value": "no_delivery", "triage": {"requires_human": requires_human}}),
                "tid": str(owner_team_id) if owner_team_id is not None else None,
                "unresolved": owner_unresolved,
            },
        )
    return run_id


@dataclass(frozen=True)
class _World:
    org_id: uuid.UUID
    team_a: uuid.UUID
    team_b: uuid.UUID
    pipeline_team_b: uuid.UUID
    total: int


async def _seed_world(db_engine: AsyncEngine) -> _World:
    org_id = await _seed_org(db_engine, "triage-scope")
    account_id = await _seed_account(db_engine, org_id, f"triage-scope-{org_id.hex[:8]}@example.com")
    team_a = await _seed_team(db_engine, org_id, account_id, f"team-a-{org_id.hex[:8]}")
    team_b = await _seed_team(db_engine, org_id, account_id, f"team-b-{org_id.hex[:8]}")
    pipeline_team_b, snapshot_team_b = await _seed_pipeline(
        db_engine,
        org_id,
        account_id,
        name=f"team-b-private-{org_id.hex[:8]}",
        visibility="team",
        owner_team_id=team_b,
    )
    pipeline_org, snapshot_org = await _seed_pipeline(
        db_engine,
        org_id,
        account_id,
        name=f"org-level-{org_id.hex[:8]}",
        visibility="org",
        owner_team_id=None,
    )
    now = datetime.now(UTC)
    # 1. A run owned by the caller's team: counted for team A.
    await _seed_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_org,
        snapshot_id=snapshot_org,
        completed_at=now - timedelta(days=1),
        requires_human=True,
        owner_team_id=team_a,
    )
    # 2. A run owned by team B: excluded from team A, counted for team B.
    await _seed_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_team_b,
        snapshot_id=snapshot_team_b,
        completed_at=now - timedelta(days=2),
        requires_human=False,
        owner_team_id=team_b,
    )
    # 3. THE FAIL-OPEN ROW: legacy NULL stamp in team B's team-private
    #    pipeline. Hidden-pipeline coalesce -> NULL -> "org-level" before the
    #    team-blind fix. Team-blind -> owner team B -> excluded from team A.
    await _seed_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_team_b,
        snapshot_id=snapshot_team_b,
        completed_at=now - timedelta(days=3),
        requires_human=True,
        owner_team_id=None,
    )
    # 4. Legacy marker in an org-level pipeline: must stay admin-only even
    #    though its pipeline owner is genuinely NULL.
    await _seed_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_org,
        snapshot_id=snapshot_org,
        completed_at=now - timedelta(days=4),
        requires_human=True,
        owner_team_id=None,
        owner_unresolved=True,
    )
    # 5. A genuinely org-level run: counted for every scoped caller.
    await _seed_run(
        db_engine,
        org_id=org_id,
        pipeline_id=pipeline_org,
        snapshot_id=snapshot_org,
        completed_at=now - timedelta(days=5),
        requires_human=False,
        owner_team_id=None,
    )
    return _World(org_id=org_id, team_a=team_a, team_b=team_b, pipeline_team_b=pipeline_team_b, total=5)


async def _scoped_total(app_engine: AsyncEngine, org_id: uuid.UUID, team_ids: tuple[uuid.UUID, ...] | None) -> int:
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as session, session.begin():
        # The caller-facing RLS context: org only, no user/execution context -
        # exactly what the analytics route establishes today.
        await set_rls_org(session, org_id)
        rate = await query_fallback_rate(
            session,
            org_id=org_id,
            date_from=now - timedelta(days=7),
            date_to=now,
            team_ids=team_ids,
        )
    return rate.total


async def test_team_private_pipeline_and_legacy_marker_are_not_counted(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    """A team-A viewer must not count team B's hidden-pipeline legacy run.

    Expected scoped totals with the fix: team A sees only its own run plus the
    genuinely org-level run (2); team B sees its two team-B-owned/legacy runs
    plus the org-level run (3). Before the team-blind read, the hidden
    team-private pipeline degraded to NULL and team A saw 3. Without the
    ``owner_unresolved`` exclusion, team B saw 4.
    """
    world = await _seed_world(db_engine)

    assert await _scoped_total(app_engine, world.org_id, (world.team_a,)) == 2
    assert await _scoped_total(app_engine, world.org_id, (world.team_b,)) == 3
    # Unscoped (admin) reads every run, including the legacy marker.
    assert await _scoped_total(app_engine, world.org_id, None) == world.total


async def test_hidden_pipeline_fallback_is_excluded_via_the_pipeline_id_filter(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    """Passing team B's pipeline_id does not let team A read its legacy run."""
    world = await _seed_world(db_engine)
    factory = async_sessionmaker(app_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as session, session.begin():
        await set_rls_org(session, world.org_id)
        rate = await query_fallback_rate(
            session,
            org_id=world.org_id,
            date_from=now - timedelta(days=7),
            date_to=now,
            team_ids=(world.team_a,),
            pipeline_id=world.pipeline_team_b,
        )
    assert rate.total == 0
    assert rate.rate is None
