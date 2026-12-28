"""Unit tests for the cron work-selector fire path (FAR-2931).

Proves the cron path selects work through the user's query, starts one run per
admitted item carrying trigger provenance and the work-item reference, and
REFUSES up front once the work-in-progress limit is reached rather than running
silently.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core import cron_helpers
from farna.core.exceptions import SnapshotPipelineMismatchError, TriggersPausedError
from farna.core.trigger_engine.work_selector import WorkSelectorConfig
from farna.ports import UnboundSlotError

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_TRIGGER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")


class _FakeSavepoint:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


def _selector(wip_limit: int) -> WorkSelectorConfig:
    return WorkSelectorConfig(
        kind="linear",
        connector_instance_id=uuid.uuid4(),
        poll_query="issues",
        wip_limit=wip_limit,
    )


def _session() -> MagicMock:
    session = MagicMock(name="session")
    conn_result = MagicMock()
    conn_result.scalar_one_or_none = MagicMock(return_value=MagicMock(name="connector-instance"))
    session.execute = AsyncMock(side_effect=[conn_result, MagicMock()])
    session.begin_nested = MagicMock(return_value=_FakeSavepoint())
    return session


def _records(count: int) -> SimpleNamespace:
    return SimpleNamespace(records=[{"id": f"FAR-{i}"} for i in range(count)])


async def _call(
    *,
    in_progress: int,
    selector: WorkSelectorConfig,
    records: SimpleNamespace,
    create_run: AsyncMock,
    advance_next_fire_at: bool = False,
) -> dict[str, Any]:
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={}, cron_timezone="UTC")
    with (
        patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=in_progress)),
        patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(MagicMock(), None))) as build_connector,
        patch.object(cron_helpers, "_run_poll_query", new=AsyncMock(return_value=(records, None))) as poll,
        patch.object(cron_helpers, "_auto_create_snapshot", new=AsyncMock(return_value=uuid.uuid4())),
        patch.object(cron_helpers, "_log_event", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))) as log_event,
        patch("farna.core.trigger_engine.polling._close_polling_resources", new=AsyncMock()),
        patch("farna.db.crud.run.create_run", new=create_run),
    ):
        result = await cron_helpers._fire_cron_work_selector(
            _session(),
            trigger=trigger,
            selector=selector,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            snapshot_id=None,
            cron_expression="0 * * * *",
            advance_next_fire_at=advance_next_fire_at,
        )
        return {"result": result, "poll": poll, "log_event": log_event, "build_connector": build_connector}


class TestWipUpFrontRefusal:
    @pytest.mark.asyncio
    async def test_refuses_without_querying_when_full(self) -> None:
        create_run = AsyncMock()
        selector = _selector(wip_limit=3)
        outcome = await _call(in_progress=3, selector=selector, records=_records(5), create_run=create_run)

        result = outcome["result"]
        assert result["status"] == "skipped"
        assert result["reason"] == "wip_limit"
        # Refused UP FRONT: the tracker is never queried, no run is created.
        outcome["poll"].assert_not_awaited()
        create_run.assert_not_awaited()
        # ... and the refusal is recorded (not silent).
        events = outcome["log_event"].await_args_list
        assert any(call.kwargs.get("result") == "concurrency_limit_reached" for call in events)


class TestBudgetReservationRefusal:
    @pytest.mark.asyncio
    async def test_refusal_logs_event_and_returns_skip(self) -> None:
        from datetime import date
        from decimal import Decimal

        from farna.db.crud.daily_run_count import BudgetReservationExceededError

        exc = BudgetReservationExceededError(
            scope="organisation",
            limit_usd=Decimal("2.000000"),
            spent_usd=Decimal("1.000000"),
            reserved_usd=Decimal("1.000000"),
            estimate_usd=Decimal("1.000000"),
            tolerance_usd=Decimal("0.000000"),
            day=date(2026, 12, 28),
        )
        create_run = AsyncMock(side_effect=exc)
        outcome = await _call(in_progress=0, selector=_selector(wip_limit=2), records=_records(1), create_run=create_run)

        result = outcome["result"]
        assert result["status"] == "skipped"
        assert result["reason"] == "budget_reservation_exceeded"
        events = outcome["log_event"].await_args_list
        assert any(call.kwargs.get("result") == "spend_limit_reached" for call in events)


class TestAdmittedWork:
    @pytest.mark.asyncio
    async def test_creates_one_run_per_admitted_item_with_provenance(self) -> None:
        run_ids = [uuid.uuid4(), uuid.uuid4()]
        pending = list(run_ids)

        async def _create(*_a: Any, **_k: Any) -> SimpleNamespace:
            return SimpleNamespace(id=pending.pop(0))

        create_run = AsyncMock(side_effect=_create)
        selector = _selector(wip_limit=2)
        outcome = await _call(in_progress=0, selector=selector, records=_records(3), create_run=create_run)

        result = outcome["result"]
        assert result["status"] == "fired"
        assert len(result["run_ids"]) == 2
        assert result["admitted"] == 2
        outcome["poll"].assert_awaited_once()

        calls = create_run.call_args_list
        assert len(calls) == 2
        for call in calls:
            assert call.kwargs["trigger_id"] == _TRIGGER_ID
            refs = call.kwargs["work_item_refs"]
            assert len(refs) == 1
            assert refs[0]["kind"] == "linear"
            assert refs[0]["ref"].startswith("FAR-")

    @pytest.mark.asyncio
    async def test_no_match_creates_no_run(self) -> None:
        create_run = AsyncMock()
        outcome = await _call(in_progress=0, selector=_selector(wip_limit=2), records=_records(0), create_run=create_run)

        assert outcome["result"]["status"] == "no_match"
        create_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_paused_org_skips_run_creation(self) -> None:
        create_run = AsyncMock(side_effect=TriggersPausedError())
        outcome = await _call(in_progress=0, selector=_selector(wip_limit=2), records=_records(1), create_run=create_run)

        assert outcome["result"]["status"] == "skipped"


class TestCronEventAttribution:
    """FAR-2931 review fix: connector failures are CRON events, not polling events."""

    @pytest.mark.asyncio
    async def test_connector_helpers_receive_the_cron_event_logger(self) -> None:
        async def _create(*_a: Any, **_k: Any) -> SimpleNamespace:
            return SimpleNamespace(id=uuid.uuid4())

        outcome = await _call(in_progress=0, selector=_selector(wip_limit=1), records=_records(1), create_run=AsyncMock(side_effect=_create))

        cron_logger = outcome["log_event"]
        assert outcome["build_connector"].await_args.kwargs["event_log"] is cron_logger
        assert outcome["poll"].await_args.kwargs["event_log"] is cron_logger


class TestAdvanceNextFireAt:
    """FAR-2931 review fix: the selector path honours ``advance_next_fire_at``."""

    @pytest.mark.asyncio
    async def test_fired_path_advances_when_asked(self) -> None:
        async def _create(*_a: Any, **_k: Any) -> SimpleNamespace:
            return SimpleNamespace(id=uuid.uuid4())

        with patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance:
            await _call(
                in_progress=0,
                selector=_selector(wip_limit=1),
                records=_records(1),
                create_run=AsyncMock(side_effect=_create),
                advance_next_fire_at=True,
            )
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is True

    @pytest.mark.asyncio
    async def test_no_match_path_advances_when_asked(self) -> None:
        with patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance:
            await _call(
                in_progress=0,
                selector=_selector(wip_limit=1),
                records=_records(0),
                create_run=AsyncMock(),
                advance_next_fire_at=True,
            )
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is True


class TestAdvanceCronNextFireAtHelper:
    """The shared stamp helper itself (called by the selector's terminal paths)."""

    @pytest.mark.asyncio
    async def test_advance_true_sets_next_fire_at(self) -> None:
        session = MagicMock()
        session.execute = AsyncMock()
        trigger = SimpleNamespace(id=_TRIGGER_ID, cron_timezone="UTC")
        await cron_helpers._advance_cron_next_fire_at(session, trigger, cron_expression="0 * * * *", advance_next_fire_at=True)
        session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_advance_false_only_stamps_last_fired_at(self) -> None:
        session = MagicMock()
        session.execute = AsyncMock()
        trigger = SimpleNamespace(id=_TRIGGER_ID, cron_timezone="UTC")
        await cron_helpers._advance_cron_next_fire_at(session, trigger, cron_expression="0 * * * *", advance_next_fire_at=False)
        session.execute.assert_awaited_once()


class TestTerminalSkipsStampLastFiredAt:
    """FAR-2931 review fix: every terminal skip consumes the epoch (skip-not-defer).

    ``fire_due_triggers`` advances ``next_fire_at`` BEFORE the per-item fire job
    runs, so a skip that leaves ``last_fired_at`` stale stays catch-up-eligible:
    ``_fire_missed_cron_epochs`` re-fires the consumed epoch after the ~4500s
    marker TTL, producing repeated events (and an extra off-schedule batch once
    capacity frees). Each terminal skip in the selector path must therefore
    stamp ``last_fired_at`` (reusing ``_advance_cron_next_fire_at``).
    """

    @staticmethod
    def _trigger() -> SimpleNamespace:
        return SimpleNamespace(id=_TRIGGER_ID, cron_timezone="UTC", config_json={})

    async def _invoke(self, session: MagicMock, selector: WorkSelectorConfig) -> dict[str, Any]:
        return await cron_helpers._fire_cron_work_selector(
            session,
            trigger=self._trigger(),
            selector=selector,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            snapshot_id=None,
            cron_expression="0 * * * *",
            advance_next_fire_at=False,
        )

    @pytest.mark.asyncio
    async def test_wip_refusal_stamps_last_fired_at(self) -> None:
        session = MagicMock()
        session.execute = AsyncMock()
        with (
            patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=3)),
            patch.object(cron_helpers, "_log_event", new=AsyncMock()),
        ):
            result = await self._invoke(session, _selector(wip_limit=3))

        assert result["reason"] == "wip_limit"
        # The tracker is never queried; the only write is the last_fired_at stamp.
        session.execute.assert_awaited_once()
        assert "last_fired_at" in str(session.execute.await_args.args[0])

    @pytest.mark.asyncio
    async def test_connector_not_found_stamps_last_fired_at(self) -> None:
        session = MagicMock()
        missing = MagicMock()
        missing.scalar_one_or_none = MagicMock(return_value=None)
        session.execute = AsyncMock(return_value=missing)
        with (
            patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=0)),
            patch.object(cron_helpers, "_log_event", new=AsyncMock()),
            patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
        ):
            result = await self._invoke(session, _selector(wip_limit=2))

        assert result["reason"] == "connector_not_found"
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is False

    @pytest.mark.asyncio
    async def test_connector_init_failed_stamps_last_fired_at(self) -> None:
        session = MagicMock()
        found = MagicMock()
        found.scalar_one_or_none = MagicMock(return_value=MagicMock(name="connector-instance"))
        session.execute = AsyncMock(return_value=found)
        with (
            patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=0)),
            patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(None, None))),
            patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
            patch("farna.core.trigger_engine.polling._close_polling_resources", new=AsyncMock()),
        ):
            result = await self._invoke(session, _selector(wip_limit=2))

        assert result["reason"] == "connector_init_failed"
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is False

    @pytest.mark.asyncio
    async def test_poll_skip_stamps_last_fired_at(self) -> None:
        session = MagicMock()
        found = MagicMock()
        found.scalar_one_or_none = MagicMock(return_value=MagicMock(name="connector-instance"))
        session.execute = AsyncMock(return_value=found)
        skip = {"status": "error", "reason": "poll_error"}
        with (
            patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=0)),
            patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(MagicMock(), None))),
            patch.object(cron_helpers, "_run_poll_query", new=AsyncMock(return_value=(_records(1), skip))),
            patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
            patch("farna.core.trigger_engine.polling._close_polling_resources", new=AsyncMock()),
        ):
            result = await self._invoke(session, _selector(wip_limit=2))

        assert result == skip
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is False

    @pytest.mark.asyncio
    async def test_pipeline_not_found_stamps_last_fired_at(self) -> None:
        """A selector fire whose pipeline vanished must consume the epoch too."""
        session = MagicMock()
        found = MagicMock()
        found.scalar_one_or_none = MagicMock(return_value=MagicMock(name="connector-instance"))
        session.execute = AsyncMock(return_value=found)
        session.begin_nested = MagicMock(return_value=_FakeSavepoint())
        with (
            patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=0)),
            patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(MagicMock(), None))),
            patch.object(cron_helpers, "_run_poll_query", new=AsyncMock(return_value=(_records(1), None))),
            patch.object(cron_helpers, "_auto_create_snapshot", new=AsyncMock(return_value=None)),
            patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
            patch("farna.core.trigger_engine.polling._close_polling_resources", new=AsyncMock()),
        ):
            result = await self._invoke(session, _selector(wip_limit=2))

        assert result["reason"] == "pipeline_not_found"
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is False


class TestMalformedSelectorStampsLastFiredAt:
    """A malformed work_selector is a terminal skip in the single-run cron path.

    ``fire_due_triggers`` advanced ``next_fire_at`` before the per-item job ran,
    so a refusal that left ``last_fired_at`` stale is re-fired by the catch-up
    scan every marker TTL. The refusal must therefore stamp the consumed epoch.
    """

    @pytest.mark.asyncio
    async def test_work_selector_invalid_stamps_last_fired_at(self) -> None:
        from farna.core.trigger_engine.work_selector import WorkSelectorConfigError

        session = MagicMock()
        session.execute = AsyncMock()
        trigger = SimpleNamespace(id=_TRIGGER_ID, cron_timezone="UTC", config_json={"work_selector": {"kind": "bogus"}})
        with (
            patch.object(cron_helpers, "_set_rls_org", new=AsyncMock()),
            patch.object(cron_helpers, "_validate_cron_trigger", new=AsyncMock(return_value=(trigger, None))),
            patch.object(cron_helpers, "_log_event", new=AsyncMock()) as log_event,
            patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
            patch("farna.core.trigger_engine.work_selector.parse_work_selector", new=MagicMock(side_effect=WorkSelectorConfigError("bad selector"))),
        ):
            result = await cron_helpers._fire_cron_trigger_in_session(
                session,
                trigger_id=_TRIGGER_ID,
                org_id=_ORG_ID,
                pipeline_id=_PIPELINE_ID,
                cron_expression="0 * * * *",
                snapshot_id=None,
                advance_next_fire_at=False,
            )

        assert result["reason"] == "work_selector_invalid"
        log_event.assert_awaited_once()
        advance.assert_awaited_once()
        assert advance.await_args.kwargs["advance_next_fire_at"] is False


async def test_work_selector_create_run_unbound_slot_rejects_naming_slot_and_requirement() -> None:
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider")
    create_run = AsyncMock(side_effect=error)
    with pytest.raises(UnboundSlotError) as exc_info:
        await _call(
            in_progress=0,
            selector=_selector(wip_limit=3),
            records=_records(1),
            create_run=create_run,
        )

    assert exc_info.value.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert exc_info.value.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    create_run.assert_awaited_once()


@pytest.mark.asyncio
async def test_work_selector_environment_profile_binding_error_records_typed_skip() -> None:
    from farna.core.environment_profile_pinning import EnvironmentProfileBindingError

    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={}, cron_timezone="UTC")
    error = EnvironmentProfileBindingError("node profile missing", error_code="node_environment_profile_invalid")
    create_run = AsyncMock()
    with (
        patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=0)),
        patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(MagicMock(), None))),
        patch.object(cron_helpers, "_run_poll_query", new=AsyncMock(return_value=(_records(1), None))),
        patch.object(cron_helpers, "_auto_create_snapshot", new=AsyncMock(side_effect=error)),
        patch.object(cron_helpers, "_log_event", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))) as log_event,
        patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
        patch("farna.core.trigger_engine.polling._close_polling_resources", new=AsyncMock()),
        patch("farna.db.crud.run.create_run", new=create_run),
    ):
        result = await cron_helpers._fire_cron_work_selector(
            _session(),
            trigger=trigger,
            selector=_selector(wip_limit=2),
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            snapshot_id=None,
            cron_expression="0 * * * *",
            advance_next_fire_at=False,
        )
    assert result == {
        "status": "skipped",
        "reason": "environment_profile_binding_invalid",
        "error_code": "node_environment_profile_invalid",
    }
    create_run.assert_not_awaited()
    assert log_event.await_args.kwargs["result"] == "validation_failed"
    advance.assert_awaited_once()


class TestForeignSnapshotRefusal:
    @pytest.mark.asyncio
    async def test_foreign_snapshot_is_logged_and_skipped(self) -> None:
        create_run = AsyncMock(side_effect=SnapshotPipelineMismatchError(pipeline_id=_PIPELINE_ID))
        with patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance:
            outcome = await _call(in_progress=0, selector=_selector(wip_limit=1), records=_records(1), create_run=create_run)

        assert outcome["result"] == {"status": "skipped", "reason": "snapshot_pipeline_mismatch"}
        assert outcome["log_event"].await_args.kwargs["result"] == "validation_failed"
        advance.assert_awaited_once()
