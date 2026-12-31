from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import Select

from farna.core import cron_helpers as ch
from farna.core.dispatch_phases import PHASE_FIRST_NODE_DISPATCHED
from farna.db.models.pipeline import Pipeline

ORG = uuid.uuid4()


def _pending_row(
    pipeline_id: uuid.UUID,
    *,
    pipeline_max_concurrent_runs: int | None = 5,
    include_snapshot: bool = True,
) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "queue_priority": 5,
        "pipeline_id": pipeline_id,
        "pipeline_row_id": pipeline_id,
        "status": "pending",
        "dispatched_at": None,
        "heartbeat_at": datetime.now(UTC),
        "node_token_usage": {},
        "outputs_absent": False,
        "checkpoints_absent": False,
        "started_at": datetime.now(UTC),
        "claim_count": 0,
        "execution_attempt_count": 0,
        "node_attempt_count": 0,
        "dispatcher": None,
        "dispatch_phase": None,
        "dispatch_phase_entered_at": None,
        "guardrail_override_resume_pending": None,
        "langgraph_thread_id": None,
        "sandbox_dispatch_state": None,
        "enqueue_failed_at": None,
        "admission_deferred_at": None,
        "retry_policy": None,
    }
    if include_snapshot:
        fields["pipeline_max_concurrent_runs"] = pipeline_max_concurrent_runs
    return SimpleNamespace(**fields)


def _candidate_row(pipeline_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        status="pending",
        dispatched_at=None,
        admission_deferred_at=None,
    )


class _ReconcileSession:
    def __init__(self, rows: list[Any], *, marker_rowcount: int = 1, status_value: str = "pending") -> None:
        self._rows = rows
        self._marker_rowcount = marker_rowcount
        self._status_value = status_value
        self.executed: list[Any] = []
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        self._bind = bind

    def get_bind(self) -> MagicMock:
        return self._bind

    def in_transaction(self) -> bool:
        return True

    def begin(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> MagicMock:
        rendered = str(stmt)
        if "set_config" in rendered:
            return MagicMock()
        self.executed.append(stmt)
        result = MagicMock()
        if "outputs_absent" in rendered:
            result.all.return_value = list(self._rows)
            return result
        if "SELECT status FROM runs" in rendered:
            result.scalar_one_or_none.return_value = self._status_value
            return result
        if rendered.lstrip().upper().startswith("UPDATE"):
            result.rowcount = self._marker_rowcount
            return result
        if isinstance(stmt, Select) and stmt.column_descriptions:
            entity = stmt.column_descriptions[0]["entity"]
            if entity is Pipeline:
                result.scalar_one_or_none.return_value = SimpleNamespace(max_concurrent_runs=5)
                return result
        if "count(" in rendered.lower():
            result.scalar_one_or_none.return_value = 0
            result.all.return_value = []
            return result
        result.all.return_value = []
        result.scalar_one_or_none.return_value = None
        return result


def _tuning() -> ch.ReconcileTuning:
    return ch.ReconcileTuning(
        nodeless_window=20,
        max_age_minutes=60,
        claim_cap=3,
        stale_window=600,
        capacity_redispatch_seconds=120,
        hitl_review_cancel_grace_seconds=3600,
    )


async def test_reconcile_org_batches_capacity_and_removes_duplicate_job_read() -> None:
    pipeline_ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    dispatched_row = _pending_row(pipeline_ids[0])
    dispatched_row.dispatched_at = datetime.now(UTC)
    rows = [
        _pending_row(pipeline_ids[0]),
        _pending_row(pipeline_ids[0]),
        _pending_row(pipeline_ids[1]),
        _pending_row(pipeline_ids[2]),
        dispatched_row,
    ]
    session = _ReconcileSession(rows)
    q = MagicMock()
    q.name = "runs"
    q.job = AsyncMock(return_value=None)
    summary = ch._dispatcher_summary()
    reenqueue = AsyncMock(return_value=("enqueued", "new-job"))

    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
        patch.object(ch, "_re_enqueue_run", reenqueue),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
    ):
        await ch._reconcile_org(
            factory=MagicMock(return_value=session),
            q=q,
            redis_client=MagicMock(),
            org_id=ORG,
            re_dispatch_predicate=ch.text("1 = 1"),
            tuning=_tuning(),
            enqueue_failed_redispatched=0,
            summary=summary,
            terminalized_run_ids=[],
            limits=ch._ReconcileOrgLimits(),
        )

    assert summary["scanned"] == 5
    assert summary["repaired"] == 5
    assert reenqueue.await_count == 5
    assert q.job.await_count == 5
    pipeline_selects = []
    capacity_count_statements = []
    for stmt in session.executed:
        if isinstance(stmt, Select) and stmt.column_descriptions:
            entity = stmt.column_descriptions[0]["entity"]
            if entity is Pipeline:
                pipeline_selects.append(stmt)
        rendered = str(stmt).lower()
        if "count(" in rendered and "from runs" in rendered:
            capacity_count_statements.append(stmt)
    assert not pipeline_selects
    assert len(capacity_count_statements) == 1


async def test_scan_select_carries_pipeline_max_concurrent_runs_snapshot() -> None:
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = []
    session.execute = AsyncMock(return_value=result)

    await ch._fetch_reconcile_org_rows(
        session,
        ORG,
        ch.text("1 = 1"),
        _tuning(),
        None,
        lambda _detail: None,
    )

    statement = session.execute.await_args.args[0]
    assert "pipeline_max_concurrent_runs" in statement.selected_columns


async def test_count_active_runs_by_pipeline_empty_input_skips_query() -> None:
    from farna.db.crud.run import count_active_runs_by_pipeline

    session = MagicMock()
    session.execute = AsyncMock()

    counts = await count_active_runs_by_pipeline(session, [])

    assert not counts
    session.execute.assert_not_awaited()


async def test_count_active_runs_by_pipeline_groups_by_pipeline_with_capacity_scope() -> None:
    from farna.db.crud.run import count_active_runs_by_pipeline
    from farna.lifecycle import PIPELINE_CAPACITY_STATUSES

    pipeline_id = uuid.uuid4()
    second_pipeline = uuid.uuid4()
    result = MagicMock()
    result.all.return_value = [(pipeline_id, 2)]
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)

    counts = await count_active_runs_by_pipeline(session, [pipeline_id, second_pipeline, pipeline_id])

    assert counts == {pipeline_id: 2}
    statement = session.execute.await_args.args[0]
    bound = statement.compile().params
    status_values = next(value for key, value in bound.items() if key.startswith("status_") and isinstance(value, (list, tuple, set, frozenset)))
    pipeline_values = next(value for key, value in bound.items() if key.startswith("pipeline_id_") and isinstance(value, (list, tuple, set, frozenset)))
    assert set(status_values) == set(PIPELINE_CAPACITY_STATUSES)
    assert set(pipeline_values) == {pipeline_id, second_pipeline}
    rendered = str(statement)
    assert "GROUP BY runs.pipeline_id" in rendered
    assert "runs.cancellation_requested IS false" in rendered


async def test_reconcile_capacity_cache_single_pipeline_counts_once_and_caches() -> None:
    pipeline_id = uuid.uuid4()
    other_pipeline_id = uuid.uuid4()
    session = MagicMock()
    rows = [
        _candidate_row(pipeline_id),
        SimpleNamespace(status="running", pipeline_id=other_pipeline_id),
    ]
    cache = ch._ReconcileCapacityCache(session, rows)

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=2) as count:
        first = await cache.active_for(pipeline_id)
        second = await cache.active_for(pipeline_id)
        absent = await cache.active_for(other_pipeline_id)

    assert first == 2
    assert second == 2
    assert absent == 0
    count.assert_awaited_once_with(session, pipeline_id, include_pending=False)


async def test_reconcile_capacity_cache_empty_candidate_set_skips_query() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    cache = ch._ReconcileCapacityCache(session, [SimpleNamespace(status="running")])

    active = await cache.active_for(uuid.uuid4())

    assert active == 0
    session.execute.assert_not_awaited()


async def test_reconcile_capacity_cache_multiple_pipelines_batches_once() -> None:
    first_pipeline = uuid.uuid4()
    second_pipeline = uuid.uuid4()
    session = MagicMock()
    rows = [
        _candidate_row(first_pipeline),
        _candidate_row(second_pipeline),
        _candidate_row(first_pipeline),
    ]
    cache = ch._ReconcileCapacityCache(session, rows)
    batch_counts = {first_pipeline: 3, second_pipeline: 1}

    with patch("farna.db.crud.run.count_active_runs_by_pipeline", new_callable=AsyncMock, return_value=batch_counts) as batch:
        first = await cache.active_for(first_pipeline)
        second = await cache.active_for(second_pipeline)

    assert first == 3
    assert second == 1
    batch.assert_awaited_once_with(session, tuple(sorted({first_pipeline, second_pipeline})))


async def test_reconcile_capacity_cache_invalidates_mutated_pipeline() -> None:
    pipeline_id = uuid.uuid4()
    session = MagicMock()
    cache = ch._ReconcileCapacityCache(session, [_candidate_row(pipeline_id)])
    cache.invalidate(pipeline_id)

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, side_effect=[1, 0]) as count:
        before = await cache.active_for(pipeline_id)
        unchanged = await cache.active_for(pipeline_id)
        cache.invalidate(pipeline_id)
        after = await cache.active_for(pipeline_id)

    assert before == 1
    assert unchanged == 1
    assert after == 0
    assert count.await_count == 2


def _terminalizing_node_started_row(pipeline_id: uuid.UUID) -> SimpleNamespace:
    now = datetime.now(UTC)
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    row.status = "running"
    row.dispatcher = "saq"
    row.dispatch_phase = PHASE_FIRST_NODE_DISPATCHED
    row.heartbeat_at = now - timedelta(minutes=30)
    row.dispatch_phase_entered_at = now - timedelta(hours=3)
    row.node_token_usage = None
    row.outputs_absent = True
    row.checkpoints_absent = True
    row.guardrail_override_resume_pending = False
    return row


async def test_reconcile_capacity_cache_refreshes_after_same_pipeline_terminalization() -> None:
    pipeline_id = uuid.uuid4()
    first = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    terminalizing = _terminalizing_node_started_row(pipeline_id)
    third = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    session = _ReconcileSession([first, terminalizing, third])
    q = MagicMock()
    q.name = "runs"
    q.job = AsyncMock(return_value=None)
    summary = ch._dispatcher_summary()
    terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []
    reenqueue = AsyncMock(return_value=("enqueued", "new-job"))

    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
        patch.object(ch, "_re_enqueue_run", reenqueue),
        patch.object(ch, "_fail_node_deadline_run", new_callable=AsyncMock, return_value=True),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
        patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, side_effect=[1, 1, 0]) as per_pipeline,
        patch("farna.db.crud.run.count_active_runs_by_pipeline", new_callable=AsyncMock) as batched,
    ):
        await ch._reconcile_org(
            factory=MagicMock(return_value=session),
            q=q,
            redis_client=MagicMock(),
            org_id=ORG,
            re_dispatch_predicate=ch.text("1 = 1"),
            tuning=_tuning(),
            enqueue_failed_redispatched=0,
            summary=summary,
            terminalized_run_ids=terminalized,
            limits=ch._ReconcileOrgLimits(),
        )

    assert summary["capacity_deferred"] == 1
    assert summary["repaired"] == 1
    assert terminalized == [(terminalizing.id, ORG)]
    assert reenqueue.await_count == 1
    assert per_pipeline.await_count == 3
    batched.assert_not_awaited()


async def test_capacity_defer_missing_snapshot_value_treats_pipeline_as_absent() -> None:
    row = _pending_row(uuid.uuid4(), pipeline_max_concurrent_runs=None)
    session = MagicMock()
    session.execute = AsyncMock()

    outcome = await ch._capacity_defer_pending_run(session, row, {"capacity_deferred": 0, "skipped": 0})

    assert outcome == "continue"
    session.execute.assert_not_awaited()


async def test_capacity_defer_snapshot_at_capacity_marks_run_without_pipeline_select() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=2)
    session = MagicMock()
    update_result = MagicMock()
    update_result.rowcount = 1
    session.execute = AsyncMock(return_value=update_result)
    cache = MagicMock()
    cache.active_for = AsyncMock(return_value=2)
    summary: dict[str, Any] = {"capacity_deferred": 0, "skipped": 0}

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=2) as per_row_count:
        outcome = await ch._capacity_defer_pending_run(session, row, summary, capacity_cache=cache)

    assert outcome == "deferred"
    assert summary["capacity_deferred"] == 1
    cache.active_for.assert_awaited_once_with(pipeline_id)
    per_row_count.assert_awaited_once_with(session, pipeline_id, include_pending=False, exclude_run_id=row.id)
    statement = session.execute.await_args.args[0]
    rendered = str(statement)
    assert "UPDATE runs SET error_code" in rendered
    assert "status = 'pending'" in rendered
    assert "dispatched_at IS NULL" in rendered
    assert "admission_deferred_at IS NULL" in rendered
    assert "error_code IS DISTINCT FROM" in rendered
    assert statement.compile().params["rid"] == row.id


async def test_capacity_defer_cached_row_that_became_running_is_not_self_counted() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    session = MagicMock()
    session.execute = AsyncMock()
    cache = MagicMock()
    cache.active_for = AsyncMock(return_value=1)
    summary: dict[str, Any] = {"capacity_deferred": 0, "skipped": 0}

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=0) as per_row_count:
        outcome = await ch._capacity_defer_pending_run(session, row, summary, capacity_cache=cache)

    assert outcome == "continue"
    assert summary["capacity_deferred"] == 0
    per_row_count.assert_awaited_once_with(session, pipeline_id, include_pending=False, exclude_run_id=row.id)
    session.execute.assert_not_awaited()


async def test_capacity_defer_guarded_update_reports_no_deferral_when_row_left_pending() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    update_result = MagicMock()
    update_result.rowcount = 0
    status_result = MagicMock()
    status_result.scalar_one_or_none.return_value = None
    session = MagicMock()
    session.execute = AsyncMock(side_effect=[update_result, status_result])
    cache = MagicMock()
    cache.active_for = AsyncMock(return_value=1)
    summary: dict[str, Any] = {"capacity_deferred": 0, "skipped": 0}

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=1):
        outcome = await ch._capacity_defer_pending_run(session, row, summary, capacity_cache=cache)

    assert outcome == "skipped"
    assert summary["capacity_deferred"] == 0
    assert summary["skipped"] == 1
    assert session.execute.await_count == 2
    status_statement = session.execute.await_args_list[1].args[0]
    status_rendered = str(status_statement)
    assert "SELECT status FROM runs" in status_rendered
    assert "status = 'pending'" in status_rendered
    assert "dispatched_at IS NULL" in status_rendered
    assert "admission_deferred_at IS NULL" in status_rendered
    assert status_statement.compile().params["rid"] == row.id


async def test_capacity_defer_guarded_update_keeps_already_marked_pending_idempotent() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    update_result = MagicMock()
    update_result.rowcount = 0
    status_result = MagicMock()
    status_result.scalar_one_or_none.return_value = "pending"
    session = MagicMock()
    session.execute = AsyncMock(side_effect=[update_result, status_result])
    cache = MagicMock()
    cache.active_for = AsyncMock(return_value=1)
    summary: dict[str, Any] = {"capacity_deferred": 0, "skipped": 0}

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=1):
        outcome = await ch._capacity_defer_pending_run(session, row, summary, capacity_cache=cache)

    assert outcome == "deferred"
    assert summary["capacity_deferred"] == 1
    assert summary["skipped"] == 0
    assert session.execute.await_count == 2


async def test_reconcile_pass_skips_pending_snapshot_row_that_left_pending() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, pipeline_max_concurrent_runs=1)
    session = _ReconcileSession([row], marker_rowcount=0, status_value=None)
    q = MagicMock()
    q.name = "runs"
    q.job = AsyncMock(return_value=None)
    summary = ch._dispatcher_summary()
    reenqueue = AsyncMock(return_value=("enqueued", "new-job"))

    with (
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_BATCH_TERMINALIZER_SPECS", ()),
        patch.object(ch, "_re_enqueue_run", reenqueue),
        patch("farna.db.crud.row_lock.set_mutation_row_lock_timeout", new_callable=AsyncMock),
        patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=1),
    ):
        await ch._reconcile_org(
            factory=MagicMock(return_value=session),
            q=q,
            redis_client=MagicMock(),
            org_id=ORG,
            re_dispatch_predicate=ch.text("1 = 1"),
            tuning=_tuning(),
            enqueue_failed_redispatched=0,
            summary=summary,
            terminalized_run_ids=[],
            limits=ch._ReconcileOrgLimits(),
        )

    assert summary["capacity_deferred"] == 0
    assert summary["skipped"] == 1
    assert summary["repaired"] == 0
    reenqueue.assert_not_awaited()
    assert q.job.await_count == 1
    executed = [str(stmt) for stmt in session.executed]
    assert any("SET error_code = :code" in sql and "status = 'pending'" in sql and "dispatched_at IS NULL" in sql and "admission_deferred_at IS NULL" in sql for sql in executed)
    assert any("SELECT status FROM runs" in sql and "admission_deferred_at IS NULL" in sql for sql in executed)


async def test_capacity_defer_fallback_reads_pipeline_and_per_row_count() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, include_snapshot=False)
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = SimpleNamespace(max_concurrent_runs=1)
    session = MagicMock()
    session.execute = AsyncMock(side_effect=[pipeline_result, MagicMock()])
    summary: dict[str, Any] = {"capacity_deferred": 0, "skipped": 0}

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=1) as count:
        outcome = await ch._capacity_defer_pending_run(session, row, summary)

    assert outcome == "deferred"
    assert summary["capacity_deferred"] == 1
    pipeline_statement = session.execute.await_args_list[0].args[0]
    assert "FROM pipelines" in str(pipeline_statement)
    count.assert_awaited_once_with(session, pipeline_id, include_pending=False, exclude_run_id=row.id)


async def test_capacity_defer_missing_pipeline_allows_run() -> None:
    pipeline_id = uuid.uuid4()
    row = _pending_row(pipeline_id, include_snapshot=False)
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = None
    session = MagicMock()
    session.execute = AsyncMock(return_value=pipeline_result)

    with patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock) as count:
        outcome = await ch._capacity_defer_pending_run(session, row, {"capacity_deferred": 0, "skipped": 0})

    assert outcome == "continue"
    count.assert_not_awaited()
