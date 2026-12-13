"""Boundary, monotonicity and refusal semantics of the cost circuit breaker.

FAR-3249 property 4. The pipeline spend circuit breaker is an ENFORCEMENT path,
so its arithmetic and its recorded outcome both matter:

* the threshold trips when ``monthly + run_cost`` EXCEEDS it, and does not trip
  at exact equality — the boundary is a crossing, not a touch;
* the decision is monotone in the run's cost (once a cost is refused, every
  larger cost is refused) and the breaker is a RATCHET (once tripped, every
  later check is refused without re-reading spend);
* a run refused by the breaker or by a spend limit is recorded as a REFUSAL —
  the typed ``paused`` lifecycle state / a ``ledger_refused_at`` stamp — never
  as a failed run.

The decision arithmetic is proven against
:func:`farna.core.cost_controller.check_pipeline_circuit_breaker` with the
existing mock-session house pattern; the refusal classification is proven
against the two production helpers that make the distinction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from farna.core.cost_controller import check_pipeline_circuit_breaker
from farna.core.cost_controller.finalize import _handle_limit_refused, _is_limit_refused
from farna.core.exceptions import PipelineNotRunnableError
from farna.db.crud.run import _enforce_pipeline_state_gate, _pipeline_not_runnable_state
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE_ID = uuid.UUID("20000000-0000-0000-0000-000000000001")
_RUN_ID = uuid.UUID("30000000-0000-0000-0000-000000000001")

#: Six decimal places is the ledger/column precision, so the smallest step a
#: boundary can move is one unit in the sixth decimal place.
_ONE_ULP = Decimal("0.000001")


def _make_pipeline(threshold: Decimal | None, *, tripped: bool = False) -> MagicMock:
    pipeline = MagicMock()
    pipeline.id = _PIPELINE_ID
    pipeline.organisation_id = _ORG_ID
    pipeline.name = "cost-breaker-pipeline"
    pipeline.circuit_breaker_threshold = threshold
    pipeline.circuit_breaker_tripped = tripped
    pipeline.circuit_breaker_tripped_at = None
    pipeline.run_enabled = True
    pipeline.run_disabled_reason = None
    pipeline.run_disabled_at = None
    return pipeline


async def _check(
    *,
    threshold: Decimal | None,
    monthly: Decimal,
    cost: Decimal,
    pipeline: MagicMock | None = None,
) -> tuple[bool, str | None]:
    """Run the breaker check with a mocked pipeline row and monthly spend."""
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    pipeline_row = pipeline if pipeline is not None else _make_pipeline(threshold)
    pipeline_result = MagicMock()
    pipeline_result.scalar_one_or_none.return_value = pipeline_row
    monthly_result = MagicMock()
    monthly_result.scalar_one.return_value = monthly
    update_result = MagicMock()
    session.execute = AsyncMock(side_effect=[pipeline_result, monthly_result, update_result])
    with patch("farna.core.cost_controller._dispatch_circuit_breaker_tripped", new=AsyncMock()):
        return await check_pipeline_circuit_breaker(
            session,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            cost_usd=cost,
            run_id=_RUN_ID,
        )


class TestThresholdBoundary:
    """The breaker trips on a CROSSING of the threshold, not on a touch."""

    @pytest.mark.parametrize(
        ("threshold", "monthly", "cost", "expect_trip"),
        [
            (Decimal("1000.00"), Decimal("900.00"), Decimal("100.00"), False),
            (Decimal("1000.00"), Decimal("900.00"), Decimal("100.000001"), True),
            (Decimal("100.00"), Decimal("0.00"), Decimal("100.00"), False),
            (Decimal("100.00"), Decimal("0.00"), Decimal("100.00") + _ONE_ULP, True),
            (Decimal("0.000001"), Decimal("0.00"), Decimal("0.000001"), False),
            (Decimal("0.000001"), Decimal("0.00"), Decimal("0.000002"), True),
            (Decimal("50.00"), Decimal("49.999999"), Decimal("0.000001"), False),
        ],
    )
    async def test_exact_equality_is_within_the_threshold_and_one_ulp_over_trips(
        self,
        threshold: Decimal,
        monthly: Decimal,
        cost: Decimal,
        expect_trip: bool,
    ) -> None:
        pipeline = _make_pipeline(threshold)

        approved, reason = await _check(threshold=threshold, monthly=monthly, cost=cost, pipeline=pipeline)

        if expect_trip:
            assert approved is False
            assert reason == "circuit_breaker_tripped"
            assert pipeline.circuit_breaker_tripped is True
        else:
            assert approved is True
            assert reason is None
            assert pipeline.circuit_breaker_tripped is False

    async def test_a_null_threshold_never_trips(self) -> None:
        pipeline = _make_pipeline(None)

        approved, reason = await _check(threshold=None, monthly=Decimal(999999), cost=Decimal(999999), pipeline=pipeline)

        assert approved is True
        assert reason is None
        assert pipeline.circuit_breaker_tripped is False


class TestMonotonicity:
    """The decision never flips back as the run cost rises, and the breaker is a ratchet."""

    @given(
        threshold=st.decimals(min_value=Decimal("0.000001"), max_value=Decimal(100000), places=6),
        monthly=st.decimals(min_value=Decimal(0), max_value=Decimal(100000), places=6),
        offsets=st.lists(st.decimals(min_value=Decimal(0), max_value=Decimal(500), places=6), min_size=1, max_size=6),
    )
    @settings(max_examples=30, deadline=None)
    async def test_rising_cost_never_re_approves_after_a_refusal(
        self,
        threshold: Decimal,
        monthly: Decimal,
        offsets: list[Decimal],
    ) -> None:
        verdicts: list[bool] = []
        for cost in sorted(offsets):
            approved, _reason = await _check(threshold=threshold, monthly=monthly, cost=cost)
            verdicts.append(approved)

        # Each fresh pipeline row starts untripped, so this is the pure threshold
        # decision across a rising cost: monotone non-increasing in `cost`.
        refused = False
        for approved in verdicts:
            if refused:
                assert approved is False
            if not approved:
                refused = True

    async def test_once_tripped_every_later_check_is_refused_without_rereading_spend(self) -> None:
        threshold = Decimal("100.00")
        pipeline = _make_pipeline(threshold)
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        pipeline_result = MagicMock()
        pipeline_result.scalar_one_or_none.return_value = pipeline
        monthly_result = MagicMock()
        monthly_result.scalar_one.return_value = Decimal("90.00")
        update_result = MagicMock()
        session.execute = AsyncMock(side_effect=[pipeline_result, monthly_result, update_result, pipeline_result])
        with patch("farna.core.cost_controller._dispatch_circuit_breaker_tripped", new=AsyncMock()):
            first_approved, _first_reason = await check_pipeline_circuit_breaker(
                session,
                org_id=_ORG_ID,
                pipeline_id=_PIPELINE_ID,
                cost_usd=Decimal("20.00"),
                run_id=_RUN_ID,
            )
            # The trip mutated the SAME row, so the second call reads it tripped.
            second_approved, second_reason = await check_pipeline_circuit_breaker(
                session,
                org_id=_ORG_ID,
                pipeline_id=_PIPELINE_ID,
                cost_usd=Decimal("0.00"),
                run_id=_RUN_ID,
            )

        assert first_approved is False
        assert second_approved is False
        assert second_reason == "circuit_breaker_tripped"
        # Only the first call read spend: pipeline select, monthly SUM, trigger
        # update. A tripped breaker rejects BEFORE the spend read (fail closed).
        assert session.execute.await_count == 4


class TestRefusalIsNotFailure:
    """A refused run is recorded as a refusal, never as a failed run."""

    @pytest.mark.parametrize(
        ("deleted_at", "archived_at", "run_enabled", "expected"),
        [
            (None, None, False, "paused"),
            (None, datetime(2026, 1, 1, tzinfo=UTC), False, "archived"),
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC), False, "deleted"),
            (None, None, True, None),
        ],
    )
    def test_a_breaker_trip_refuses_the_run_as_a_typed_state(
        self,
        deleted_at: datetime | None,
        archived_at: datetime | None,
        run_enabled: bool,
        expected: str | None,
    ) -> None:
        state = _pipeline_not_runnable_state(
            archived_at=archived_at,
            deleted_at=deleted_at,
            run_enabled=run_enabled,
        )

        assert state == expected
        # A breaker trip pauses the pipeline, so the refusing state is the
        # lifecycle state "paused" — a refusal the caller maps to 409 / a typed
        # skip, never a run that starts and then fails.
        if run_enabled is False and archived_at is None and deleted_at is None:
            assert state == "paused"
            assert state != "failed"
            assert state != "error"

    async def test_the_run_gate_raises_the_typed_refusal(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        state_result = MagicMock()
        # (archived_at, deleted_at, run_enabled) — a tripped breaker's pipeline.
        state_result.first.return_value = (None, None, False)
        session.execute = AsyncMock(return_value=state_result)

        with pytest.raises(PipelineNotRunnableError) as exc_info:
            await _enforce_pipeline_state_gate(session, _PIPELINE_ID, _ORG_ID)

        assert exc_info.value.state == "paused"
        assert exc_info.value.pipeline_id == _PIPELINE_ID

    @pytest.mark.parametrize(
        ("ok", "reason", "is_refusal"),
        [
            (False, "daily_limit_exceeded: organisation", True),
            (False, "daily_limit_exceeded: team", True),
            (False, "write_failure", False),
            (False, "whole_tx_abort", False),
            (True, None, False),
        ],
    )
    def test_a_limit_refusal_is_classified_apart_from_a_write_failure(
        self,
        ok: bool,
        reason: str | None,
        is_refusal: bool,
    ) -> None:
        assert _is_limit_refused(ok, reason) is is_refusal

    async def test_a_limit_refusal_stamps_the_ledger_without_failing_the_run(self) -> None:
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        locked = MagicMock()
        locked.status = "complete"
        locked.error_code = None
        locked.error_detail = None
        locked.ledger_refused_at = None

        with patch("farna.core.cost_controller.finalize.record_limit_refused") as limit_refused:
            await _handle_limit_refused(
                session,
                locked,
                _RUN_ID,
                None,
                _ORG_ID,
                "daily_limit_exceeded: team",
                Decimal("2.50"),
            )

        # The refusal is RECORDED as a refusal ...
        assert locked.ledger_refused_at is not None
        limit_refused.assert_called_once_with("none")
        # ... and the run's own terminal status is left exactly as it was: a
        # refused ledger is healthy enforcement, not a failure.
        assert locked.status == "complete"
        assert locked.error_code is None
        assert locked.error_detail is None
