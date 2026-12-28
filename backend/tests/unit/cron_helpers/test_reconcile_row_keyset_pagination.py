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
        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, cursor)
        assert await ch._read_reconcile_row_cursor(redis, ORG) == cursor
        assert ch._reconcile_row_cursor_key(ORG) in redis.store

    async def test_writing_none_deletes_the_cursor(self) -> None:
        redis = _FakeRedis()
        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, cursor)
        await ch._write_reconcile_row_cursor(redis, ORG, None)
        assert ch._reconcile_row_cursor_key(ORG) not in redis.store

    async def test_read_decodes_bytes(self) -> None:
        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        payload = json.dumps({"created_at": cursor.created_at.isoformat(), "id": str(cursor.run_id)}).encode()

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
            json.dumps({"id": "00000000-0000-0000-0000-000000000001"}),
            json.dumps(["a"]),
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

        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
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

        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        with pytest.raises(asyncio.CancelledError):
            await ch._write_reconcile_row_cursor(_CancellingRedis(), ORG, cursor)
        with pytest.raises(asyncio.CancelledError):
            await ch._write_reconcile_row_cursor(_CancellingRedis(), ORG, None)


def _page_row(index: int, *, admitted: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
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
        assert page.next_cursor == _ReconcileRowCursor(created_at=rows[2].created_at, run_id=rows[2].id)

    def test_capped_with_zero_budget_has_no_cursor(self) -> None:
        rows = [_page_row(0)]
        page = ch._reconcile_row_page(rows, 0)
        assert page.capped is True
        assert page.next_cursor is None
        assert not page.rows


class TestReconcileCommittedCursor:
    def test_uncapped_page_clears_the_cursor(self) -> None:
        prior = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=None, capped=False)
        assert ch._reconcile_committed_cursor(page, 1, prior) is None

    def test_fully_processed_capped_page_uses_page_tail(self) -> None:
        tail = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 1, None) == tail

    def test_empty_capped_page_uses_page_tail(self) -> None:
        tail = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 0, None) == tail

    def test_none_processed_keeps_the_prior_cursor(self) -> None:
        prior = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        tail = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=[_page_row(0)], next_cursor=tail, capped=True)
        assert ch._reconcile_committed_cursor(page, 0, prior) == prior

    def test_partial_processing_cursors_at_the_last_processed_row(self) -> None:
        rows = [_page_row(0), _page_row(1), _page_row(2)]
        tail = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        page = _ReconcileRowPage(rows=rows, next_cursor=tail, capped=True)
        expected = _ReconcileRowCursor(created_at=rows[1].created_at, run_id=rows[1].id)
        assert ch._reconcile_committed_cursor(page, 2, None) == expected


class TestReconcileRowCandidatePageQuery:
    @pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
    def test_candidate_page_orders_and_limits_in_both_dialects(self, dialect: Any) -> None:
        page = ch._reconcile_row_candidate_page(ORG, 5, None)
        compiled = str(page.compile(dialect=dialect))
        assert "ORDER BY runs.created_at, runs.id" in compiled
        assert "LIMIT" in compiled
        assert "runs.organisation_id" in compiled
        assert "runs.status IN" in compiled

    def test_candidate_page_applies_keyset_after_cursor(self) -> None:
        cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        compiled = str(ch._reconcile_row_candidate_page(ORG, 5, cursor).compile(dialect=postgresql.dialect()))
        assert "runs.created_at >" in compiled
        assert "runs.created_at =" in compiled
        assert "runs.id >" in compiled

    def test_candidate_page_without_cursor_has_no_keyset_clause(self) -> None:
        compiled = str(ch._reconcile_row_candidate_page(ORG, 5, None).compile(dialect=postgresql.dialect()))
        assert "runs.created_at >" not in compiled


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
        assert "ORDER BY reconcile_candidate_page.candidate_created_at" in compiled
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


class _OrgSessionDouble:
    def __init__(self) -> None:
        self.rolled_back = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> Self:
        return self

    async def rollback(self) -> None:
        self.rolled_back = True


async def _run_org_with_fetch(
    redis: Any,
    page: _ReconcileRowPage,
    *,
    row_budget: int | None,
) -> tuple[AsyncMock, dict[str, Any]]:
    summary = ch._dispatcher_summary()
    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_set_org_statement_timeout", new_callable=AsyncMock),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
        patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
        patch.object(ch, "_fetch_reconcile_org_rows", new_callable=AsyncMock, return_value=page) as fetch,
    ):
        await ch._reconcile_org(
            factory=MagicMock(return_value=_OrgSessionDouble()),
            q=MagicMock(),
            redis_client=redis,
            org_id=ORG,
            re_dispatch_predicate=ch.text("1 = 1"),
            tuning=_tuning(),
            enqueue_failed_redispatched=0,
            summary=summary,
            terminalized_run_ids=[],
            limits=ch._ReconcileOrgLimits(row_budget=row_budget),
        )
    return fetch, summary


class TestReconcileOrgCursorWiring:
    async def test_org_pass_reads_persisted_cursor_and_writes_next_after_commit(self) -> None:
        redis = _FakeRedis()
        persisted = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        next_cursor = _ReconcileRowCursor(created_at=datetime(2026, 1, 2, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        page = _ReconcileRowPage(rows=[], next_cursor=next_cursor, capped=True)
        fetch, summary = await _run_org_with_fetch(redis, page, row_budget=5)
        assert fetch.await_args.args[6] == persisted
        assert await ch._read_reconcile_row_cursor(redis, ORG) == next_cursor
        assert summary.get("rows_deferred", 0) == 1

    async def test_reached_end_clears_the_persisted_cursor(self) -> None:
        redis = _FakeRedis()
        persisted = _ReconcileRowCursor(created_at=datetime(2026, 1, 1, tzinfo=UTC), run_id=uuid.uuid4())
        await ch._write_reconcile_row_cursor(redis, ORG, persisted)
        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        await _run_org_with_fetch(redis, page, row_budget=5)
        assert await ch._read_reconcile_row_cursor(redis, ORG) is None

    async def test_cursor_read_failure_starts_from_the_beginning(self) -> None:
        class _FailGetRedis(_FakeRedis):
            async def get(self, key: str) -> str:
                raise RuntimeError("redis down")

        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        fetch, _summary = await _run_org_with_fetch(_FailGetRedis(), page, row_budget=5)
        assert fetch.await_args.args[6] is None

    async def test_unbudgeted_org_pass_never_touches_cursor_storage(self) -> None:
        class _NoCursorRedis(_FakeRedis):
            async def get(self, key: str) -> str | None:
                raise AssertionError("unbudgeted pass must not read a cursor")

            async def set(self, key: str, value: str, ex: int | None = None) -> None:
                raise AssertionError("unbudgeted pass must not write a cursor")

            async def delete(self, key: str) -> None:
                raise AssertionError("unbudgeted pass must not delete a cursor")

        page = _ReconcileRowPage(rows=[], next_cursor=None, capped=False)
        fetch, _summary = await _run_org_with_fetch(_NoCursorRedis(), page, row_budget=None)
        assert fetch.await_args.args[6] is None
