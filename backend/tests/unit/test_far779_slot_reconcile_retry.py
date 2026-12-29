"""Unit tests for FAR-779: heartbeat-stale slot-reconcile auto-retry.

The 2026-09-12 incident: 3 consecutive Prompt-to-PR runs (22252, 22251, 22227)
failed with ``harness.dispatch_failed: Slot reconciliation: heartbeat stale past
threshold; pipeline slot force-released (FAR-604)``.  Runs dispatched ZERO nodes,
$0 spent — tasks never started and were silently lost.  Prior occurrence
2026-09-09 (run 21691).

Root cause: ``reconcile_pipeline_slots`` terminal-failed heartbeat-stale runs
with NO retry mechanism.  Under high concurrent dispatch volume, the SAQ
worker's event loop can be starved and the executor's heartbeat loop fails to
write ``heartbeat_at`` in time.  The sweep then permanently kills the run.

Fix (FAR-779):
  1. Auto-retry: reset heartbeat-stale runs to ``pending`` (clearing
     ``dispatched_at``/``dispatcher``/``heartbeat_at``) so
     ``dispatcher_reconcile`` re-dispatches them on their next 60s tick.
     Terminal-fail only when ``claim_count`` exceeds the retry budget
     (``HEARTBEAT_STALE_RETRY_BUDGET``).
  2. Backpressure: ``dispatch_run`` refuses new admissions when the
     pipeline's active slots are at >= 90%% saturation, preventing
     heartbeat-stale kills under slot exhaustion.

FAR-812 (2026-09-13): the retry budget lives in settings now
(``HEARTBEAT_STALE_RETRY_BUDGET``, default 3, was a hardcoded 1). A run that
goes heartbeat-stale on its second or third claim is still flaking on a
transient dispatch wobble (zero nodes executed, so nothing could double-
execute) — only a claim beyond the raised budget is genuinely stuck.

Mock/fake based — no Postgres, no Redis.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import farna.core.run_admission as ra
from farna.core.run_admission import reconcile_pipeline_slots
from farna.settings import get_settings

ORG_ID = uuid.UUID("18348064-eca3-4aa7-be96-8f6c9123efd0")
PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000006666")
RUN_ID = uuid.UUID("fb4b1368-68ca-4125-8091-ca8d7c25839e")


# ---------------------------------------------------------------------------
# Test doubles (mirrors test_run_admission.py patterns)
# ---------------------------------------------------------------------------


class _AsyncResult:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rowcount = len(rows or [])
        self._rows = rows or []

    def all(self) -> list[Any]:
        return self._rows


def _released_row(claim_count: int = 1, execution_attempt_count: int = 1, new_status: str = "failed") -> Any:
    return SimpleNamespace(
        id=RUN_ID,
        organisation_id=ORG_ID,
        pipeline_id=PIPELINE_ID,
        claim_count=claim_count,
        execution_attempt_count=execution_attempt_count,
        new_status=new_status,
        lost_detail="Worker lost: the worker executing this run was lost (heartbeat stale past 1800s; dispatcher=saq, saq_job_id=job-1).",
    )


class _RetryConn:
    """Connection double for the retry-aware sweep.

    Tracks every (sql, params) pair so tests can assert which UPDATE was
    emitted (retry-reset vs terminal-fail).
    """

    def __init__(
        self,
        statements: list[str],
        released: list[Any],
        orgs: list[uuid.UUID],
        params_seen: list[dict[str, object]],
    ) -> None:
        self._statements = statements
        self._released = released
        self._orgs = orgs
        self.params_seen = params_seen

    def get_bind(self) -> SimpleNamespace:
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def begin(self) -> Self:
        return self

    async def execute(self, stmt: object, params: dict[str, object] | None = None) -> _AsyncResult:
        self._statements.append(str(stmt))
        if params is not None:
            self.params_seen.append(dict(params))
        if "SELECT id FROM organisations" in str(stmt):
            return _AsyncResult(rows=[(org,) for org in self._orgs])
        if "status = 'running'" in str(stmt):
            return _AsyncResult(rows=list(self._released))
        return _AsyncResult()


class _RetryEngine:
    def __init__(
        self,
        statements: list[str],
        released: list[Any],
        orgs: list[uuid.UUID] | None = None,
    ) -> None:
        self._statements = statements
        self._released = released
        self._orgs = orgs or [ORG_ID]
        self.params_seen: list[dict[str, object]] = []

    def connect(self) -> _RetryConn:
        return _RetryConn(self._statements, self._released, self._orgs, self.params_seen)


# ---------------------------------------------------------------------------
# FAR-779: auto-retry on heartbeat-stale
# ---------------------------------------------------------------------------


class TestHeartbeatStaleRetry:
    """FAR-1626: the pipeline's lost-run policy decides reset vs terminal-fail.

    The sweep's UPDATE joins each run's pipeline and resets to ``pending`` only
    when ``lost_run_policy='requeue'`` and ``claim_count <=
    lost_run_requeue_limit`` (non-node-started); every other stale running row
    terminal-fails with the truthful ``harness.worker_lost`` code. The global
    ``HEARTBEAT_STALE_RETRY_BUDGET`` is retired.
    """

    def _settings(self, stale_seconds: int = 1800) -> Any:
        return SimpleNamespace(slot_reconcile_stale_seconds=stale_seconds)

    async def test_reset_row_is_classified_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements: list[str] = []
        engine = _RetryEngine(statements, [_released_row(new_status="pending")])
        monkeypatch.setattr(ra, "get_settings", lambda: self._settings())
        with patch.object(ra, "_advance_released_run", new_callable=AsyncMock):
            result = await reconcile_pipeline_slots(engine)  # type: ignore[arg-type]

        assert result["released"] == 0
        assert result["retried"] == 1
        release_stmts = [s for s in statements if "status = 'running'" in s and ":stale_seconds" in s]
        assert len(release_stmts) == 1
        assert "dispatched_at = NULL" in release_stmts[0]
        assert "dispatcher = NULL" in release_stmts[0]
        assert "heartbeat_at = NULL" in release_stmts[0]
        assert "error_code = 'harness.worker_lost'" in release_stmts[0]
        assert "lost_run_policy" in release_stmts[0]
        assert "lost_run_requeue_limit" in release_stmts[0]
        assert "claim_count" in release_stmts[0]

    async def test_failed_row_is_classified_released(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements: list[str] = []
        engine = _RetryEngine(statements, [_released_row(new_status="failed")])
        monkeypatch.setattr(ra, "get_settings", lambda: self._settings())
        with patch.object(ra, "_advance_released_run", new_callable=AsyncMock) as advance:
            result = await reconcile_pipeline_slots(engine)  # type: ignore[arg-type]

        assert result["released"] == 1
        assert result["retried"] == 0
        advance.assert_awaited_once()

    async def test_retry_does_not_advance_released_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements: list[str] = []
        engine = _RetryEngine(statements, [_released_row(new_status="pending")])
        monkeypatch.setattr(ra, "get_settings", lambda: self._settings())
        with patch.object(ra, "_advance_released_run", new_callable=AsyncMock) as advance:
            await reconcile_pipeline_slots(engine)  # type: ignore[arg-type]

        advance.assert_not_awaited()

    async def test_terminal_fail_advances_released_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements: list[str] = []
        engine = _RetryEngine(statements, [_released_row(new_status="failed")])
        monkeypatch.setattr(ra, "get_settings", lambda: self._settings())
        with patch.object(ra, "_advance_released_run", new_callable=AsyncMock) as advance:
            await reconcile_pipeline_slots(engine)  # type: ignore[arg-type]

        advance.assert_awaited_once()
        assert advance.await_args.args[1] == RUN_ID
        assert advance.await_args.args[2] == ORG_ID

    async def test_mixed_retried_and_released(self, monkeypatch: pytest.MonkeyPatch) -> None:
        statements: list[str] = []
        run_a = _released_row(new_status="pending")
        run_b = SimpleNamespace(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            pipeline_id=PIPELINE_ID,
            claim_count=2,
            new_status="failed",
            lost_detail="Worker lost: heartbeat stale.",
        )
        engine = _RetryEngine(statements, [run_a, run_b])
        monkeypatch.setattr(ra, "get_settings", lambda: self._settings())
        with patch.object(ra, "_advance_released_run", new_callable=AsyncMock) as advance:
            result = await reconcile_pipeline_slots(engine)  # type: ignore[arg-type]

        assert result["released"] == 1
        assert result["retried"] == 1
        advance.assert_awaited_once()
        assert advance.await_args.args[1] == run_b.id

    def test_global_heartbeat_budget_is_retired(self) -> None:
        assert not hasattr(get_settings(_fresh=True), "heartbeat_stale_retry_budget")

    def test_policy_defaults_to_fail(self) -> None:
        from farna.lost_run_policy import lost_run_should_requeue

        assert lost_run_should_requeue("fail", 5, 1) is False
        assert lost_run_should_requeue("requeue", 1, 1) is True
        assert lost_run_should_requeue("requeue", 1, 2) is False
        assert lost_run_should_requeue(None, None, 1) is False


# ---------------------------------------------------------------------------
# FAR-779: slot-saturation backpressure in dispatch_run
# ---------------------------------------------------------------------------


class TestSlotSaturationBackpressure:
    """dispatch_run refuses new admissions when the pipeline's active slots
    are at >= 90% saturation — prevents heartbeat-stale kills under
    slot exhaustion."""

    def _make_session(self, pipeline: Any) -> MagicMock:
        """Build a mock session that supports async with session.begin()."""

        class _CtxManager:
            def __init__(self, session: MagicMock) -> None:
                self._session = session

            async def __aenter__(self) -> MagicMock:
                return self._session

            async def __aexit__(self, *args: object) -> bool:
                return False

        session = MagicMock()
        session.begin = MagicMock(return_value=_CtxManager(session))
        session.close = AsyncMock()
        # FAR-1025: the capacity/saturation gates resolve the pipeline via
        # execute(select(Pipeline)...) rather than session.get(...).
        _pipeline_result = MagicMock()
        _pipeline_result.scalar_one_or_none.return_value = pipeline
        session.execute = AsyncMock(return_value=_pipeline_result)
        return session

    async def test_near_saturated_pipeline_defers_run(self) -> None:
        """Active >= 90% of max -> deferred."""
        from farna.core import dispatch

        pipeline = SimpleNamespace(max_concurrent_runs=10)
        run = SimpleNamespace(
            pipeline_id=PIPELINE_ID,
            status="pending",
            organisation_id=ORG_ID,
        )

        mock_settings = MagicMock(saq_runs_queue="runs")

        with (
            patch("farna.core.dispatch.get_settings", return_value=mock_settings),
            patch("farna.core.dispatch._open_session") as mock_open,
        ):
            mock_open.return_value = self._make_session(pipeline)

            with (
                patch("farna.db.crud.run.get_run", new_callable=AsyncMock, return_value=run),
                patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=9),
                patch("farna.db.crud.run.count_active_runs_for_org", new_callable=AsyncMock, return_value=0),
            ):
                outcome, _ = await dispatch.dispatch_run(str(uuid.uuid4()), str(ORG_ID), queue="runs")

        assert outcome == "deferred"

    async def test_just_below_saturation_admits_run(self) -> None:
        """Active = 80% of max -> admitted (below the 90% threshold)."""
        from farna.core import dispatch

        pipeline = SimpleNamespace(max_concurrent_runs=10)
        run = SimpleNamespace(
            pipeline_id=PIPELINE_ID,
            status="pending",
            organisation_id=ORG_ID,
        )

        mock_settings = MagicMock(saq_runs_queue="runs")

        with (
            patch("farna.core.dispatch.get_settings", return_value=mock_settings),
            patch("farna.core.dispatch._open_session") as mock_open,
        ):
            mock_open.return_value = self._make_session(pipeline)

            with (
                patch("farna.db.crud.run.get_run", new_callable=AsyncMock, return_value=run),
                patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=8),
                patch("farna.db.crud.run.count_active_runs_for_org", new_callable=AsyncMock, return_value=0),
                patch.object(
                    dispatch,
                    "_enqueue_with_retry",
                    new_callable=AsyncMock,
                    return_value=("enqueued", "job-1"),
                ),
                patch.object(dispatch, "_record_dispatched", new_callable=AsyncMock),
                patch.object(dispatch, "_record_saq_job_session", new_callable=AsyncMock),
            ):
                outcome, _ = await dispatch.dispatch_run(str(uuid.uuid4()), str(ORG_ID), queue="runs")

        assert outcome == "enqueued"

    async def test_unlimited_pipeline_bypasses_saturation_check(self) -> None:
        """max_concurrent_runs=0 (unlimited) -> no saturation check."""
        from farna.core import dispatch

        pipeline = SimpleNamespace(max_concurrent_runs=0)
        run = SimpleNamespace(
            pipeline_id=PIPELINE_ID,
            status="pending",
            organisation_id=ORG_ID,
        )

        mock_settings = MagicMock(saq_runs_queue="runs")

        with (
            patch("farna.core.dispatch.get_settings", return_value=mock_settings),
            patch("farna.core.dispatch._open_session") as mock_open,
        ):
            mock_open.return_value = self._make_session(pipeline)

            with (
                patch("farna.db.crud.run.get_run", new_callable=AsyncMock, return_value=run),
                patch("farna.db.crud.run.count_active_runs_for_pipeline", new_callable=AsyncMock, return_value=999),
                patch("farna.db.crud.run.count_active_runs_for_org", new_callable=AsyncMock, return_value=0),
                patch.object(
                    dispatch,
                    "_enqueue_with_retry",
                    new_callable=AsyncMock,
                    return_value=("enqueued", "job-1"),
                ),
                patch.object(dispatch, "_record_dispatched", new_callable=AsyncMock),
                patch.object(dispatch, "_record_saq_job_session", new_callable=AsyncMock),
            ):
                outcome, _ = await dispatch.dispatch_run(str(uuid.uuid4()), str(ORG_ID), queue="runs")

        assert outcome == "enqueued"
