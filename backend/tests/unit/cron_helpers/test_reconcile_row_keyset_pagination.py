from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import Column, MetaData, Table, Text, Uuid, true
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.core import cron_helpers as ch
from farna.core.cron_helpers import _ReconcileRowCursor, _ReconcileRowPage
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_node_outputs import RunNodeOutput

ORG = uuid.uuid4()


def _tuning() -> ch.ReconcileTuning:
    return ch.ReconcileTuning(
        nodeless_window=15,
        max_age_minutes=135,
        claim_cap=3,
        stale_window=90,
        capacity_redispatch_seconds=60,
        hitl_review_cancel_grace_seconds=3600,
    )


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


class TestReconcileRowCursorStorage:
    async def test_round_trip_through_redis(self) -> None:
        redis = _FakeRedis()
        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, cursor)
        assert await ch._read_reconcile_row_cursor(redis, ORG) == cursor
        assert ch._reconcile_row_cursor_key(ORG) in redis.store

    async def test_write_normalizes_naive_timestamp_to_utc(self) -> None:
        redis = _FakeRedis()
        naive = datetime(2026, 1, 1, 0, 0, 0)
        await ch._write_reconcile_row_cursor(redis, ORG, _ReconcileRowCursor(queue_priority=5, created_at=naive, run_id=uuid.uuid4()))
        loaded = await ch._read_reconcile_row_cursor(redis, ORG)
        assert loaded is not None
        assert loaded.created_at.tzinfo is not None
        assert loaded.created_at == naive.replace(tzinfo=UTC)

    async def test_writing_none_deletes_the_cursor(self) -> None:
        redis = _FakeRedis()
        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, cursor)
        await ch._write_reconcile_row_cursor(redis, ORG, None)
        assert ch._reconcile_row_cursor_key(ORG) not in redis.store

    async def test_read_decodes_bytes(self) -> None:
        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        payload = json.dumps(
            {
                "queue_priority": cursor.queue_priority,
                "created_at": cursor.created_at.isoformat(),
                "id": str(cursor.run_id),
            }
        ).encode()

        class _BytesRedis(_FakeRedis):
            async def get(self, key: str) -> bytes:
                return payload

        assert await ch._read_reconcile_row_cursor(_BytesRedis(), ORG) == cursor

    async def test_read_rejects_invalid_utf8_bytes(self) -> None:
        class _BrokenRedis(_FakeRedis):
            async def get(self, key: str) -> bytes:
                return b"\xff\xfe"

        assert await ch._read_reconcile_row_cursor(_BrokenRedis(), ORG) is None

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "{not-json",
            json.dumps({"created_at": "nope", "id": "x"}),
            json.dumps({"created_at": "2026-01-01T00:00:00", "id": "not-a-uuid"}),
            json.dumps({"created_at": "2026-01-01T00:00:00", "id": 5}),
            json.dumps({"created_at": "2026-01-01T00:00:00", "id": "00000000-0000-0000-0000-000000000001"}),
            json.dumps({"id": "00000000-0000-0000-0000-000000000001"}),
            json.dumps(["a"]),
        ],
        ids=[
            "none",
            "not-json",
            "bad-timestamp",
            "bad-uuid",
            "non-string-id",
            "naive-timestamp",
            "missing-created-at",
            "list",
        ],
    )
    async def test_read_rejects_malformed_payloads(self, raw: Any) -> None:
        class _RawRedis(_FakeRedis):
            async def get(self, key: str) -> Any:
                return raw

        assert await ch._read_reconcile_row_cursor(_RawRedis(), ORG) is None

    async def test_read_swallows_redis_failure_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        class _FailingRedis(_FakeRedis):
            async def get(self, key: str) -> str:
                raise RuntimeError("redis down")

        with caplog.at_level(logging.WARNING, logger="farna.core.cron_helpers"):
            assert await ch._read_reconcile_row_cursor(_FailingRedis(), ORG) is None
        messages = [message for message in caplog.messages if "reconcile_row_cursor_read_failed" in message]
        assert len(messages) == 1

    async def test_read_propagates_cancelled(self) -> None:
        class _CancellingRedis(_FakeRedis):
            async def get(self, key: str) -> str:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await ch._read_reconcile_row_cursor(_CancellingRedis(), ORG)

    async def test_write_swallows_redis_failure_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        class _FailingRedis(_FakeRedis):
            async def set(self, key: str, value: str, ex: int | None = None) -> None:
                raise RuntimeError("redis down")

            async def delete(self, key: str) -> None:
                raise RuntimeError("redis down")

        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        with caplog.at_level(logging.WARNING, logger="farna.core.cron_helpers"):
            await ch._write_reconcile_row_cursor(_FailingRedis(), ORG, cursor)
            await ch._write_reconcile_row_cursor(_FailingRedis(), ORG, None)
        messages = [message for message in caplog.messages if "reconcile_row_cursor_write_failed" in message]
        assert len(messages) == 2

    async def test_write_propagates_cancelled(self) -> None:
        class _CancellingRedis(_FakeRedis):
            async def set(self, key: str, value: str, ex: int | None = None) -> None:
                raise asyncio.CancelledError

            async def delete(self, key: str) -> None:
                raise asyncio.CancelledError

        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        with pytest.raises(asyncio.CancelledError):
            await ch._write_reconcile_row_cursor(_CancellingRedis(), ORG, cursor)
        with pytest.raises(asyncio.CancelledError):
            await ch._write_reconcile_row_cursor(_CancellingRedis(), ORG, None)


def _page_row(index: int, *, admitted: bool = True, priority: int = 5) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        queue_priority=priority,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
        reconcile_admitted=admitted,
    )


class TestReconcileRowPage:
    def test_under_budget_admits_only_reconcilable_rows(self) -> None:
        rows = [_page_row(0), _page_row(1, admitted=False), _page_row(2)]
        page = ch._reconcile_row_page(rows, 5)
        assert page.capped is False
        assert page.next_cursor is None
        assert [row.id for row in page.rows] == [rows[0].id, rows[2].id]

    def test_capped_page_limits_rows_and_advances_cursor(self) -> None:
        rows = [_page_row(index) for index in range(4)]
        page = ch._reconcile_row_page(rows, 3)
        assert page.capped is True
        assert [row.id for row in page.rows] == [rows[0].id, rows[1].id, rows[2].id]
        assert page.next_cursor == _ReconcileRowCursor(queue_priority=5, created_at=rows[2].created_at, run_id=rows[2].id)

    def test_capped_with_zero_budget_has_no_cursor(self) -> None:
        rows = [_page_row(0)]
        page = ch._reconcile_row_page(rows, 0)
        assert page.capped is True
        assert page.next_cursor is None
        assert not page.rows


class TestReconcileCommittedCursor:
    def test_uncapped_page_clears_the_cursor(self) -> None:
        prior = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=None, capped=False)
        assert ch._reconcile_committed_cursor(page, 1, prior) is None

    def test_fully_processed_capped_page_uses_page_tail(self) -> None:
        tail = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 1, None) == tail

    def test_empty_capped_page_uses_page_tail(self) -> None:
        tail = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 0, None) == tail

    def test_none_processed_keeps_the_prior_cursor(self) -> None:
        prior = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        tail = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 0, prior) == prior

    def test_partial_processing_cursors_at_the_last_processed_row(self) -> None:
        rows = [_page_row(0), _page_row(1), _page_row(2)]
        tail = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=rows, next_cursor=tail, capped=True)
        expected = _ReconcileRowCursor(queue_priority=5, created_at=rows[1].created_at, run_id=rows[1].id)
        assert ch._reconcile_committed_cursor(page, 2, None) == expected


class TestReconcileRowCandidatePageQuery:
    @staticmethod
    def _page(row_budget: int, cursor: _ReconcileRowCursor | None) -> Any:
        return ch._reconcile_row_candidate_page(
            ORG,
            row_budget,
            cursor,
            re_dispatch_predicate=Run.status == "pending",
            capacity_admissible=true(),
        )

    @pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
    def test_candidate_page_orders_and_limits_in_both_dialects(self, dialect: Any) -> None:
        page = self._page(5, None)
        compiled = str(page.compile(dialect=dialect))
        assert "ORDER BY runs.queue_priority, runs.created_at, runs.id" in compiled
        assert "LIMIT" in compiled
        assert "runs.organisation_id" in compiled
        assert "runs.status IN" in compiled

    def test_candidate_page_applies_keyset_after_cursor(self) -> None:
        cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        compiled = str(self._page(5, cursor).compile(dialect=postgresql.dialect()))
        assert "runs.queue_priority >" in compiled
        assert "runs.queue_priority =" in compiled
        assert "runs.created_at >" in compiled
        assert "runs.created_at =" in compiled
        assert "runs.id >" in compiled

    def test_candidate_page_without_cursor_has_no_keyset_clause(self) -> None:
        compiled = str(self._page(5, None).compile(dialect=postgresql.dialect()))
        assert "runs.queue_priority >" not in compiled
        assert "runs.created_at >" not in compiled

    def test_candidate_page_admission_predicates_are_in_the_page_where(self) -> None:
        page = ch._reconcile_row_candidate_page(
            ORG,
            5,
            None,
            re_dispatch_predicate=Run.status == "pending",
            capacity_admissible=Run.error_code != "cancelled",
        )
        compiled = str(page.compile(dialect=postgresql.dialect()))
        assert "runs.status =" in compiled
        assert "runs.error_code !=" in compiled


class _CapturingSession:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rows = rows or []
        self.statements: list[Any] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append(statement)
        result = MagicMock()
        result.all.return_value = self.rows
        return result


class TestFetchReconcileOrgRowsBoundedQuery:
    async def test_budgeted_fetch_limits_candidate_page_and_returns_admitted_rows(self) -> None:
        rows = [_page_row(0), _page_row(1)]
        session = _CapturingSession(rows)
        with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
            page = await ch._fetch_reconcile_org_rows(
                session,
                ORG,
                Run.status == "pending",
                _tuning(),
                2,
                lambda _detail: None,
            )
        assert len(session.statements) == 1
        compiled = str(session.statements[0].compile(dialect=postgresql.dialect()))
        assert "reconcile_candidate_page" in compiled
        assert "reconcile_admitted" in compiled
        assert "ORDER BY reconcile_candidate_page.candidate_queue_priority, reconcile_candidate_page.candidate_created_at" in compiled
        assert page.capped is False
        assert len(page.rows) == 2

    async def test_unbudgeted_fetch_keeps_unlimited_select(self) -> None:
        session = _CapturingSession([])
        with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
            page = await ch._fetch_reconcile_org_rows(
                session,
                ORG,
                Run.status == "pending",
                _tuning(),
                None,
                lambda _detail: None,
            )
        compiled = str(session.statements[0].compile(dialect=postgresql.dialect()))
        assert "LIMIT" not in compiled
        assert page.capped is False
        assert page.next_cursor is None


class _SeededBacklog:
    def __init__(self, engine: Any, org_id: uuid.UUID, seeded_ids: list[uuid.UUID]) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.org_id = org_id
        self.seeded_ids = seeded_ids


async def _seed_backlog(backlog: int, *, statuses: list[str] | None = None) -> _SeededBacklog:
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
    base = datetime(2026, 1, 1, tzinfo=UTC)
    org_id = uuid.uuid4()
    seeded_ids: list[uuid.UUID] = []
    rows: list[dict[str, Any]] = []
    for index in range(backlog):
        run_id = uuid.uuid4()
        seeded_ids.append(run_id)
        status = "pending" if statuses is None else statuses[index % len(statuses)]
        rows.append(
            {
                "id": run_id,
                "organisation_id": org_id,
                "pipeline_id": uuid.uuid4(),
                "snapshot_id": uuid.uuid4(),
                "trigger_type": "manual",
                "run_number": index + 1,
                "input_hash": f"{index:064d}",
                "langgraph_thread_id": f"thread-{index}",
                "status": status,
                "created_at": base + timedelta(seconds=index),
            }
        )
    async with engine.begin() as conn:
        await conn.execute(Run.__table__.insert(), rows)
    return _SeededBacklog(engine=engine, org_id=org_id, seeded_ids=seeded_ids)


class TestReconcileRowKeysetPagination:
    @pytest.mark.parametrize(("backlog", "budget", "expected_ticks"), [(250, 10, 25), (10_000, 1000, 10)])
    async def test_bounded_tick_reaches_every_queued_run_over_successive_ticks(
        self,
        backlog: int,
        budget: int,
        expected_ticks: int,
    ) -> None:
        db = await _seed_backlog(backlog)
        try:
            redis = _FakeRedis()
            reached: list[uuid.UUID] = []
            tick_sizes: list[int] = []
            cursor = await ch._read_reconcile_row_cursor(redis, db.org_id)
            with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
                while len(reached) < backlog:
                    async with db.factory() as session:
                        page = await ch._fetch_reconcile_org_rows(
                            session,
                            db.org_id,
                            Run.status == "pending",
                            _tuning(),
                            budget,
                            lambda _detail: None,
                            cursor,
                        )
                    tick_sizes.append(len(page.rows))
                    reached.extend(row.id for row in page.rows)
                    await ch._write_reconcile_row_cursor(redis, db.org_id, page.next_cursor)
                    cursor = await ch._read_reconcile_row_cursor(redis, db.org_id)
            assert len(tick_sizes) == expected_ticks
            assert all(size <= budget for size in tick_sizes)
            assert len(reached) == backlog
            assert len(set(reached)) == backlog
            assert reached == db.seeded_ids
            assert await ch._read_reconcile_row_cursor(redis, db.org_id) is None
        finally:
            await db.engine.dispose()

    async def test_higher_priority_row_inserted_between_ticks_is_reached_without_duplicates(self) -> None:
        db = await _seed_backlog(2)
        try:
            redis = _FakeRedis()
            with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
                async with db.factory() as session:
                    first = await ch._fetch_reconcile_org_rows(
                        session,
                        db.org_id,
                        Run.status == "pending",
                        _tuning(),
                        1,
                        lambda _detail: None,
                        None,
                    )
                assert [row.id for row in first.rows] == db.seeded_ids[:1]
                assert first.next_cursor is not None
                await ch._write_reconcile_row_cursor(redis, db.org_id, first.next_cursor)

                inserted_id = uuid.uuid4()
                async with db.engine.begin() as conn:
                    await conn.execute(
                        Run.__table__.insert(),
                        [
                            {
                                "id": inserted_id,
                                "organisation_id": db.org_id,
                                "pipeline_id": uuid.uuid4(),
                                "snapshot_id": uuid.uuid4(),
                                "trigger_type": "manual",
                                "run_number": 3,
                                "input_hash": f"{3:064d}",
                                "langgraph_thread_id": "thread-urgent",
                                "status": "pending",
                                "queue_priority": 0,
                                "created_at": datetime(2026, 1, 1, 0, 2, tzinfo=UTC),
                            }
                        ],
                    )

                cursor = await ch._read_reconcile_row_cursor(redis, db.org_id)
                assert cursor is not None
                async with db.factory() as session:
                    second = await ch._fetch_reconcile_org_rows(
                        session,
                        db.org_id,
                        Run.status == "pending",
                        _tuning(),
                        1,
                        lambda _detail: None,
                        cursor,
                    )
                assert [row.id for row in second.rows] == db.seeded_ids[1:]
                assert second.next_cursor is None
                await ch._write_reconcile_row_cursor(redis, db.org_id, second.next_cursor)

                async with db.factory() as session:
                    wrapped = await ch._fetch_reconcile_org_rows(
                        session,
                        db.org_id,
                        Run.status == "pending",
                        _tuning(),
                        1,
                        lambda _detail: None,
                        None,
                    )
                reached = [row.id for row in first.rows] + [row.id for row in second.rows] + [row.id for row in wrapped.rows]
                assert reached == [db.seeded_ids[0], db.seeded_ids[1], inserted_id]
                assert len(set(reached)) == 3
        finally:
            await db.engine.dispose()

    @pytest.mark.parametrize("backlog", [10, 10_000])
    async def test_tick_size_depends_on_budget_not_backlog(self, backlog: int) -> None:
        db = await _seed_backlog(backlog)
        try:
            budget = 5
            with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
                async with db.factory() as session:
                    page = await ch._fetch_reconcile_org_rows(
                        session,
                        db.org_id,
                        Run.status == "pending",
                        _tuning(),
                        budget,
                        lambda _detail: None,
                    )
            assert len(page.rows) == budget
            assert page.capped is True
            assert [row.id for row in page.rows] == db.seeded_ids[:budget]
        finally:
            await db.engine.dispose()

    async def test_candidate_page_skips_terminal_statuses(self) -> None:
        db = await _seed_backlog(6, statuses=["complete", "pending", "failed", "pending", "cancelled", "pending"])
        try:
            with patch.object(ch, "_reconcile_capacity_marker_exclusion", lambda _seconds: true()):
                async with db.factory() as session:
                    page = await ch._fetch_reconcile_org_rows(
                        session,
                        db.org_id,
                        Run.status == "pending",
                        _tuning(),
                        10,
                        lambda _detail: None,
                    )
            assert len(page.rows) == 3
            assert all(row.status == "pending" for row in page.rows)
        finally:
            await db.engine.dispose()


class _CommitRecorder:
    def __init__(self, session: _RecordingSession) -> None:
        self.session = session

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
        if exc_type is None and not self.session.rolled_back:
            self.session.events.append("commit")
        else:
            self.session.events.append("rollback")
        return False


class _RecordingSession:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.rolled_back = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _CommitRecorder:
        return _CommitRecorder(self)

    async def rollback(self) -> None:
        self.rolled_back = True
        self.events.append("rollback")

    async def execute(self, _statement: Any, _params: Any = None) -> Any:
        # The per-org queue-expiry UPDATE runs before the row select; record it
        # so ordering assertions can observe it, and return no expired ids.
        self.events.append("queue_expire")
        result = MagicMock()
        result.all.return_value = []
        return result


class _RecordingRedis(_FakeRedis):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    async def get(self, key: str) -> str | None:
        self.events.append("cursor_read")
        return await super().get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.events.append("cursor_write")
        await super().set(key, value, ex=ex)

    async def delete(self, key: str) -> None:
        self.events.append("cursor_write")
        await super().delete(key)


class _GatedWriteRedis(_RecordingRedis):
    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.write_started = asyncio.Event()
        self.release_write = asyncio.Event()

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.write_started.set()
        await self.release_write.wait()
        await super().set(key, value, ex=ex)


def _row_for_loop(index: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        queue_priority=5,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
        reconcile_admitted=True,
        status="pending",
        dispatched_at=None,
        admission_deferred_at=None,
        pipeline_id=uuid.uuid4(),
    )


def _reconcile_context(redis: Any, session: _RecordingSession) -> ch._ReconcileContext:
    return ch._ReconcileContext(
        factory=MagicMock(return_value=session),
        q=MagicMock(),
        redis_client=redis,
        re_dispatch_predicate=ch.text("1 = 1"),
        tuning=_tuning(),
        terminalize_max=ch._TERMINALIZE_UNLIMITED_ROWS,
        early_detect_minutes=None,
        max_rows=10,
        summary=ch._dispatcher_summary(),
        terminalized_run_ids=[],
        age_gate_run_ids=[],
        outer_budget_seconds=30,
        org_budget_seconds=30,
    )


async def _attempt_org(
    redis: Any,
    ctx: ch._ReconcileContext,
    *,
    page: _ReconcileRowPage,
    row_budget: int | None = 5,
    org_slice_seconds: float = 5.0,
    fetch_side_effect: Exception | None = None,
    row_side_effect: Exception | None = None,
) -> tuple[AsyncMock, int | None]:
    fetch_kwargs: dict[str, Any] = {"new_callable": AsyncMock}
    if fetch_side_effect is not None:
        fetch_kwargs["side_effect"] = fetch_side_effect
    else:
        fetch_kwargs["return_value"] = page
    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_set_org_statement_timeout", new_callable=AsyncMock),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
        patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
        patch.object(ch, "_fetch_reconcile_org_rows", **fetch_kwargs) as fetch,
        patch.object(ch, "_reconcile_one_row", new_callable=AsyncMock, side_effect=row_side_effect),
    ):
        outcome = await ch._attempt_reconcile_org(
            ctx=ctx,
            org_id=ORG,
            enqueue_failed_redispatched=0,
            row_budget=row_budget,
            stage=None,
            org_slice_seconds=org_slice_seconds,
        )
    return fetch, outcome


class TestReconcileOrgCursorWiring:
    async def test_persisted_cursor_loaded_and_next_written_after_commit(self) -> None:
        events: list[str] = []
        redis = _RecordingRedis(events)
        ctx = _reconcile_context(redis, _RecordingSession(events))
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        next_cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 2, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        events.clear()
        page = _ReconcileRowPage(rows=[], next_cursor=next_cursor, capped=True)
        fetch, outcome = await _attempt_org(redis, ctx, page=page)
        assert outcome == 0
        assert fetch.await_args.args[6] == persisted
        assert await ch._read_reconcile_row_cursor(redis, ORG) == next_cursor
        assert ctx.summary.get("rows_deferred", 0) == 1
        assert events.index("cursor_read") < events.index("commit")
        assert events.index("commit") < events.index("cursor_write")

    async def test_reached_end_clears_the_persisted_cursor(self) -> None:
        events: list[str] = []
        redis = _RecordingRedis(events)
        ctx = _reconcile_context(redis, _RecordingSession(events))
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        await _attempt_org(redis, ctx, page=page)
        assert await ch._read_reconcile_row_cursor(redis, ORG) is None

    async def test_cursor_read_failure_starts_from_the_beginning(self) -> None:
        events: list[str] = []

        class _FailGetRedis(_RecordingRedis):
            async def get(self, key: str) -> str:
                raise RuntimeError("redis down")

        redis = _FailGetRedis(events)
        ctx = _reconcile_context(redis, _RecordingSession(events))
        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        fetch, outcome = await _attempt_org(redis, ctx, page=page)
        assert outcome == 0
        assert fetch.await_args.args[6] is None

    async def test_cursor_unchanged_when_fetch_read_fails(self) -> None:
        events: list[str] = []
        redis = _RecordingRedis(events)
        session = _RecordingSession(events)
        ctx = _reconcile_context(redis, session)
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        events.clear()
        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        fetch, outcome = await _attempt_org(redis, ctx, page=page, fetch_side_effect=RuntimeError("db read failed"))
        assert outcome == 0
        assert fetch.await_args.args[6] == persisted
        assert session.rolled_back is True
        assert await ch._read_reconcile_row_cursor(redis, ORG) == persisted
        assert "cursor_write" not in events

    async def test_cursor_unchanged_when_row_loop_raises(self) -> None:
        events: list[str] = []
        redis = _RecordingRedis(events)
        session = _RecordingSession(events)
        ctx = _reconcile_context(redis, session)
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        events.clear()
        page = _ReconcileRowPage(rows=[_row_for_loop()], next_cursor=None, capped=False)
        with pytest.raises(RuntimeError, match="row boom"):
            await _attempt_org(redis, ctx, page=page, row_side_effect=RuntimeError("row boom"))
        assert "commit" not in events
        assert await ch._read_reconcile_row_cursor(redis, ORG) == persisted
        assert "cursor_write" not in events

    async def test_cursor_write_waits_outside_the_org_slice(self) -> None:
        events: list[str] = []
        redis = _GatedWriteRedis(events)
        ctx = _reconcile_context(redis, _RecordingSession(events))
        next_cursor = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 2, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[], next_cursor=next_cursor, capped=True)
        task = asyncio.create_task(_attempt_org(redis, ctx, page=page, org_slice_seconds=0.2))
        await asyncio.wait_for(redis.write_started.wait(), timeout=5)
        await asyncio.sleep(0.8)
        assert not task.done()
        redis.release_write.set()
        _fetch, outcome = await asyncio.wait_for(task, timeout=5)
        assert outcome == 0
        assert ctx.summary.get("org_timeouts", 0) == 0
        assert await ch._read_reconcile_row_cursor(redis, ORG) == next_cursor
        assert events.index("commit") < events.index("cursor_write")

    async def test_unbudgeted_attempt_never_touches_cursor_storage(self) -> None:
        events: list[str] = []
        redis = _RecordingRedis(events)
        ctx = _reconcile_context(redis, _RecordingSession(events))
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        events.clear()
        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        fetch, outcome = await _attempt_org(redis, ctx, page=page, row_budget=None)
        assert outcome == 0
        assert fetch.await_args.args[6] is None
        assert "cursor_read" not in events
        assert "cursor_write" not in events
        assert ch._reconcile_row_cursor_key(ORG) in redis.store
        assert await ch._read_reconcile_row_cursor(redis, ORG) == persisted

    async def test_unbudgeted_org_pass_never_touches_cursor_storage(self) -> None:
        events: list[str] = []

        class _NoCursorRedis(_FakeRedis):
            async def get(self, key: str) -> str | None:
                raise AssertionError("unbudgeted pass must not read a cursor")

            async def set(self, key: str, value: str, ex: int | None = None) -> None:
                raise AssertionError("unbudgeted pass must not write a cursor")

            async def delete(self, key: str) -> None:
                raise AssertionError("unbudgeted pass must not delete a cursor")

        fetch_mock = AsyncMock(return_value=_ReconcileRowPage(rows=[], next_cursor=None, capped=False))
        with (
            patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
            patch.object(ch, "_set_org_statement_timeout", new_callable=AsyncMock),
            patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
            patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
            patch.object(ch, "_fetch_reconcile_org_rows", fetch_mock),
        ):
            await ch._reconcile_org(
                factory=MagicMock(return_value=_RecordingSession(events)),
                q=MagicMock(),
                redis_client=_NoCursorRedis(),
                org_id=ORG,
                re_dispatch_predicate=ch.text("1 = 1"),
                tuning=_tuning(),
                enqueue_failed_redispatched=0,
                summary=ch._dispatcher_summary(),
                terminalized_run_ids=[],
                limits=ch._ReconcileOrgLimits(row_budget=None),
            )
        assert fetch_mock.await_args.args[6] is None

    async def test_unbudgeted_org_pass_ignores_a_supplied_cursor_state(self) -> None:
        events: list[str] = []
        persisted = _ReconcileRowCursor(queue_priority=5, created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        state = ch._ReconcileCursorState(prior=persisted)
        fetch_mock = AsyncMock(return_value=_ReconcileRowPage(rows=[], next_cursor=None, capped=False))
        redis = _RecordingRedis(events)
        with (
            patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
            patch.object(ch, "_set_org_statement_timeout", new_callable=AsyncMock),
            patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
            patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
            patch.object(ch, "_fetch_reconcile_org_rows", fetch_mock),
        ):
            await ch._reconcile_org(
                factory=MagicMock(return_value=_RecordingSession(events)),
                q=MagicMock(),
                redis_client=redis,
                org_id=ORG,
                re_dispatch_predicate=ch.text("1 = 1"),
                tuning=_tuning(),
                enqueue_failed_redispatched=0,
                summary=ch._dispatcher_summary(),
                terminalized_run_ids=[],
                limits=ch._ReconcileOrgLimits(row_budget=None, cursor_state=state),
            )
        assert fetch_mock.await_args.args[6] is None
        assert state.committed is False
        assert state.next_cursor is None
        assert "cursor_read" not in events
        assert "cursor_write" not in events
