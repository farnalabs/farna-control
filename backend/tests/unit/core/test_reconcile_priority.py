"""FAR-3739: reconciler priority order, keyset cursor, and queue expiry."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import Column, MetaData, Table, Text, Uuid, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.core import cron_helpers as ch
from farna.core.cron_helpers import _ReconcileRowCursor
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_node_outputs import RunNodeOutput


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


def test_legacy_cursor_without_priority_is_discarded_and_sweep_restarts_from_head() -> None:
    async def _run() -> None:
        org_id = uuid.uuid4()
        redis = _FakeRedis()
        legacy = {"created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(), "id": str(uuid.uuid4())}
        redis.store[ch._reconcile_row_cursor_key(org_id)] = json.dumps(legacy)
        assert await ch._read_reconcile_row_cursor(redis, org_id) is None

    import asyncio

    asyncio.run(_run())


@pytest.mark.parametrize("raw_priority", [None, -1, 10, "5", True])
def test_cursor_with_invalid_or_missing_priority_is_discarded(raw_priority: Any) -> None:
    payload: dict[str, Any] = {
        "created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
        "id": str(uuid.uuid4()),
    }
    if raw_priority is not None:
        payload["queue_priority"] = raw_priority

    async def _run() -> None:
        org_id = uuid.uuid4()
        redis = _FakeRedis()
        redis.store[ch._reconcile_row_cursor_key(org_id)] = json.dumps(payload)
        assert await ch._read_reconcile_row_cursor(redis, org_id) is None

    import asyncio

    asyncio.run(_run())


def test_cursor_round_trips_all_three_key_parts() -> None:
    async def _run() -> None:
        org_id = uuid.uuid4()
        redis = _FakeRedis()
        cursor = _ReconcileRowCursor(queue_priority=3, created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, org_id, cursor)
        stored = json.loads(redis.store[ch._reconcile_row_cursor_key(org_id)])
        assert stored["queue_priority"] == 3
        assert stored["id"] == str(cursor.run_id)
        assert await ch._read_reconcile_row_cursor(redis, org_id) == cursor

    import asyncio

    asyncio.run(_run())


def _tuning() -> ch.ReconcileTuning:
    return ch.ReconcileTuning(
        nodeless_window=15,
        max_age_minutes=135,
        claim_cap=3,
        stale_window=90,
        capacity_redispatch_seconds=60,
        hitl_review_cancel_grace_seconds=3600,
    )


async def _seed_priority_rows(specs: list[tuple[int, datetime, uuid.UUID]]) -> tuple[Any, uuid.UUID]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    checkpoints = Table("checkpoints", MetaData(), Column("organisation_id", Uuid), Column("thread_id", Text))
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Run.__table__, RunNodeOutput.__table__, Pipeline.__table__, PipelineSnapshot.__table__],
            )
        )
        await conn.run_sync(lambda sync_conn: checkpoints.create(sync_conn, checkfirst=True))
    org_id = uuid.uuid4()
    rows = [
        {
            "id": run_id,
            "organisation_id": org_id,
            "pipeline_id": uuid.uuid4(),
            "snapshot_id": uuid.uuid4(),
            "trigger_type": "manual",
            "run_number": index + 1,
            "queue_priority": priority,
            "input_hash": f"{index:064d}",
            "langgraph_thread_id": f"thread-{index}",
            "status": "pending",
            "created_at": created_at,
        }
        for index, (priority, created_at, run_id) in enumerate(specs)
    ]
    async with engine.begin() as conn:
        await conn.execute(Run.__table__.insert(), rows)
    return engine, org_id


async def test_budgeted_candidate_page_orders_by_priority_created_at_id_and_cycles_cleanly() -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    r_id_high = uuid.UUID("00000000-0000-0000-0000-000000000001")
    r_id_low = uuid.UUID("00000000-0000-0000-0000-000000000002")
    specs = [
        (5, base + timedelta(seconds=2), uuid.uuid4()),
        (0, base + timedelta(seconds=5), uuid.uuid4()),
        (5, base + timedelta(seconds=1), r_id_low),
        (9, base, uuid.uuid4()),
        (5, base + timedelta(seconds=1), r_id_high),
        (5, base + timedelta(seconds=10), uuid.uuid4()),
    ]
    engine, org_id = await _seed_priority_rows(specs)
    try:
        expected = sorted(specs, key=lambda item: (item[0], item[1], item[2]))
        expected_ids = [run_id for _priority, _created, run_id in expected]
        maker = async_sessionmaker(engine, expire_on_commit=False)
        with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
            cursor: _ReconcileRowCursor | None = None
            collected: list[uuid.UUID] = []
            ticks = 0
            while True:
                async with maker() as session:
                    page = await ch._fetch_reconcile_org_rows(
                        session,
                        org_id,
                        true(),
                        _tuning(),
                        2,
                        lambda _detail: None,
                        cursor,
                    )
                ticks += 1
                collected.extend(row.id for row in page.rows)
                cursor = page.next_cursor
                if cursor is None:
                    break
        assert collected == expected_ids
        assert ticks == 3
        assert len(set(collected)) == len(expected_ids)
    finally:
        await engine.dispose()


async def test_admission_predicate_is_in_candidate_where_before_limit() -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    excluded_id = uuid.UUID("00000000-0000-0000-0000-0000000000ff")
    valid_a = uuid.uuid4()
    valid_b = uuid.uuid4()
    specs = [
        (0, base, excluded_id),
        (5, base + timedelta(seconds=1), valid_a),
        (5, base + timedelta(seconds=2), valid_b),
    ]
    engine, org_id = await _seed_priority_rows(specs)
    try:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
            async with maker() as session:
                page = await ch._fetch_reconcile_org_rows(
                    session,
                    org_id,
                    Run.id != excluded_id,
                    _tuning(),
                    2,
                    lambda _detail: None,
                    None,
                )
        assert [row.id for row in page.rows] == [valid_a, valid_b]
        assert page.capped is False
        assert page.next_cursor is None
    finally:
        await engine.dispose()


async def test_unbudgeted_fetch_uses_the_same_priority_order() -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    specs = [
        (7, base, uuid.uuid4()),
        (1, base + timedelta(seconds=3), uuid.uuid4()),
        (1, base + timedelta(seconds=1), uuid.uuid4()),
    ]
    engine, org_id = await _seed_priority_rows(specs)
    try:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
            async with maker() as session:
                page = await ch._fetch_reconcile_org_rows(
                    session,
                    org_id,
                    true(),
                    _tuning(),
                    None,
                    lambda _detail: None,
                )
        expected = sorted(specs, key=lambda item: (item[0], item[1], item[2]))
        assert [row.id for row in page.rows] == [run_id for _p, _c, run_id in expected]
    finally:
        await engine.dispose()


class _CommitNoop:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _ExpirySession:
    def __init__(self, expired_id: uuid.UUID) -> None:
        self.expired_id = expired_id
        self.statements: list[str] = []

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def begin(self) -> _CommitNoop:
        return _CommitNoop()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def rollback(self) -> None:
        return None

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        self.statements.append(sql)
        result = MagicMock()
        if "queue.expired" in sql:
            result.all.return_value = [(self.expired_id,)]
        else:
            result.all.return_value = []
        return result


async def test_reconcile_expires_timed_out_queue_row_first_and_never_dispatches_it() -> None:
    expired_id = uuid.uuid4()
    session = _ExpirySession(expired_id)
    org_id = uuid.uuid4()
    summary = ch._dispatcher_summary()
    terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []
    fetch_order: list[list[str]] = []

    async def _fetch(*_args: Any, **_kwargs: Any) -> Any:
        fetch_order.append(list(session.statements))
        return ch._ReconcileRowPage(rows=[], next_cursor=None, capped=False)

    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_set_org_statement_timeout", new_callable=AsyncMock),
        patch.object(ch, "_execute_reconcile_batch_terminalizers", new_callable=AsyncMock),
        patch.object(ch, "_fetch_reconcile_org_rows", side_effect=_fetch),
    ):
        await ch._reconcile_org(
            factory=MagicMock(return_value=session),
            q=MagicMock(),
            redis_client=AsyncMock(),
            org_id=org_id,
            re_dispatch_predicate=ch.text("1 = 1"),
            tuning=_tuning(),
            enqueue_failed_redispatched=0,
            summary=summary,
            terminalized_run_ids=terminalized,
        )

    expiry_at = next(index for index, sql in enumerate(session.statements) if "queue.expired" in sql)
    assert fetch_order
    assert fetch_order[0][expiry_at] == session.statements[expiry_at]
    assert "status = 'rejected'" in session.statements[expiry_at]
    assert summary["queue_expired_swept"] == 1
    assert terminalized == [(expired_id, org_id)]
    assert summary["scanned"] == 0


class _InvalidPrioritySession:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, _stmt: Any) -> Any:
        rows = self.rows

        class _Result:
            def all(self) -> list[Any]:
                return rows

        return _Result()


async def test_fetch_reconcile_org_rows_rejects_an_out_of_range_priority() -> None:
    from farna.queue_priority import QueuePriorityError

    row = SimpleNamespace(id=uuid.uuid4(), queue_priority=10)
    with pytest.raises(QueuePriorityError, match="must be an integer between 0 and 9"):
        await ch._fetch_reconcile_org_rows(
            cast(AsyncSession, _InvalidPrioritySession([row])),
            uuid.uuid4(),
            true(),
            _tuning(),
            None,
            lambda _detail: None,
        )
