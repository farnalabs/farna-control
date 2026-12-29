"""FAR-1626: per-pipeline lost-run policy vocabulary, validation and run history."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from farna.api.routes.pipelines import PipelineCreate, PipelineUpdate
from farna.lost_run_policy import (
    DEFAULT_LOST_RUN_POLICY,
    DEFAULT_LOST_RUN_REQUEUE_LIMIT,
    LOST_RUN_HISTORY_EVENT_TYPES,
    LOST_RUN_POLICY_FAIL,
    LOST_RUN_POLICY_REQUEUE,
    RUN_REQUEUED_EVENT,
    RUN_WORKER_LOST_EVENT,
    describe_lost_worker,
    lost_run_event_payload,
    lost_run_should_requeue,
    normalize_lost_run_policy,
    normalize_lost_run_requeue_limit,
    resolve_lost_run_policy,
    worker_lost_detail,
)


class TestNormalizeLostRunPolicy:
    def test_defaults_are_fail_and_one(self) -> None:
        assert DEFAULT_LOST_RUN_POLICY == "fail"
        assert DEFAULT_LOST_RUN_REQUEUE_LIMIT == 1

    @pytest.mark.parametrize("value", ["fail", "requeue"])
    def test_valid_values_pass_through(self, value: str) -> None:
        assert normalize_lost_run_policy(value) == value

    @pytest.mark.parametrize("value", ["", "FAIL", "retry", None, 1, ["fail"]])
    def test_invalid_values_raise(self, value: object) -> None:
        with pytest.raises(ValueError, match="lost_run_policy must be one of"):
            normalize_lost_run_policy(value)

    @pytest.mark.parametrize("value", [1, 2, 5])
    def test_valid_limits_pass_through(self, value: int) -> None:
        assert normalize_lost_run_requeue_limit(value) == value

    @pytest.mark.parametrize("value", [0, 6, -1, True, "2", 1.5, None])
    def test_invalid_limits_raise(self, value: object) -> None:
        with pytest.raises(ValueError, match="lost_run_requeue_limit"):
            normalize_lost_run_requeue_limit(value)


class TestResolveAndShouldRequeue:
    def test_malformed_policy_resolves_to_fail(self) -> None:
        assert resolve_lost_run_policy("bogus", 3) == ("fail", 3)

    def test_requeue_with_invalid_limit_resolves_to_fail(self) -> None:
        assert resolve_lost_run_policy("requeue", 9) == ("fail", 1)
        assert resolve_lost_run_policy("requeue", None) == ("fail", 1)

    def test_missing_limit_defaults_to_one_when_policy_fails(self) -> None:
        assert resolve_lost_run_policy("fail", None) == ("fail", 1)

    def test_fail_policy_never_requeues(self) -> None:
        assert lost_run_should_requeue("fail", 5, 1) is False

    def test_requeue_within_limit_is_allowed(self) -> None:
        assert lost_run_should_requeue("requeue", 1, 1) is True

    def test_requeue_past_limit_is_refused(self) -> None:
        assert lost_run_should_requeue("requeue", 1, 2) is False

    def test_missing_or_invalid_claim_count_is_refused(self) -> None:
        assert lost_run_should_requeue("requeue", 5, None) is False
        assert lost_run_should_requeue("requeue", 5, True) is False
        assert lost_run_should_requeue("requeue", 5, 0) is False

    def test_missing_policy_is_fail_closed(self) -> None:
        assert lost_run_should_requeue(None, 5, 1) is False


class TestDetailAndEvents:
    def test_describe_lost_worker_names_recorded_identity(self) -> None:
        assert describe_lost_worker("saq", "job-1") == "dispatcher=saq, saq_job_id=job-1"

    def test_describe_lost_worker_handles_missing_identity(self) -> None:
        assert describe_lost_worker(None, None) == "worker identity not recorded"

    def test_worker_lost_detail_names_cause_identity_and_action(self) -> None:
        detail = worker_lost_detail(
            cause="heartbeat stale past 1800s",
            dispatcher="saq",
            saq_job_id="job-1",
            policy="requeue",
            requeue_limit=2,
            claim_count=1,
            requeued=True,
        )
        assert "Worker lost: the worker executing this run was lost" in detail
        assert "heartbeat stale past 1800s" in detail
        assert "dispatcher=saq, saq_job_id=job-1" in detail
        assert "requeued for re-dispatch" in detail
        assert "lost_run_policy=requeue, lost_run_requeue_limit=2, claim_count=1" in detail

    def test_worker_lost_detail_terminal_action_and_unknown_count(self) -> None:
        detail = worker_lost_detail(
            cause="worker shut down",
            dispatcher=None,
            saq_job_id=None,
            policy="fail",
            requeue_limit=1,
            claim_count=True,
            requeued=False,
        )
        assert "terminal-failed without re-dispatch" in detail
        assert "claim_count=unknown" in detail

    def test_event_payload_for_requeue(self) -> None:
        run_id = uuid.uuid4()
        pipeline_id = uuid.uuid4()
        payload = lost_run_event_payload(
            run_id=run_id,
            pipeline_id=pipeline_id,
            policy="requeue",
            requeue_limit=2,
            claim_count=1,
            action="requeued",
            error_code="harness.worker_lost",
            error_detail="Worker lost",
            actor_source="dispatcher_reconcile",
        )
        assert payload["summary"] == "Run requeued after its worker was lost (lost_run_policy=requeue, claim_count=1)"
        assert payload["pipeline_run_id"] == str(run_id)
        assert payload["pipeline_id"] == str(pipeline_id)
        assert payload["lost_run_policy"] == "requeue"
        assert payload["lost_run_requeue_limit"] == 2
        assert payload["action"] == "requeued"

    def test_event_payload_without_policy_falls_back_to_generic_summary(self) -> None:
        payload = lost_run_event_payload(
            run_id=uuid.uuid4(),
            pipeline_id=None,
            policy=None,
            requeue_limit=None,
            claim_count=2,
            action="failed",
            error_code="harness.worker_lost",
            error_detail="Worker lost",
            actor_source="worker_handoff",
        )
        assert payload["summary"].startswith("Run failed after its worker was lost")
        assert "lost_run_policy" not in payload
        assert payload["pipeline_id"] is None

    def test_history_event_types_cover_worker_lost_and_requeued(self) -> None:
        assert RUN_WORKER_LOST_EVENT in LOST_RUN_HISTORY_EVENT_TYPES
        assert RUN_REQUEUED_EVENT in LOST_RUN_HISTORY_EVENT_TYPES


class TestPipelineApiValidation:
    def test_create_defaults_to_fail_and_one(self) -> None:
        body = PipelineCreate(name="p")
        assert body.lost_run_policy == LOST_RUN_POLICY_FAIL
        assert body.lost_run_requeue_limit == 1

    def test_create_accepts_requeue_policy(self) -> None:
        body = PipelineCreate(name="p", lost_run_policy=LOST_RUN_POLICY_REQUEUE, lost_run_requeue_limit=5)
        assert body.lost_run_policy == "requeue"
        assert body.lost_run_requeue_limit == 5

    def test_create_rejects_invalid_policy_and_limit(self) -> None:
        with pytest.raises(ValidationError):
            PipelineCreate(name="p", lost_run_policy="retry")
        with pytest.raises(ValidationError):
            PipelineCreate(name="p", lost_run_requeue_limit=6)

    def test_update_omitted_fields_stay_unset(self) -> None:
        body = PipelineUpdate.model_validate({"name": "renamed"})
        dumped = body.model_dump(exclude_unset=True)
        assert "lost_run_policy" not in dumped
        assert "lost_run_requeue_limit" not in dumped

    def test_update_accepts_valid_values(self) -> None:
        body = PipelineUpdate.model_validate({"lost_run_policy": "requeue", "lost_run_requeue_limit": 3})
        assert body.lost_run_policy == "requeue"
        assert body.lost_run_requeue_limit == 3

    def test_update_rejects_explicit_null(self) -> None:
        with pytest.raises(ValidationError, match="lost_run_policy cannot be set to null"):
            PipelineUpdate.model_validate({"lost_run_policy": None})
        with pytest.raises(ValidationError, match="lost_run_requeue_limit cannot be set to null"):
            PipelineUpdate.model_validate({"lost_run_requeue_limit": None})


class TestLostRunHistoryLoader:
    async def test_returns_events_oldest_first(self) -> None:
        import farna.api.routes.runs as runs_module

        run_id = uuid.uuid4()
        org_id = uuid.uuid4()
        event = SimpleNamespace(
            event_type=RUN_WORKER_LOST_EVENT,
            payload_json={"summary": "Run failed", "error_detail": "token ghp_abcdef123456", "action": "failed", "claim_count": 1},
            created_at=None,
        )
        result = MagicMock()
        result.scalars.return_value.all.return_value = [event]
        session = MagicMock()
        session.execute = AsyncMock(return_value=result)
        session.begin.return_value.__aenter__ = AsyncMock(return_value=session)
        session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        factory = MagicMock(return_value=session)

        with (
            patch.object(runs_module, "set_rls_org", new=AsyncMock()),
            patch.object(runs_module, "sanitize_error_text", return_value="token ••••••"),
        ):
            history = await runs_module._do_get_lost_run_history(
                factory,
                SimpleNamespace(organisation_id=org_id),
                run_id,
            )

        assert history is not None
        assert len(history) == 1
        assert history[0]["event_type"] == RUN_WORKER_LOST_EVENT
        assert history[0]["detail"] == "token ••••••"
        assert history[0]["created_at"] is None

    async def test_db_error_degrades_to_none(self) -> None:
        import farna.api.routes.runs as runs_module

        factory = MagicMock(side_effect=RuntimeError("db down"))
        assert await runs_module._do_get_lost_run_history(factory, SimpleNamespace(organisation_id=uuid.uuid4()), uuid.uuid4()) is None

    async def test_cancelled_error_propagates(self) -> None:
        import farna.api.routes.runs as runs_module

        factory = MagicMock(side_effect=__import__("asyncio").CancelledError())
        with pytest.raises(__import__("asyncio").CancelledError):
            await runs_module._do_get_lost_run_history(factory, SimpleNamespace(organisation_id=uuid.uuid4()), uuid.uuid4())


class _FakeSession:
    def __init__(self, row: object = None, *, fail: Exception | None = None) -> None:
        self._row = row
        self._fail = fail
        self.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: self._row))

    async def __aenter__(self) -> Self:
        if self._fail is not None:
            raise self._fail
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def begin(self) -> _FakeSession:
        return self


def _result_row(*, status: str = "failed", error_code: str | None = "harness.worker_lost") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        claim_count=2,
        error_code=error_code,
        error_detail="Worker lost",
        status=status,
    )


class TestLostTerminalAuditHelpers:
    async def test_cron_audit_records_worker_loss_and_skips_other_codes(self) -> None:
        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        run_loss = _result_row()
        other = _result_row(error_code="agent.failed")
        sessions = [_FakeSession(run_loss), _FakeSession(other), _FakeSession(None), _FakeSession(_result_row(status="running"))]
        factory = MagicMock(side_effect=sessions)
        append = AsyncMock(return_value=True)
        with (
            patch.object(ch, "_open_factory", return_value=factory),
            patch.object(ch, "_set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ch._record_lost_terminal_audits([(run_loss.id, uuid.uuid4()), (other.id, uuid.uuid4()), (uuid.uuid4(), uuid.uuid4()), (uuid.uuid4(), uuid.uuid4())])

        assert append.await_count == 1
        assert append.await_args.kwargs["event_type"] == RUN_WORKER_LOST_EVENT
        assert append.await_args.kwargs["resource_id"] == run_loss.id

    async def test_cron_audit_cancellation_propagates(self) -> None:
        import asyncio

        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        factory = MagicMock(side_effect=[_FakeSession(fail=asyncio.CancelledError())])
        with (
            patch.object(ch, "_open_factory", return_value=factory),
            patch.object(ch, "_set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await ch._record_lost_terminal_audits([(uuid.uuid4(), uuid.uuid4())])

    async def test_cron_audit_error_is_fail_open(self) -> None:
        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        factory = MagicMock(side_effect=[_FakeSession(fail=RuntimeError("boom"))])
        append = AsyncMock(return_value=True)
        with (
            patch.object(ch, "_open_factory", return_value=factory),
            patch.object(ch, "_set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ch._record_lost_terminal_audits([(uuid.uuid4(), uuid.uuid4())])

        assert append.await_count == 0

    async def test_sweep_audit_records_worker_loss(self) -> None:
        import farna.core.pipeline_execution as pe
        from farna.core.audit_logger import background as bg

        row = SimpleNamespace(id=uuid.uuid4(), pipeline_id=uuid.uuid4(), claim_count=1, error_code="harness.worker_lost", error_detail=None)
        factory = MagicMock(side_effect=[_FakeSession(row), _FakeSession(None)])
        append = AsyncMock(return_value=True)
        with (
            patch("sqlalchemy.ext.asyncio.async_sessionmaker", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await pe._record_swept_worker_lost_audits(object(), [(row.id, uuid.uuid4()), (uuid.uuid4(), uuid.uuid4())])

        assert append.await_count == 1
        assert append.await_args.kwargs["payload_json"]["error_detail"] == "Worker lost."

    async def test_sweep_audit_cancellation_propagates(self) -> None:
        import asyncio

        import farna.core.pipeline_execution as pe
        from farna.core.audit_logger import background as bg

        factory = MagicMock(side_effect=[_FakeSession(fail=asyncio.CancelledError())])
        with (
            patch("sqlalchemy.ext.asyncio.async_sessionmaker", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await pe._record_swept_worker_lost_audits(object(), [(uuid.uuid4(), uuid.uuid4())])

    async def test_handback_audit_returns_when_row_missing(self) -> None:
        import farna.core.worker_handoff as wh
        from farna.core.audit_logger import background as bg

        factory = MagicMock(return_value=_FakeSession(None))
        append = AsyncMock(return_value=True)
        with (
            patch("farna.core.pipeline_execution.engine_session_factory", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await wh._record_handback_lost_event(None, uuid.uuid4(), uuid.uuid4(), action="failed", error_detail="Worker lost")

        assert append.await_count == 0

    async def test_handback_audit_cancellation_propagates(self) -> None:
        import asyncio

        import farna.core.worker_handoff as wh

        factory = MagicMock(side_effect=[_FakeSession(fail=asyncio.CancelledError())])
        with (
            patch("farna.core.pipeline_execution.engine_session_factory", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await wh._record_handback_lost_event(None, uuid.uuid4(), uuid.uuid4(), action="failed", error_detail="Worker lost")


class TestLostPendingRetryBudgetGate:
    async def test_lost_pending_run_within_policy_skips_retry_policy_gate(self) -> None:
        from farna.core import cron_helpers as ch

        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            status="pending",
            error_code="harness.worker_lost",
            execution_attempt_count=9,
            retry_policy={"on": ["failure"], "max_retries": 0},
            lost_run_policy="requeue",
            lost_run_requeue_limit=3,
            claim_count=2,
            error_detail="Worker lost",
            dispatcher="saq",
            saq_job_id="job-1",
        )
        session = MagicMock()
        session.execute = AsyncMock()
        summary: dict[str, object] = {"skipped": 0}
        terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []

        result = await ch._reconcile_retry_budget_gate(
            session,
            uuid.uuid4(),
            row,
            "execute_run",
            summary,
            terminalized,
            0,
        )

        assert result is None
        session.execute.assert_not_awaited()
        assert "lost_run_policy_failed" not in summary

    async def test_lost_pending_run_at_policy_bound_terminal_fails_as_worker_lost(self) -> None:
        from farna.core import cron_helpers as ch

        org_id = uuid.uuid4()
        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            status="pending",
            error_code="harness.worker_lost",
            execution_attempt_count=9,
            retry_policy={"on": ["failure"], "max_retries": 5},
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
            claim_count=3,
            error_detail="Worker lost: executor gone.",
            dispatcher="saq",
            saq_job_id="job-1",
        )
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        summary: dict[str, object] = {"skipped": 0}
        terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []

        result = await ch._reconcile_retry_budget_gate(
            session,
            org_id,
            row,
            "execute_run",
            summary,
            terminalized,
            0,
        )

        assert result == 0
        assert summary["lost_run_policy_failed"] == 1
        assert terminalized == [(row.id, org_id)]
        params = session.execute.await_args.args[1]
        assert params["code"] == "harness.worker_lost"
        assert "lost-run requeue limit reached" in params["detail"]
        assert "lost_run_requeue_limit=2" in params["detail"]
        assert "claim_count=3" in params["detail"]
        assert "retry_budget_exhausted" not in params["detail"]

    async def test_capacity_marker_preserves_lost_run_marker(self) -> None:
        from farna.core import cron_helpers as ch

        row = SimpleNamespace(id=uuid.uuid4(), pipeline_id=uuid.uuid4(), pipeline_max_concurrent_runs=1)
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        cache = MagicMock()
        cache.active_for = AsyncMock(return_value=1)
        summary = {"capacity_deferred": 0, "skipped": 0}

        with patch("farna.db.crud.run.count_active_runs_for_pipeline", new=AsyncMock(return_value=2)):
            outcome = await ch._capacity_defer_pending_run(session, row, summary, capacity_cache=cache)

        assert outcome == "deferred"
        stmt = session.execute.await_args.args[0]
        sql = str(stmt)
        assert "CASE WHEN error_code = :lost_code THEN error_code ELSE :code END" in sql
        assert stmt.compile().params["lost_code"] == "harness.worker_lost"
        assert stmt.compile().params["code"] == "pipeline_capacity"


class TestResumeAndReapedAuditHelpers:
    async def test_resume_requeue_audit_records_worker_lost_and_requeued_events(self) -> None:
        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            claim_count=1,
            error_detail=None,
            dispatcher=None,
            saq_job_id=None,
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
        )
        append = AsyncMock(return_value=True)
        with (
            patch.object(ch, "_open_factory", return_value=MagicMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ch._record_lost_resume_requeued_audit(row, uuid.uuid4())

        event_types = [call.kwargs["event_type"] for call in append.await_args_list]
        assert event_types == [RUN_WORKER_LOST_EVENT, RUN_REQUEUED_EVENT]
        payload = append.await_args_list[0].kwargs["payload_json"]
        assert payload["lost_run_policy"] == "requeue"
        assert payload["lost_run_requeue_limit"] == 2
        assert payload["action"] == "requeued"

    async def test_resume_requeue_audit_is_fail_open(self) -> None:
        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        row = SimpleNamespace(id=uuid.uuid4(), pipeline_id=uuid.uuid4(), claim_count=1, lost_run_policy="requeue", lost_run_requeue_limit=1)
        append = AsyncMock(return_value=True)
        with (
            patch.object(ch, "_open_factory", side_effect=RuntimeError("boom")),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ch._record_lost_resume_requeued_audit(row, uuid.uuid4())

        assert append.await_count == 0

    async def test_resume_requeue_audit_propagates_cancellation(self) -> None:
        import asyncio

        import farna.core.cron_helpers as ch

        row = SimpleNamespace(id=uuid.uuid4(), pipeline_id=uuid.uuid4(), claim_count=1, lost_run_policy="requeue", lost_run_requeue_limit=1)
        with (
            patch.object(ch, "_open_factory", side_effect=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            await ch._record_lost_resume_requeued_audit(row, uuid.uuid4())

    async def test_lost_policy_failure_uses_worker_detail_when_row_has_no_error_detail(self) -> None:
        import farna.core.cron_helpers as ch

        row = SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            error_code="harness.worker_lost",
            error_detail="",
            lost_run_policy="requeue",
            lost_run_requeue_limit=1,
            claim_count=2,
            dispatcher="saq",
            saq_job_id="job-1",
        )
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))

        assert await ch._fail_lost_run_policy_bound_run(session, uuid.uuid4(), row) is True
        detail = session.execute.await_args.args[1]["detail"]
        assert "Worker lost: the worker executing this run was lost" in detail
        assert "lost_run_policy=requeue" in detail

    async def test_slot_audit_loads_policy_for_reaped_rows_without_policy_attributes(self) -> None:
        import farna.core.run_admission as ra
        from farna.core.audit_logger import background as bg

        org_id = uuid.uuid4()
        run_id = uuid.uuid4()
        row = SimpleNamespace(id=run_id, organisation_id=org_id, pipeline_id=uuid.uuid4(), claim_count=2, lost_detail="Worker lost")
        factory = MagicMock(side_effect=[_FakeSession(("requeue", 3))])
        append = AsyncMock(return_value=True)
        with (
            patch.object(ra, "async_sessionmaker", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ra._record_lost_run_audits(object(), released=[], retried=[], reaped=[row])

        payload = append.await_args.kwargs["payload_json"]
        assert payload["lost_run_policy"] == "requeue"
        assert payload["lost_run_requeue_limit"] == 3

    async def test_slot_audit_records_both_events_and_fails_open_on_policy_lookup(self) -> None:
        import farna.core.run_admission as ra
        from farna.core.audit_logger import background as bg

        org_id = uuid.uuid4()
        released = SimpleNamespace(
            id=uuid.uuid4(),
            organisation_id=org_id,
            pipeline_id=uuid.uuid4(),
            claim_count=1,
            lost_detail="Worker lost",
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
        )
        retried = SimpleNamespace(
            id=uuid.uuid4(),
            organisation_id=org_id,
            pipeline_id=uuid.uuid4(),
            claim_count=1,
            lost_detail="Worker lost",
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
        )
        reaped = SimpleNamespace(id=uuid.uuid4(), organisation_id=org_id, pipeline_id=uuid.uuid4(), claim_count=1, lost_detail="Worker lost")
        factory = MagicMock(side_effect=[RuntimeError("lookup failed")])
        append = AsyncMock(return_value=True)
        with (
            patch.object(ra, "async_sessionmaker", return_value=factory),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ra._record_lost_run_audits(object(), released=[released], retried=[retried], reaped=[reaped])

        event_types = [call.kwargs["event_type"] for call in append.await_args_list]
        assert event_types == [RUN_WORKER_LOST_EVENT, RUN_WORKER_LOST_EVENT, RUN_REQUEUED_EVENT, RUN_WORKER_LOST_EVENT]
        assert append.await_args_list[0].kwargs["payload_json"]["lost_run_policy"] == "requeue"
        assert "lost_run_policy" not in append.await_args_list[-1].kwargs["payload_json"]

    async def test_resume_requeue_audit_keeps_existing_error_detail(self) -> None:
        import farna.core.cron_helpers as ch
        from farna.core.audit_logger import background as bg

        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            claim_count=1,
            error_detail="existing lost-run detail",
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
        )
        append = AsyncMock(return_value=True)
        with (
            patch.object(ch, "_open_factory", return_value=MagicMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await ch._record_lost_resume_requeued_audit(row, uuid.uuid4())

        assert append.await_args_list[0].kwargs["payload_json"]["error_detail"] == "existing lost-run detail"

    async def test_slot_audit_propagates_cancellation_during_policy_lookup(self) -> None:
        import asyncio

        import farna.core.run_admission as ra

        row = SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4(), pipeline_id=uuid.uuid4(), claim_count=1, lost_detail="Worker lost")
        factory = MagicMock(side_effect=[_FakeSession(fail=asyncio.CancelledError())])
        with (
            patch.object(ra, "async_sessionmaker", return_value=factory),
            pytest.raises(asyncio.CancelledError),
        ):
            await ra._record_lost_run_audits(object(), released=[], retried=[], reaped=[row])

    async def test_handback_audit_records_requeue_and_policy(self) -> None:
        import farna.core.worker_handoff as wh
        from farna.core.audit_logger import background as bg

        run_id = uuid.uuid4()
        row = SimpleNamespace(id=run_id, pipeline_id=uuid.uuid4(), claim_count=2, lost_run_policy="requeue", lost_run_requeue_limit=3)
        factory = MagicMock(return_value=_FakeSession(row))
        append = AsyncMock(return_value=True)
        with (
            patch("farna.core.pipeline_execution.engine_session_factory", return_value=factory),
            patch("farna.db.rls.set_rls_org", new=AsyncMock()),
            patch.object(bg, "append_background_audit_event", new=append),
        ):
            await wh._record_handback_lost_event(None, run_id, uuid.uuid4(), action="requeued", error_detail="Worker lost")

        assert [call.kwargs["event_type"] for call in append.await_args_list] == [RUN_WORKER_LOST_EVENT, RUN_REQUEUED_EVENT]
        payload = append.await_args_list[0].kwargs["payload_json"]
        assert payload["lost_run_policy"] == "requeue"
        assert payload["lost_run_requeue_limit"] == 3


class TestLostPendingPolicyGateSkippedPaths:
    async def test_lost_policy_writer_rowcount_zero_skips_without_terminal_audit(self) -> None:
        from farna.core import cron_helpers as ch

        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            status="pending",
            error_code="harness.worker_lost",
            lost_run_policy="fail",
            lost_run_requeue_limit=1,
            claim_count=1,
            error_detail="Worker lost",
            dispatcher="saq",
            saq_job_id="job-1",
        )
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
        summary: dict[str, object] = {"skipped": 0}
        terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []

        result = await ch._reconcile_retry_budget_gate(session, uuid.uuid4(), row, "execute_run", summary, terminalized, 0)

        assert result == 0
        assert summary["skipped"] == 1
        assert not terminalized


class TestLegacyLostPendingMarkers:
    async def test_legacy_heartbeat_stale_pending_row_fails_as_worker_lost(self) -> None:
        from farna.core import cron_helpers as ch

        org_id = uuid.uuid4()
        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            status="pending",
            error_code="harness.heartbeat_stale",
            error_detail="Slot reconciliation: heartbeat stale.",
            claim_count=1,
            dispatched_at=None,
            lost_run_policy="fail",
            lost_run_requeue_limit=1,
            dispatcher="saq",
            saq_job_id="job-legacy",
        )
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        summary: dict[str, object] = {"skipped": 0}
        terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []

        result = await ch._reconcile_retry_budget_gate(session, org_id, row, "execute_run", summary, terminalized, 0)

        assert result == 0
        assert summary["lost_run_policy_failed"] == 1
        assert terminalized == [(row.id, org_id)]
        params = session.execute.await_args.args[1]
        assert params["code"] == "harness.worker_lost"
        assert params["dotted_legacy"] == "harness.heartbeat_stale"
        assert params["raw_legacy"] == "heartbeat_stale"
        assert "dispatched_at IS NULL" in str(session.execute.await_args.args[0])

    async def test_legacy_heartbeat_stale_pending_row_requeues_and_normalizes_marker(self) -> None:
        from farna.core import cron_helpers as ch

        row = SimpleNamespace(
            id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            status="pending",
            error_code="harness.heartbeat_stale",
            claim_count=1,
            dispatched_at=None,
            lost_run_policy="requeue",
            lost_run_requeue_limit=2,
        )
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        summary: dict[str, object] = {"skipped": 0}
        terminalized: list[tuple[uuid.UUID, uuid.UUID]] = []

        result = await ch._reconcile_retry_budget_gate(session, uuid.uuid4(), row, "execute_run", summary, terminalized, 0)

        assert result is None
        assert not terminalized
        session.execute.assert_awaited_once()
        stmt = session.execute.await_args.args[0]
        params = session.execute.await_args.args[1]
        assert "UPDATE runs SET error_code" in str(stmt)
        assert params["worker_code"] == "harness.worker_lost"

    def test_pending_marker_requires_unclaimed_or_unset_dispatch_for_legacy_codes(self) -> None:
        import farna.core.cron_helpers as ch

        base = SimpleNamespace(status="pending", error_code="harness.heartbeat_stale", claim_count=1, dispatched_at=None)
        assert ch._is_lost_run_pending_marker_row(base) is True
        base.dispatched_at = object()
        assert ch._is_lost_run_pending_marker_row(base) is False
        base.dispatched_at = None
        base.claim_count = 0
        assert ch._is_lost_run_pending_marker_row(base) is False
        base.claim_count = 1
        base.error_code = "harness.worker_lost"
        base.dispatched_at = object()
        assert ch._is_lost_run_pending_marker_row(base) is True
        base.status = "running"
        assert ch._is_lost_run_pending_marker_row(base) is False
