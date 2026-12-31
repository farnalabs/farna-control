"""ADR 070 §3 — the earned-autonomy pin must read the pipeline through the grant.

``PipelineExecutor._read_live_earned_for_pin`` pins a run's *earned* autonomy
level at its first execution (FAR-1175). It reads the LIVE ``pipelines`` row —
which is TEAM-scoped — so the failure it can suffer is the quietest one in the
conversion: with org context only, ``get_pipeline`` returns ``None``, the helper
returns ``None``, and ``_resolve_earned_at_start`` falls back to the SNAPSHOT
DEFAULT. The run then executes at a WEAKER autonomy level than the pipeline
actually earned, with no error, no log line and no failing assertion anywhere —
a wrong control value in the security-relevant direction.

This module proves, against the migrated database with a NON-superuser (RLS
applied) engine, that:

* the team-private pipeline EXISTS (superuser read), so no arm below can pass
  because "there was nothing to find";
* an ORG-ONLY session reading it the way the helper used to reads ``None`` —
  the negative control that makes the grant load-bearing;
* the executor's own helper (which now acquires its session from
  ``background_session``) still returns the LIVE value;
* and the grant stays org-scoped: a different organisation reads ``None``.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.db.rls import set_rls_org

pytestmark = pytest.mark.integration

#: The live level the pipeline has EARNED. Deliberately different from the
#: snapshot default the caller would pin if the read were invisible.
EARNED_LIVE_LEVEL = "fully_autonomous"
#: The snapshot default the run would silently pin WITHOUT the grant.
SNAPSHOT_DEFAULT_LEVEL = "manual_approval"


async def _seed_team(db_engine: AsyncEngine, org_id: uuid.UUID, owner_id: uuid.UUID, label: str) -> uuid.UUID:
    """A committed team in ``org_id`` (RLS is bypassed on the migrator engine)."""
    from farna.db.crud.team import create_team

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
        team = await create_team(
            session,
            org_id=org_id,
            name=f"pin-grant-{label}-{uuid.uuid4().hex[:6]}",
            account_id=owner_id,
        )
        return team.id


async def _insert_team_private_pipeline(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    team_id: uuid.UUID,
) -> uuid.UUID:
    """A committed TEAM-PRIVATE pipeline carrying a live earned level."""
    pipeline_id = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, earned_autonomy_level, v"
                "isibility, owner_team_id, workspace_id) VALUES (:id, :oid, :name, :aid, 10, 30, 300, '{}'::json, '[]'::json, :"
                "default_level, :earned_level, 'team', :tid, test_default_workspace(:oid))"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "aid": str(account_id),
                "tid": str(team_id),
                "name": f"pin-grant-{pipeline_id.hex[:8]}",
                "default_level": SNAPSHOT_DEFAULT_LEVEL,
                "earned_level": EARNED_LIVE_LEVEL,
            },
        )
    return pipeline_id


async def _pipeline_row_exists(db_engine: AsyncEngine, pipeline_id: uuid.UUID) -> bool:
    """Superuser read — the team-private pipeline demonstrably exists, RLS aside."""
    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT id FROM pipelines WHERE id = :id"), {"id": str(pipeline_id)})).scalar_one_or_none()
    return row is not None


async def _earned_read_org_only(app_engine: AsyncEngine, org_id: uuid.UUID, pipeline_id: uuid.UUID) -> str | None:
    """The PRE-CONVERSION read: one transaction, org context only.

    Byte-for-byte the body ``_read_live_earned_for_pin`` used to run, so the
    negative control exercises the exact shape that would pin the wrong level.
    """
    from farna.db.crud.pipeline import get_pipeline

    factory = async_sessionmaker(app_engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        pipeline = await get_pipeline(session, pipeline_id, organisation_id=org_id)
        if pipeline is None:
            return None
        earned = getattr(pipeline, "earned_autonomy_level", None)
        return earned if isinstance(earned, str) and earned else None


async def _cleanup(db_engine: AsyncEngine, *, pipeline_id: uuid.UUID, team_id: uuid.UUID) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM pipelines WHERE id = :id"), {"id": str(pipeline_id)})
        await conn.execute(text("DELETE FROM team_memberships WHERE team_id = :id"), {"id": str(team_id)})
        await conn.execute(text("DELETE FROM teams WHERE id = :id"), {"id": str(team_id)})


async def test_the_earned_pin_reads_the_live_level_through_the_grant(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    """The grant is load-bearing: org-only returns None, the grant returns the live level."""
    team_id = await _seed_team(db_engine, test_org, test_user, "pin")
    pipeline_id = await _insert_team_private_pipeline(db_engine, test_org, test_user, team_id)

    try:
        # The premise: the team-private pipeline exists.
        assert await _pipeline_row_exists(db_engine, pipeline_id) is True

        # ARM 1 (NEGATIVE CONTROL) — org context ALONE cannot see it, so the old
        # body returned None and the run silently pinned the snapshot default.
        # Asserted first: if this arm ever reads the row, the rest proves nothing.
        assert await _earned_read_org_only(app_engine, test_org, pipeline_id) is None

        # ARM 2 — the executor's own helper, which now acquires its session from
        # background_session (org + app.execution_context), reads the LIVE value.
        executor = PipelineExecutor(app_engine)
        assert await executor._read_live_earned_for_pin(pipeline_id, test_org) == EARNED_LIVE_LEVEL

        # ARM 3 — the value it read is NOT the snapshot default, so ARM 2 cannot
        # be satisfied by the fallback path.
        assert EARNED_LIVE_LEVEL != SNAPSHOT_DEFAULT_LEVEL
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, team_id=team_id)


async def test_the_earned_pin_grant_widens_teams_only_never_organisations(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    """A different organisation reads None for the same pipeline, grant or not."""
    team_id = await _seed_team(db_engine, test_org, test_user, "org-scope")
    pipeline_id = await _insert_team_private_pipeline(db_engine, test_org, test_user, team_id)

    try:
        executor = PipelineExecutor(app_engine)
        assert await executor._read_live_earned_for_pin(pipeline_id, uuid.uuid4()) is None
    finally:
        await _cleanup(db_engine, pipeline_id=pipeline_id, team_id=team_id)
