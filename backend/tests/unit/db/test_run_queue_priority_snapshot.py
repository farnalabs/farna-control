"""FAR-3739: create_run snapshots queue_priority and children inherit it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest
from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core import pipeline_execution as pe
from farna.db.crud.run import create_run
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.db.models.variant_group import VariantGroup

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000a0")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000a2")

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Pipeline.__table__,
        Team.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        PipelineSnapshot.__table__,
        EnvironmentProfile.__table__,
        Journey.__table__,
        VariantGroup.__table__,
        Check.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        RunBindingSnapshot.__table__,
    ],
)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _seed(session: AsyncSession, *, queue_priority: int) -> None:
    from tests.helpers.run_binding import seed_bound_local_profile

    session.add(Organisation(id=_ORG, name="test org", slug=f"test-{_ORG}"))
    await session.flush()
    profile_id = await seed_bound_local_profile(session, org_id=_ORG, account_id=_ORG)
    session.add(
        Pipeline(
            id=_PIPELINE,
            organisation_id=_ORG,
            name="pipeline",
            account_id=_ORG,
            visibility="org",
            queue_priority=queue_priority,
        )
    )
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json={"nodes": [], "edges": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            config_json={},
            run_context_defaults={},
            environment_profile_id=profile_id,
        )
    )
    await session.flush()


async def _create(session: AsyncSession, **options: Any) -> Run:
    return await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={},
        **options,
    )


async def test_trigger_run_snapshots_pipeline_priority(session: AsyncSession) -> None:
    await _seed(session, queue_priority=2)
    run = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="webhook",
        input_payload={},
    )
    assert run.queue_priority == 2


async def test_replay_run_copies_pipeline_priority(session: AsyncSession) -> None:
    await _seed(session, queue_priority=3)
    run = await _create(session, is_replay=True)
    assert run.queue_priority == 3


async def test_feedback_successor_copies_pipeline_priority(session: AsyncSession) -> None:
    await _seed(session, queue_priority=4)
    run = await _create(session, feedback_correction={"rejection_reason": "bad output", "is_correction_run": True})
    assert run.queue_priority == 4


async def test_variant_run_copies_pipeline_priority(session: AsyncSession) -> None:
    await _seed(session, queue_priority=6)
    run = await _create(session, variant_group_id=uuid.uuid4())
    assert run.queue_priority == 6


async def test_child_inherits_parent_priority_and_later_pipeline_edit_does_not_change_it(session: AsyncSession) -> None:
    await _seed(session, queue_priority=2)
    parent = await _create(session)
    assert parent.queue_priority == 2

    pipeline = await session.get(Pipeline, _PIPELINE)
    assert pipeline is not None
    pipeline.queue_priority = 8
    await session.flush()

    child = await _create(session, parent_run_id=parent.id)
    assert child.queue_priority == 2
    assert parent.queue_priority == 2

    stored = (await session.execute(select(Run).where(Run.id == child.id))).scalar_one()
    assert stored.queue_priority == 2


async def test_a_child_inherits_parent_priority_even_when_pipeline_is_higher_than_parent(session: AsyncSession) -> None:
    await _seed(session, queue_priority=7)
    parent = await _create(session)
    pipeline = await session.get(Pipeline, _PIPELINE)
    assert pipeline is not None
    pipeline.queue_priority = 1
    await session.flush()
    child = await _create(session, parent_run_id=parent.id)
    assert parent.queue_priority == 7
    assert child.queue_priority == 7


def test_hitl_resume_claim_never_rewrites_queue_priority() -> None:
    assert "queue_priority" not in str(pe._RESUME_CLAIM_UPDATE_SQL)
    assert "queue_priority" not in str(pe._RESUME_CLAIM_UPDATE_SQL_WITH_TOKEN)


class _ResolveSession:
    def __init__(self, row: Any) -> None:
        self.row = row

    async def execute(self, statement: Any) -> Any:
        row = self.row

        class _Result:
            def one_or_none(self) -> Any:
                return row

        return _Result()


async def test_resolve_priority_raises_when_parent_row_is_missing() -> None:
    from farna.db.crud.run import _resolve_run_queue_priority
    from farna.queue_priority import QueuePriorityError

    with pytest.raises(QueuePriorityError, match=r"parent run .* was not found"):
        await _resolve_run_queue_priority(
            _ResolveSession(None),  # type: ignore[arg-type]
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            parent_run_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
        )


async def test_resolve_priority_defaults_when_pipeline_row_is_missing(caplog: pytest.LogCaptureFixture) -> None:
    from farna.db.crud.run import _resolve_run_queue_priority
    from farna.queue_priority import QUEUE_PRIORITY_DEFAULT

    caplog.set_level("WARNING")
    result = await _resolve_run_queue_priority(
        _ResolveSession(None),  # type: ignore[arg-type]
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        parent_run_id=None,
        run_id=uuid.uuid4(),
    )
    assert result == QUEUE_PRIORITY_DEFAULT
    assert "queue_priority_pipeline_absent" in caplog.text


async def test_resolve_priority_rejects_invalid_stored_pipeline_priority() -> None:
    from farna.db.crud.run import _resolve_run_queue_priority
    from farna.queue_priority import QueuePriorityError

    pipeline_id = uuid.uuid4()
    row = type("Row", (), {"id": pipeline_id, "queue_priority": 10})()
    with pytest.raises(QueuePriorityError, match="pipeline"):
        await _resolve_run_queue_priority(
            _ResolveSession(row),  # type: ignore[arg-type]
            org_id=_ORG,
            pipeline_id=pipeline_id,
            parent_run_id=None,
            run_id=uuid.uuid4(),
        )
