"""FAR-3739: dispatch leapfrog helper against real SQLite query semantics."""

from __future__ import annotations

import itertools
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core import dispatch
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run

_ORG = uuid.uuid4()
_OTHER_ORG = uuid.uuid4()
_RUN_NUMBERS = itertools.count(1)


@pytest.fixture
async def maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Pipeline.__table__, Run.__table__]))
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _pipeline(
    *,
    max_concurrent_runs: int = 5,
    org_id: uuid.UUID = _ORG,
) -> Pipeline:
    pipeline_id = uuid.uuid4()
    return Pipeline(
        id=pipeline_id,
        organisation_id=org_id,
        name=f"p-{pipeline_id.hex[:6]}",
        account_id=org_id,
        max_concurrent_runs=max_concurrent_runs,
        queue_priority=5,
    )


def _run(
    *,
    pipeline: Pipeline,
    status: str = "pending",
    priority: int = 5,
    created_at: datetime,
    error_code: str | None = "pipeline_capacity",
    org_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    cancellation_requested: bool = False,
) -> Run:
    return Run(
        id=run_id or uuid.uuid4(),
        organisation_id=org_id or pipeline.organisation_id,
        pipeline_id=pipeline.id,
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        run_number=next(_RUN_NUMBERS),
        queue_priority=priority,
        input_hash="0" * 64,
        langgraph_thread_id=f"thread-{uuid.uuid4()}",
        status=status,
        error_code=error_code,
        cancellation_requested=cancellation_requested,
        created_at=created_at,
    )


async def test_better_key_queued_row_with_free_pipeline_wins(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline(max_concurrent_runs=5)
    target = _run(pipeline=pipeline, priority=5, created_at=now + timedelta(minutes=5))
    candidate = _run(pipeline=pipeline, priority=4, created_at=now + timedelta(minutes=10))
    async with maker() as session:
        session.add_all([pipeline, target, candidate])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead == candidate.id


async def test_same_priority_older_created_at_wins(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    target = _run(pipeline=pipeline, priority=5, created_at=now + timedelta(minutes=5))
    older = _run(pipeline=pipeline, priority=5, created_at=now + timedelta(minutes=1))
    async with maker() as session:
        session.add_all([pipeline, target, older])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead == older.id


async def test_equal_priority_and_created_at_lower_id_wins(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    created = now + timedelta(minutes=5)
    target = _run(
        pipeline=pipeline,
        priority=5,
        created_at=created,
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000020"),
    )
    lower = _run(
        pipeline=pipeline,
        priority=5,
        created_at=created,
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
    )
    async with maker() as session:
        session.add_all([pipeline, target, lower])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead == lower.id


async def test_only_candidate_in_capped_pipeline_does_not_block(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline(max_concurrent_runs=1)
    target = _run(pipeline=pipeline, priority=5, created_at=now + timedelta(minutes=5))
    candidate = _run(pipeline=pipeline, priority=1, created_at=now + timedelta(minutes=10))
    active = _run(
        pipeline=pipeline,
        status="running",
        priority=5,
        created_at=now,
        error_code=None,
    )
    async with maker() as session:
        session.add_all([pipeline, target, candidate, active])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead is None


async def test_no_better_queued_row_dispatches(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    target = _run(pipeline=pipeline, priority=5, created_at=now)
    async with maker() as session:
        session.add_all([pipeline, target])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead is None


async def test_other_org_and_cancelled_and_unmarked_rows_do_not_block(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    other_org_pipeline = _pipeline(org_id=_OTHER_ORG)
    target = _run(pipeline=pipeline, priority=5, created_at=now + timedelta(minutes=5))
    other_org = _run(pipeline=other_org_pipeline, priority=0, created_at=now, org_id=_OTHER_ORG)
    cancelled = _run(pipeline=pipeline, priority=0, created_at=now, cancellation_requested=True)
    unmarked = _run(pipeline=pipeline, priority=0, created_at=now, error_code=None)
    async with maker() as session:
        session.add_all([pipeline, other_org_pipeline, target, other_org, cancelled, unmarked])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead is None


async def test_parked_row_gets_pipeline_capacity_marker_and_explicit_detail(maker: async_sessionmaker[AsyncSession]) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    target = _run(pipeline=pipeline, priority=5, created_at=now)
    ahead_id = uuid.uuid4()
    async with maker() as session:
        session.add_all([pipeline, target])
        await session.flush()
        await dispatch._park_behind_higher_priority(session, target.id, target, ahead_id)
        await session.commit()
        stored = await session.get(Run, target.id)
    assert stored is not None
    assert stored.status == "pending"
    assert stored.error_code == "pipeline_capacity"
    assert stored.error_detail is not None
    assert str(ahead_id) in stored.error_detail
    assert "higher-priority" in stored.error_detail


class _FailOnUseSession:
    async def execute(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("non-pending run must not touch the session")


@pytest.mark.parametrize(
    "run",
    [None, SimpleNamespace(status="running")],
    ids=["missing-run", "non-pending-run"],
)
async def test_parking_helper_noops_when_run_is_not_pending(run: object) -> None:
    result = await dispatch._park_behind_higher_priority(
        cast(AsyncSession, _FailOnUseSession()),
        uuid.uuid4(),
        run,
        uuid.uuid4(),
    )
    assert result is None


class _FixedRowsSession:
    def __init__(self, results: list[list[Any]]) -> None:
        self.results = results

    async def execute(self, _statement: object) -> Any:
        rows = self.results.pop(0)

        class _Result:
            def all(self) -> list[Any]:
                return rows

        return _Result()


async def test_higher_priority_helper_rejects_invalid_target_priority() -> None:
    from farna.queue_priority import QueuePriorityError

    session = _FixedRowsSession([[(uuid.uuid4(), 10, datetime(2026, 1, 1, tzinfo=UTC))]])
    with pytest.raises(QueuePriorityError, match="must be an integer between 0 and 9"):
        await dispatch._higher_priority_queue_ahead(cast(AsyncSession, session), uuid.uuid4(), _ORG)


async def test_higher_priority_helper_rejects_invalid_candidate_priority() -> None:
    from farna.queue_priority import QueuePriorityError

    target_id = uuid.uuid4()
    created = datetime(2026, 1, 1, tzinfo=UTC)
    session = _FixedRowsSession(
        [
            [(target_id, 5, created)],
            [(uuid.uuid4(), 10)],
        ]
    )
    with pytest.raises(QueuePriorityError, match="must be an integer between 0 and 9"):
        await dispatch._higher_priority_queue_ahead(cast(AsyncSession, session), uuid.uuid4(), _ORG)


async def test_already_dispatched_pending_capacity_row_does_not_block(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    pipeline = _pipeline()
    target = _run(pipeline=pipeline, priority=5, created_at=now)
    dispatched = _run(pipeline=pipeline, priority=0, created_at=now + timedelta(minutes=1))
    dispatched.dispatched_at = now + timedelta(seconds=30)
    async with maker() as session:
        session.add_all([pipeline, target, dispatched])
        await session.flush()
        ahead = await dispatch._higher_priority_queue_ahead(session, target.id, _ORG)
    assert ahead is None
