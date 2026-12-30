"""Pure-unit tests for FAR-1102 chunk 4 decision-record fail-open persistence.

Covers acceptance criteria 4-7 from the chunk-04 decision-records spec:
  4. Persistence failure does not raise out of the wrapper.
  5. Persistence failure logs a structured event with failure_class
     (transient→WARNING, referential→ERROR with constraint_name + check_id).
  6. A persistence failure does not block a ``continue`` outcome.
  7. ``CancelledError`` propagates (not swallowed by the wrapper).

Target: backend/tests/unit/core/test_check_persist_order_failopen.py
All tests use mock sessions — no database required.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from farna.core.check_engine import CheckResult as EngineCheckResult
from farna.core.check_engine.policy_gate import (
    CheckPolicySnapshot,
    CheckResultView,
    CheckView,
    Outcome,
    PolicyGateView,
    resolve_policy_gate,
)
from farna.core.pipeline_engine import check_persist_order
from farna.core.pipeline_engine.check_persist_order import (
    CheckDefDTO,
    _classify_persistence_failure,
    _persist_check_outcome,
    _persist_decision_row,
    _record_decision_persist_failure,
    run_checks_persist_before_decide,
)

run_id = uuid.uuid4()
org_id = uuid.uuid4()
review_id = uuid.uuid4()

_MODULE_LOGGER = "farna.core.pipeline_engine.check_persist_order"


def _snapshot(with_result: bool = True, *, matching_node: bool = True) -> CheckPolicySnapshot:
    node_id = uuid.uuid4()
    return CheckPolicySnapshot(
        policy_gate=PolicyGateView(
            id=review_id,
            organisation_id=org_id,
            version=1,
            node_id=node_id,
            action="continue",
        ),
        check=CheckView(
            id=uuid.uuid4(),
            organisation_id=org_id,
            node_id=node_id if matching_node else None,
            check_type="regex",
            deleted_at=None,
        ),
        check_result=CheckResultView(id=uuid.uuid4(), passed=True) if with_result else None,
    )


def _outcome(action: str = "continue") -> Outcome:
    return Outcome(
        result=True,
        action=action,
        check_result_id=uuid.uuid4(),
        error=None,
    )


def _cm(raise_on_enter: BaseException | None = None) -> MagicMock:
    cm = MagicMock()
    if raise_on_enter is not None:
        cm.__aenter__ = MagicMock(side_effect=raise_on_enter)
    else:
        cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _session_factory(session: MagicMock):
    @asynccontextmanager
    async def _factory():
        yield session

    return _factory


def _failing_savepoint_session(failure: BaseException) -> MagicMock:
    session = MagicMock()
    session.execute = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=_cm(raise_on_enter=failure))
    return session


def _ok_session() -> MagicMock:
    """A session whose transactions/savepoints all enter and exit cleanly."""
    session = MagicMock()
    session.execute = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=_cm())
    session.begin_nested = MagicMock(return_value=_cm())
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


class TestClassifyPersistenceFailure:
    """``_classify_persistence_failure`` separates referential from transient."""

    def test_exact_constraint_is_referential(self) -> None:
        exc = IntegrityError("stmt", {}, Exception("fk violation"))
        exc.constraint_name = "fk_policy_gate_decisions_gate_org"
        assert _classify_persistence_failure(exc) == "referential"

    def test_substring_match_is_referential(self) -> None:
        # A driver that reports the name in a different case/spelling but still
        # names the policy_gate_decisions table.
        exc = IntegrityError("stmt", {}, Exception("fk violation"))
        exc.constraint_name = "RS_POLICY_GATE_DECISIONS_CHECK_ORG"
        assert _classify_persistence_failure(exc) == "referential"

    def test_unrelated_constraint_is_transient(self) -> None:
        exc = IntegrityError("stmt", {}, Exception("fk violation"))
        exc.constraint_name = "fk_check_results_run_org"
        assert _classify_persistence_failure(exc) == "transient"

    def test_non_integrity_error_is_transient(self) -> None:
        assert _classify_persistence_failure(RuntimeError("connection reset")) == "transient"


class TestRecordDecisionPersistFailureMetrics:
    """``_record_decision_persist_failure`` is best-effort and never raises."""

    def test_counter_incremented_when_available(self) -> None:
        counter = MagicMock()
        with patch.object(check_persist_order, "_decision_record_persist_failures_total", counter):
            _record_decision_persist_failure(resolved_action="continue", failure_class="transient")

        counter.add.assert_called_once_with(
            1,
            {"resolved_action": "continue", "failure_class": "transient"},
        )

    def test_no_counter_increment_when_unavailable(self) -> None:
        ensure_metrics = MagicMock()
        with (
            patch.object(check_persist_order, "_ensure_metrics", ensure_metrics),
            patch.object(check_persist_order, "_decision_record_persist_failures_total", None),
        ):
            # Must be a no-op (and never raise) when metrics are unavailable.
            result = _record_decision_persist_failure(resolved_action="continue", failure_class="transient")

        assert result is None
        ensure_metrics.assert_called_once()

    def test_metrics_error_is_swallowed(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch.object(check_persist_order, "_ensure_metrics", MagicMock(side_effect=RuntimeError("otel down"))),
            caplog.at_level(logging.WARNING, logger=_MODULE_LOGGER),
        ):
            _record_decision_persist_failure(resolved_action="block", failure_class="referential")

        records = [r for r in caplog.records if r.message == "check_persist_order.metrics_unavailable"]
        assert len(records) == 1


class TestDecisionRecordPersistSuccessPath:
    """The happy path persists the decision row after setting RLS context."""

    @pytest.mark.asyncio
    async def test_sets_rls_and_adds_decision_row(self) -> None:
        session = _ok_session()
        with (
            patch(
                "farna.core.pipeline_engine.check_persist_order.set_rls_org",
                AsyncMock(),
            ) as set_org,
            patch(
                "farna.core.pipeline_engine.check_persist_order.set_rls_execution_context",
                AsyncMock(),
            ) as set_ctx,
        ):
            await _persist_decision_row(
                _snapshot(),
                _outcome(),
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        set_org.assert_awaited_once_with(session, org_id)
        set_ctx.assert_awaited_once_with(session)
        added = [call.args[0] for call in session.add.call_args_list]
        assert [row.__class__.__name__ for row in added] == ["PolicyGateDecision", "ObservationCapture"]

    @pytest.mark.asyncio
    async def test_records_allowlisted_policy_decision_capture(self) -> None:
        session = _ok_session()
        snapshot = _snapshot()
        outcome = resolve_policy_gate(snapshot)
        with (
            patch("farna.core.pipeline_engine.check_persist_order.set_rls_org", AsyncMock()),
            patch("farna.core.pipeline_engine.check_persist_order.set_rls_execution_context", AsyncMock()),
        ):
            await _persist_decision_row(
                snapshot,
                outcome,
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        added = [call.args[0] for call in session.add.call_args_list]
        captures = [row for row in added if row.__class__.__name__ == "ObservationCapture"]
        assert len(captures) == 1
        capture = captures[0]
        assert capture.run_id == run_id
        assert capture.capture_class == "policy_decision"
        payload = capture.payload
        assert payload["decision_id"] == str(added[0].id)
        assert payload["run_id"] == str(run_id)
        assert payload["policy_id"] == str(snapshot.policy_gate.id)
        assert payload["policy_version"] == snapshot.policy_gate.version
        assert payload["action"] == outcome.action
        assert payload["node_id"] == str(snapshot.policy_gate.node_id)
        assert payload["evidence_ref"] == str(outcome.check_result_id)
        assert payload["provenance"] == "attested"
        assert payload["decided_at"]

    @pytest.mark.asyncio
    async def test_capture_failure_does_not_break_decision_record(self, caplog: pytest.LogCaptureFixture) -> None:
        session = _ok_session()
        with (
            patch("farna.core.pipeline_engine.check_persist_order.set_rls_org", AsyncMock()),
            patch("farna.core.pipeline_engine.check_persist_order.set_rls_execution_context", AsyncMock()),
            patch(
                "farna.core.pipeline_engine.check_persist_order.capture_record",
                side_effect=RuntimeError("capture boom"),
            ),
            caplog.at_level(logging.WARNING, logger=_MODULE_LOGGER),
        ):
            await _persist_decision_row(
                _snapshot(),
                _outcome(),
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        added = [call.args[0] for call in session.add.call_args_list]
        assert [row.__class__.__name__ for row in added] == ["PolicyGateDecision"]
        assert any(record.message == "policy_decision_capture.persist_failed" for record in caplog.records)

    @pytest.mark.asyncio
    async def test_run_warns_when_policy_gate_node_id_missing(self, caplog: pytest.LogCaptureFixture) -> None:
        session = _ok_session()
        check_def = CheckDefDTO(
            id=uuid.uuid4(),
            org_id=org_id,
            name="gate-check",
            check_type="regex",
            config={"pattern": "pass", "field": "text"},
            failure_behaviour="warn",
            node_id=str(uuid.uuid4()),
            policy_gate_id=review_id,
            policy_gate_version=1,
            policy_gate_node_id=None,
        )

        with (
            patch(
                "farna.core.pipeline_engine.check_persist_order.set_rls_org",
                AsyncMock(),
            ),
            patch(
                "farna.core.pipeline_engine.check_persist_order.set_rls_execution_context",
                AsyncMock(),
            ),
            caplog.at_level(logging.WARNING, logger=_MODULE_LOGGER),
        ):
            results = await run_checks_persist_before_decide(
                check_defs=[check_def],
                resolve_check_target=lambda ed: {"text": "pass"},
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=_session_factory(session),
                node_id="node-1",
            )

        assert results["gate-check"].passed is True
        records = [r for r in caplog.records if r.message == "check_persist_order.policy_gate_node_id_missing"]
        assert len(records) == 1


class TestFailOpenDoesNotPropagate:
    """Criterion 4: a persistence failure must not raise out of the wrapper."""

    @pytest.mark.asyncio
    async def test_transient_failure_is_swallowed(self, caplog: pytest.LogCaptureFixture) -> None:
        session = _failing_savepoint_session(RuntimeError("connection refused"))

        with caplog.at_level(logging.WARNING, logger=_MODULE_LOGGER):
            result = await _persist_decision_row(
                _snapshot(),
                _outcome(),
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        # The wrapper returned normally (no raise) and handled the failure by
        # classifying it as transient and logging the structured event.
        assert result is None
        records = [r for r in caplog.records if r.message == "policy_gate_decision.persist_failed"]
        assert len(records) == 1
        assert records[0].failure_class == "transient"

    @pytest.mark.asyncio
    async def test_fk_violation_is_swallowed(self, caplog: pytest.LogCaptureFixture) -> None:
        exc = IntegrityError("stmt", {}, Exception("fk violation"))
        exc.constraint_name = "fk_policy_gate_decisions_gate_org"
        session = _failing_savepoint_session(exc)

        with caplog.at_level(logging.ERROR, logger=_MODULE_LOGGER):
            result = await _persist_decision_row(
                _snapshot(),
                _outcome("warn"),
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        # The wrapper returned normally (no raise) and handled the referential
        # failure by logging the structured error event.
        assert result is None
        records = [r for r in caplog.records if r.message == "policy_gate_decision.persist_failed_referential"]
        assert len(records) == 1
        assert records[0].failure_class == "referential"

    @pytest.mark.asyncio
    async def test_session_factory_raising_is_swallowed(self) -> None:
        @asynccontextmanager
        async def _broken_factory():
            raise RuntimeError("pool exhausted")
            yield None  # pragma: no cover

        await _persist_decision_row(
            _snapshot(),
            _outcome(),
            run_id,
            session_factory=_broken_factory,
            org_id=org_id,
        )


class TestFailOpenStructuredLog:
    """Criterion 5: structured events carry failure_class and context."""

    @pytest.mark.asyncio
    async def test_transient_failure_logs_warning_with_failure_class(self, caplog: pytest.LogCaptureFixture) -> None:
        session = _failing_savepoint_session(RuntimeError("pool exhausted"))
        outcome = _outcome("continue")

        with caplog.at_level(logging.WARNING, logger=_MODULE_LOGGER):
            await _persist_decision_row(
                _snapshot(),
                outcome,
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        records = [r for r in caplog.records if r.message == "policy_gate_decision.persist_failed"]
        assert len(records) == 1
        record = records[0]
        assert record.failure_class == "transient"
        assert record.policy_gate_id == str(review_id)
        assert record.run_id == str(run_id)
        assert record.resolved_action == "continue"

    @pytest.mark.asyncio
    async def test_fk_violation_logs_error_with_constraint_and_check_id(self, caplog: pytest.LogCaptureFixture) -> None:
        exc = IntegrityError("stmt", {}, Exception("fk violation"))
        exc.constraint_name = "fk_policy_gate_decisions_gate_org"
        session = _failing_savepoint_session(exc)
        snapshot = _snapshot()
        outcome = resolve_policy_gate(snapshot)
        assert outcome.action == "continue"

        with caplog.at_level(logging.ERROR, logger=_MODULE_LOGGER):
            await _persist_decision_row(
                snapshot,
                outcome,
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )

        records = [r for r in caplog.records if r.message == "policy_gate_decision.persist_failed_referential"]
        assert len(records) == 1
        record = records[0]
        assert record.failure_class == "referential"
        assert record.constraint_name == "fk_policy_gate_decisions_gate_org"
        assert record.check_id == str(snapshot.check.id)
        assert record.resolved_action == "continue"


class TestFailOpenDoesNotBlockContinue:
    """Criterion 6: a persistence failure does not block a continue outcome."""

    @pytest.mark.asyncio
    async def test_run_continues_when_decision_persistence_fails(self) -> None:
        # First session (CheckResult persist) succeeds; second session
        # (decision-record savepoint) raises on begin_nested().
        ok_session = MagicMock()
        ok_session.execute = AsyncMock()
        ok_session.__aenter__ = AsyncMock(return_value=ok_session)
        ok_session.__aexit__ = AsyncMock(return_value=False)
        ok_session.begin = MagicMock(return_value=_cm())
        ok_session.add = MagicMock()
        ok_session.flush = AsyncMock()

        check_out = {"text": "pass"}
        check_def = CheckDefDTO(
            id=uuid.uuid4(),
            org_id=org_id,
            name="gate-check",
            check_type="regex",
            config={"pattern": "pass", "field": "text"},
            failure_behaviour="warn",
            node_id=str(uuid.uuid4()),
            policy_gate_id=review_id,
            policy_gate_version=1,
            policy_gate_node_id=uuid.uuid4(),
        )

        sessions = [ok_session, _failing_savepoint_session(RuntimeError("savepoint boom"))]
        call_idx = 0

        @asynccontextmanager
        async def _factory():
            nonlocal call_idx
            idx = call_idx
            call_idx += 1
            yield sessions[idx]

        results = await run_checks_persist_before_decide(
            check_defs=[check_def],
            resolve_check_target=lambda ed: check_out,
            resolve_model_judge=lambda _ed: None,
            run_id=run_id,
            org_id=org_id,
            session_factory=_factory,
            node_id="node-1",
        )

        assert results["gate-check"].passed is True
        assert "gate-check" in results
        assert len(results) == 1


class TestCancelledErrorPropagates:
    """Criterion 7: CancelledError escapes the wrapper."""

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self) -> None:
        session = _failing_savepoint_session(asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await _persist_decision_row(
                _snapshot(),
                _outcome(),
                run_id,
                session_factory=_session_factory(session),
                org_id=org_id,
            )


class TestDecisionStateUnchangedAfterPersistenceFailure:
    """Criterion 16: the fail-open wrapper never mutates or reverses the
    decision when persistence fails.

    Captures the decision's in-memory state BEFORE the persistence attempt,
    forces a persistence failure, then asserts the state is IDENTICAL after.
    """

    @pytest.mark.asyncio
    async def test_outcome_identical_before_and_after(self) -> None:
        snapshot = _snapshot()
        # Resolve the outcome BEFORE persistence — this is the authoritative decision
        outcome_before = resolve_policy_gate(snapshot)
        assert outcome_before.action == "continue"
        assert outcome_before.result is True
        assert outcome_before.error is None

        session = _failing_savepoint_session(RuntimeError("connection pool exhausted"))

        # The persistence attempt must NOT raise
        await _persist_decision_row(
            snapshot,
            outcome_before,
            run_id,
            session_factory=_session_factory(session),
            org_id=org_id,
        )

        # Re-resolve the outcome AFTER persistence — the snapshot is immutable,
        # so the outcome must be identical
        outcome_after = resolve_policy_gate(snapshot)
        assert outcome_after.action == outcome_before.action
        assert outcome_after.result == outcome_before.result
        assert outcome_after.check_result_id == outcome_before.check_result_id
        assert outcome_after.error == outcome_before.error

    @pytest.mark.asyncio
    async def test_block_outcome_not_reversed_by_persistence_failure(self) -> None:
        """A 'block' decision must NOT be reversed to 'continue' when persistence fails."""
        snapshot = _snapshot()
        outcome_before = resolve_policy_gate(snapshot)
        # Override to simulate a block outcome
        block_outcome = Outcome(
            result=outcome_before.result,
            action="block",
            check_result_id=outcome_before.check_result_id,
            error=outcome_before.error,
        )

        session = _failing_savepoint_session(IntegrityError("stmt", {}, Exception("fk")))

        await _persist_decision_row(
            snapshot,
            block_outcome,
            run_id,
            session_factory=_session_factory(session),
            org_id=org_id,
        )

        # The outcome object was not mutated
        assert block_outcome.action == "block"
        assert block_outcome.result == outcome_before.result
        assert block_outcome.error == outcome_before.error


# ---------------------------------------------------------------------------
# FAR-939 chunk 12 — criterion 7: human-governed checks are skipped in BOTH
# loops (one skip site, in the shared helper both call).
# ---------------------------------------------------------------------------


def _human_check_def(*, name: str = "human-check", failure_behaviour: str = "block") -> CheckDefDTO:
    """A DTO whose governing gate is evaluation_mode='human'."""
    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=org_id,
        name=name,
        check_type="regex",
        config={"pattern": "x", "field": "out"},
        failure_behaviour=failure_behaviour,
        node_id=str(uuid.uuid4()),
        policy_gate_id=uuid.uuid4(),
        policy_gate_version=1,
        policy_gate_node_id=uuid.uuid4(),
        policy_gate_evaluation_mode="human",
    )


def _automatic_check_def(*, name: str = "auto-check") -> CheckDefDTO:
    """A DTO governed by an automatic gate (default behaviour)."""
    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=org_id,
        name=name,
        check_type="regex",
        config={"pattern": "x", "field": "out"},
        failure_behaviour="warn",
        node_id=str(uuid.uuid4()),
    )


class TestHumanGovernedCheckSkip:
    """Criterion 7 — the shared helper skips human-governed checks entirely."""

    @pytest.mark.asyncio
    async def test_human_check_is_never_computed_or_persisted(self) -> None:
        """No ``engine.evaluate_result`` call, zero results, no decision row,
        no CheckBlockedError — even with ``failure_behaviour='block'``."""
        check_def = _human_check_def(failure_behaviour="block")
        session = _ok_session()

        with patch.object(check_persist_order, "_compute_check_result") as compute:
            results = await run_checks_persist_before_decide(
                check_defs=[check_def],
                resolve_check_target=lambda ed: {"out": "x"},
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=_session_factory(session),
                node_id="node-1",
            )

        compute.assert_not_called()
        session.add.assert_not_called()
        assert results == {}

    @pytest.mark.asyncio
    async def test_mixed_node_automatic_still_computes_and_persists(self) -> None:
        """On a mixed node, automatic-governed checks still run normally while
        the human-governed sibling is skipped."""
        human_def = _human_check_def(name="human-check")
        auto_def = _automatic_check_def(name="auto-check")
        session = _ok_session()
        auto_result = EngineCheckResult(
            run_id=run_id,
            node_id=auto_def.node_id,
            check_id=auto_def.id,
            passed=True,
            score=1.0,
            detail="ok",
        )

        def _fake_compute(check_def, **kwargs):
            assert check_def is auto_def, "only the automatic check may be computed"
            return auto_result

        with patch.object(check_persist_order, "_compute_check_result", side_effect=_fake_compute):
            results = await run_checks_persist_before_decide(
                check_defs=[human_def, auto_def],
                resolve_check_target=lambda ed: {"out": "x"},
                resolve_model_judge=lambda _ed: None,
                run_id=run_id,
                org_id=org_id,
                session_factory=_session_factory(session),
                node_id="node-1",
            )

        assert list(results.keys()) == ["auto-check"]
        assert results["auto-check"] is auto_result
        # Exactly one CheckResult row persisted (the automatic check's).
        assert session.add.call_count == 1

    @pytest.mark.asyncio
    async def test_skip_via_run_gate_checks_loop(self) -> None:
        """The gate loop (``_run_gate_checks``) honours the skip: returns {}
        and never computes."""
        from farna.core.pipeline_engine.node_runner import _run_gate_checks

        check_def = _human_check_def()

        with patch.object(check_persist_order, "_compute_check_result") as compute:
            results = await _run_gate_checks(
                {"_run_id": run_id},
                [check_def],
                None,
                "review-1",
                None,
                org_id,
            )

        compute.assert_not_called()
        assert results == {}

    @pytest.mark.asyncio
    async def test_skip_via_post_node_checks_loop(self) -> None:
        """The post-node loop (``_run_post_node_checks``) honours the same
        skip — it must NOT quietly evaluate a human-mode gate automatically."""
        from farna.core.pipeline_engine.executor import PipelineExecutor

        check_def = _human_check_def()
        executor = PipelineExecutor(MagicMock())

        with patch.object(check_persist_order, "_compute_check_result") as compute:
            await executor._run_post_node_checks(
                check_def.node_id or "node-1",
                {"artifacts": [], "output": {"out": "x"}},
                {check_def.node_id or "node-1": [check_def]},
                run_id,
                org_id,
            )

        compute.assert_not_called()


class TestPersistCheckOutcomeScrub:
    """OBS-02: check result persistence scrubs detail and judge_result_json."""

    async def test_scrubs_detail_and_judge_result_json_before_persist(self) -> None:
        from farna.core.check_engine.typed_judge import JudgeOutcome, JudgeVerdict

        seeded = "ghp_" + ("a" * 40)
        session = _ok_session()
        added: list[object] = []
        session.add = MagicMock(side_effect=added.append)

        @asynccontextmanager
        async def _factory():
            yield session

        check_def = CheckDefDTO(id=uuid.uuid4(), org_id=org_id, node_id=None, name="judge", check_type="model_judge", failure_behaviour="warn")
        result = EngineCheckResult(
            run_id=run_id,
            node_id="n1",
            check_id=check_def.id,
            passed=True,
            outcome=JudgeOutcome.PASS,
            score=1.0,
            detail=("x" * 1995) + seeded,
            judge_verdict=JudgeVerdict(outcome=JudgeOutcome.PASS, score=1.0, detail=f"judge saw {seeded}"),
        )
        with (
            patch.object(check_persist_order, "set_rls_org", new=AsyncMock()),
            patch.object(check_persist_order, "set_rls_execution_context", new=AsyncMock()),
        ):
            await _persist_check_outcome(
                check_def,
                result,
                session_factory=_factory,
                org_id=org_id,
                run_id=run_id,
                node_id="n1",
            )

        rows = [row for row in added if getattr(row, "__tablename__", None) == "check_results"]
        assert len(rows) == 1
        row = rows[0]
        assert seeded not in str(row.detail)
        assert seeded not in str(row.judge_result_json)
        assert row.judge_result_json is not None
        assert "\u2022" in str(row.judge_result_json)
