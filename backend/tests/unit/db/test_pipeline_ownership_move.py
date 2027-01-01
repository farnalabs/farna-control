"""Propagating a pipeline owner change to its children (ADR 070 Phase 1A).

Migration 0369 stamped ``owner_team_id`` onto ``triggers`` and ``pipeline_edges``
at INSERT. A pipeline can move AFTER its children exist, and both move paths -
``db/crud/pipeline.update_pipeline`` (the single funnel for the REST and MCP
writes) and the bulk ``db/crud/team.reassign_team_resources_to_org`` on team
deletion - now re-stamp them in the same transaction.

These tests run the REAL CRUD functions against a real (in-memory SQLite)
session, so they exercise the actual statements rather than a mock's
expectations:

* a move A -> B re-stamps both child tables;
* a move to org (``owner_team_id = NULL``) sets the children NULL;
* a team-delete reassignment re-stamps them (and leaves another team's children
  alone);
* a write that does not change the owner issues no UPDATE at all - proved with a
  ``before_cursor_execute`` listener that records the SQL the session actually
  sent, not with a mock;
* an insert after a move stamps the NEW owner, so the insert guard and the
  propagation agree.

Exactly one UPDATE per child table is asserted on every path (the propagation is
a per-table statement, never a per-row loop).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.pipeline import update_pipeline
from farna.db.crud.team import reassign_team_resources_to_org
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_edge import PipelineEdge
from farna.db.models.trigger import Trigger
from farna.db.pipeline_ownership import restamp_pipeline_children

#: Every table the two move paths touch: the pipeline family under test plus the
#: other three resources ``reassign_team_resources_to_org`` bulk-rewrites.
_TABLE_NAMES = {
    "accounts",
    "collection_install",
    "connector_instances",
    "library_primitives",
    "model_backends",
    "organisations",
    "pipeline_edges",
    "pipelines",
    "teams",
    "triggers",
}


class _Statements:
    """The SQL the session actually sent (so "no UPDATE" is an observation)."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def updates_to(self, table: str) -> list[str]:
        marker = f"UPDATE {table} "
        return [sql for sql in self.sent if sql.lstrip().upper().startswith(marker.upper())]

    @property
    def updates(self) -> list[str]:
        return [sql for sql in self.sent if sql.lstrip().upper().startswith("UPDATE")]


@pytest.fixture
async def session() -> AsyncGenerator[tuple[AsyncSession, _Statements], None]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    statements = _Statements()

    def _record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.sent.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _record)
    async with engine.begin() as conn:
        tables = [t for t in Base.metadata.sorted_tables if t.name in _TABLE_NAMES]
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        # The propagation reads/writes only the listed tables; FK enforcement is
        # irrelevant here and off keeps the fixture to them (same as
        # ``test_pipeline_ownership``).
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            yield s, statements
    finally:
        await engine.dispose()


def _pipeline(session: AsyncSession, org: uuid.UUID, owner_team_id: uuid.UUID | None) -> Pipeline:
    pipeline = Pipeline(
        organisation_id=org,
        name=f"pipeline-{uuid.uuid4().hex[:8]}",
        account_id=uuid.uuid4(),
        visibility="org" if owner_team_id is None else "team",
        owner_team_id=owner_team_id,
        workspace_id=uuid.uuid4(),
    )
    session.add(pipeline)
    return pipeline


def _children(session: AsyncSession, pipeline: Pipeline) -> tuple[Trigger, PipelineEdge]:
    trigger = Trigger(
        organisation_id=pipeline.organisation_id,
        pipeline_id=pipeline.id,
        name=f"trigger-{uuid.uuid4().hex[:8]}",
        trigger_type="manual",
        account_id=uuid.uuid4(),
    )
    edge = PipelineEdge(
        organisation_id=pipeline.organisation_id,
        pipeline_id=pipeline.id,
        source_node_id=uuid.uuid4(),
        target_node_id=uuid.uuid4(),
    )
    session.add_all([trigger, edge])
    return trigger, edge


async def _seed(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, Pipeline, Trigger, PipelineEdge]:
    """One team-A-owned pipeline with a trigger and an edge, fully persisted."""
    org = uuid.uuid4()
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    pipeline = _pipeline(session, org, team_a)
    await session.flush()
    trigger, edge = _children(session, pipeline)
    await session.flush()
    return org, team_a, team_b, pipeline, trigger, edge


async def test_a_move_to_another_team_restamps_both_child_tables(session: tuple[AsyncSession, _Statements]) -> None:
    db, statements = session
    _org, _team_a, team_b, pipeline, trigger, edge = await _seed(db)

    await update_pipeline(db, pipeline.id, {"owner_team_id": team_b})
    await db.flush()

    assert pipeline.owner_team_id == team_b
    assert trigger.owner_team_id == team_b
    assert edge.owner_team_id == team_b
    # One statement per child table - never a per-row loop.
    assert len(statements.updates_to("triggers")) == 1
    assert len(statements.updates_to("pipeline_edges")) == 1


async def test_a_move_to_org_scope_clears_both_child_tables(session: tuple[AsyncSession, _Statements]) -> None:
    db, statements = session
    _org, _team_a, _team_b, pipeline, trigger, edge = await _seed(db)

    await update_pipeline(db, pipeline.id, {"owner_team_id": None, "visibility": "org"})
    await db.flush()

    assert pipeline.owner_team_id is None
    assert trigger.owner_team_id is None
    assert edge.owner_team_id is None
    assert len(statements.updates_to("triggers")) == 1
    assert len(statements.updates_to("pipeline_edges")) == 1


async def test_a_team_delete_reassignment_restamps_the_children(session: tuple[AsyncSession, _Statements]) -> None:
    db, statements = session
    org, team_a, team_b, pipeline, trigger, edge = await _seed(db)
    # A second pipeline owned by a DIFFERENT team: the bulk rewrite must not
    # touch it (the predicate is the child's own owner + the organisation).
    other_pipeline = _pipeline(db, org, team_b)
    await db.flush()
    other_trigger, other_edge = _children(db, other_pipeline)
    await db.flush()

    reassigned, touched = await reassign_team_resources_to_org(db, org_id=org, team_id=team_a)
    await db.flush()

    assert reassigned == 1
    assert touched == ["pipeline"]
    assert pipeline.owner_team_id is None
    assert pipeline.visibility == "org"
    assert trigger.owner_team_id is None
    assert edge.owner_team_id is None
    # The other team's live definition is untouched.
    assert other_pipeline.owner_team_id == team_b
    assert other_trigger.owner_team_id == team_b
    assert other_edge.owner_team_id == team_b
    assert len(statements.updates_to("triggers")) == 1
    assert len(statements.updates_to("pipeline_edges")) == 1


async def test_a_team_delete_reassignment_is_idempotent(session: tuple[AsyncSession, _Statements]) -> None:
    db, _statements = session
    org, team_a, _team_b, pipeline, trigger, edge = await _seed(db)

    await reassign_team_resources_to_org(db, org_id=org, team_id=team_a)
    await db.flush()
    reassigned, touched = await reassign_team_resources_to_org(db, org_id=org, team_id=team_a)
    await db.flush()

    assert reassigned == 0
    assert not touched
    assert pipeline.owner_team_id is None
    assert trigger.owner_team_id is None
    assert edge.owner_team_id is None


async def test_a_write_that_does_not_change_the_owner_issues_no_update(
    session: tuple[AsyncSession, _Statements],
) -> None:
    """A no-op owner write (same team) must not fire the propagation at all."""
    db, statements = session
    _org, team_a, _team_b, pipeline, trigger, edge = await _seed(db)
    statements.sent.clear()

    await update_pipeline(db, pipeline.id, {"owner_team_id": team_a})
    await db.flush()

    assert pipeline.owner_team_id == team_a
    assert trigger.owner_team_id == team_a
    assert edge.owner_team_id == team_a
    # No UPDATE was sent at all: not the pipeline, not either child table.
    assert not statements.updates
    assert not statements.updates_to("triggers")
    assert not statements.updates_to("pipeline_edges")


async def test_an_unrelated_write_does_not_touch_the_children(session: tuple[AsyncSession, _Statements]) -> None:
    """Only an OWNER change propagates - a rename is not a move."""
    db, statements = session
    _org, team_a, _team_b, pipeline, trigger, edge = await _seed(db)
    statements.sent.clear()

    await update_pipeline(db, pipeline.id, {"name": "renamed"})
    await db.flush()

    assert pipeline.name == "renamed"
    assert trigger.owner_team_id == team_a
    assert edge.owner_team_id == team_a
    assert not statements.updates_to("triggers")
    assert not statements.updates_to("pipeline_edges")


async def test_restamping_again_with_the_same_owner_changes_nothing(
    session: tuple[AsyncSession, _Statements],
) -> None:
    """The per-table statement is bounded by ``IS DISTINCT FROM``, so it is idempotent."""
    db, _statements = session
    _org, _team_a, team_b, pipeline, trigger, edge = await _seed(db)

    changed_first = await restamp_pipeline_children(db, pipeline_id=pipeline.id, owner_team_id=team_b)
    changed_again = await restamp_pipeline_children(db, pipeline_id=pipeline.id, owner_team_id=team_b)
    await db.flush()

    assert changed_first == 2
    assert changed_again == 0
    assert trigger.owner_team_id == team_b
    assert edge.owner_team_id == team_b


async def test_an_insert_after_the_move_stamps_the_new_owner(session: tuple[AsyncSession, _Statements]) -> None:
    """The insert guard and the propagation agree after a move.

    This is the failure the propagation exists to prevent: a child written after
    the move must carry the NEW team, and therefore so must the child written
    before it.
    """
    db, _statements = session
    _org, _team_a, team_b, pipeline, trigger, edge = await _seed(db)
    await update_pipeline(db, pipeline.id, {"owner_team_id": team_b})
    await db.flush()

    late_trigger, late_edge = _children(db, pipeline)
    await db.flush()

    assert trigger.owner_team_id == team_b
    assert edge.owner_team_id == team_b
    assert late_trigger.owner_team_id == team_b
    assert late_edge.owner_team_id == team_b


def test_the_fixture_covers_every_table_the_move_paths_touch() -> None:
    """``reassign_team_resources_to_org`` owns every table it rewrites.

    Without this, adding another reassigned model would make the bulk path
    raise ``no such table`` in the fixture above rather than fail on its own
    terms. FAR-2883 added the owner-only ``collection_install`` sweep.
    """
    from farna.db.crud.team import _REASSIGN_MODELS, _REASSIGN_OWNER_ONLY_MODELS

    assert {model.__tablename__ for model, _label in _REASSIGN_MODELS} <= _TABLE_NAMES
    assert {model.__tablename__ for model, _label in _REASSIGN_OWNER_ONLY_MODELS} <= _TABLE_NAMES
    assert {"triggers", "pipeline_edges"} <= _TABLE_NAMES
