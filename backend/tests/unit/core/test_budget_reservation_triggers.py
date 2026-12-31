"""FAR-3613: trigger-initiated runs refused at budget reservation."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core import cron_helpers
from farna.db.crud.daily_run_count import BudgetReservationExceededError

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_TRIGGER_ID = uuid.UUID("00000000-0000-0000-0000-000000000021")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000031")


class _FakeSavepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> bool:
        return False


def _budget_error() -> BudgetReservationExceededError:
    return BudgetReservationExceededError(
        scope="organisation",
        limit_usd=Decimal("2.000000"),
        spent_usd=Decimal("1.000000"),
        reserved_usd=Decimal("1.000000"),
        estimate_usd=Decimal("1.000000"),
        tolerance_usd=Decimal("0.000000"),
        day=date(2026, 12, 28),
    )


@pytest.mark.asyncio
async def test_cron_fire_budget_refusal_records_event_and_skips() -> None:
    session = MagicMock()
    session.begin_nested = MagicMock(return_value=_FakeSavepoint())
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, cron_timezone="UTC", config_json={})
    with (
        patch.object(cron_helpers, "_set_rls_org", new=AsyncMock()),
        patch.object(cron_helpers, "_validate_cron_trigger", new=AsyncMock(return_value=(trigger, None))),
        patch.object(cron_helpers, "_auto_create_snapshot", new=AsyncMock(return_value=uuid.uuid4())),
        patch.object(cron_helpers, "_log_event", new=AsyncMock()) as log_event,
        patch.object(cron_helpers, "_advance_cron_next_fire_at", new=AsyncMock()) as advance,
        patch("farna.db.crud.run.create_run", new=AsyncMock(side_effect=_budget_error())),
    ):
        result = await cron_helpers._fire_cron_trigger_in_session(
            session,
            trigger_id=_TRIGGER_ID,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            cron_expression="0 * * * *",
            snapshot_id=uuid.uuid4(),
            advance_next_fire_at=True,
        )

    assert result["status"] == "skipped"
    assert result["reason"] == "budget_reservation_exceeded"
    assert result["detail"]["error"] == "budget.reservation_exceeded"
    log_event.assert_awaited_once()
    assert log_event.await_args.kwargs["result"] == "spend_limit_reached"
    assert "scope=organisation" in log_event.await_args.kwargs["error_detail"]
    advance.assert_awaited_once()


@pytest.mark.asyncio
async def test_polling_fire_budget_refusal_records_event_and_skips() -> None:
    session = MagicMock()
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={})
    with (
        patch.object(cron_helpers, "_run_poll_query", new=AsyncMock(return_value=(SimpleNamespace(records=[{"a": 1}], total=1), None))),
        patch.object(cron_helpers, "_evaluate_poll_condition", new=AsyncMock(return_value=(True, None))),
        patch.object(cron_helpers, "_snapshot_live_graph_for_poll", new=AsyncMock(return_value=uuid.uuid4())),
        patch.object(cron_helpers, "_log_poll_event", new=AsyncMock()) as poll_event,
        patch("farna.db.crud.run.create_run", new=AsyncMock(side_effect=_budget_error())),
    ):
        result = await cron_helpers._run_poll_fire(
            session,
            trigger=trigger,
            connector=MagicMock(),
            org_id=_ORG_ID,
            trigger_id=_TRIGGER_ID,
            pipeline_id=_PIPELINE_ID,
            poll_query="q",
            condition_expression=None,
        )

    assert result["status"] == "skipped"
    assert result["reason"] == "budget_reservation_exceeded"
    assert result["detail"]["error"] == "budget.reservation_exceeded"
    poll_event.assert_awaited_once()
    assert poll_event.await_args.kwargs["result"] == "spend_limit_reached"


@pytest.mark.asyncio
async def test_ongoing_top_up_budget_refusal_records_event_and_skips() -> None:
    from datetime import UTC, datetime

    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={})
    outcome: dict[str, object] = {}
    with (
        patch.object(cron_helpers, "_log_ongoing_event", new=AsyncMock()) as ongoing_event,
        patch("farna.db.crud.run.create_run", new=AsyncMock(side_effect=_budget_error())),
    ):
        created = await cron_helpers._create_ongoing_runs(
            session,
            trigger,
            trigger_id=_TRIGGER_ID,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            snapshot_id=uuid.uuid4(),
            config={},
            now=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
            to_create=2,
            redis_client=None,
            outcome=outcome,
        )

    assert not created
    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "budget_reservation_exceeded"
    ongoing_event.assert_awaited_once()
    assert ongoing_event.await_args.kwargs["result"] == "spend_limit_reached"


@pytest.mark.asyncio
async def test_ongoing_top_up_budget_refusal_without_outcome_still_logs() -> None:
    from datetime import UTC, datetime

    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={})
    with (
        patch.object(cron_helpers, "_log_ongoing_event", new=AsyncMock()) as ongoing_event,
        patch("farna.db.crud.run.create_run", new=AsyncMock(side_effect=_budget_error())),
    ):
        created = await cron_helpers._create_ongoing_runs(
            session,
            trigger,
            trigger_id=_TRIGGER_ID,
            org_id=_ORG_ID,
            pipeline_id=_PIPELINE_ID,
            snapshot_id=uuid.uuid4(),
            config={},
            now=datetime(2026, 12, 28, 10, 0, tzinfo=UTC),
            to_create=2,
            redis_client=None,
            outcome=None,
        )

    assert not created
    ongoing_event.assert_awaited_once()
    assert ongoing_event.await_args.kwargs["result"] == "spend_limit_reached"


@pytest.mark.asyncio
async def test_sweep_with_nothing_to_release_records_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(cron_helpers, "_open_system_factory", MagicMock(return_value=factory))
    monkeypatch.setattr(cron_helpers, "release_abandoned_budget_reservations", AsyncMock(return_value=0))
    monkeypatch.setattr(cron_helpers, "prune_terminal_budget_reservations", AsyncMock(return_value=0))
    summary: dict[str, object] = {}

    await cron_helpers._sweep_budget_reservations(summary)

    assert summary["budget_reservations_released"] == 0
    assert summary["budget_reservations_pruned"] == 0


@pytest.mark.asyncio
async def test_sweep_releases_abandoned_reservations(monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(cron_helpers, "_open_system_factory", MagicMock(return_value=factory))
    monkeypatch.setattr(cron_helpers, "release_abandoned_budget_reservations", AsyncMock(return_value=3))
    monkeypatch.setattr(cron_helpers, "prune_terminal_budget_reservations", AsyncMock(return_value=5))
    summary: dict[str, object] = {}

    await cron_helpers._sweep_budget_reservations(summary)

    assert summary["budget_reservations_released"] == 3
    assert summary["budget_reservations_pruned"] == 5


@pytest.mark.asyncio
async def test_sweep_failure_is_swallowed_and_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(cron_helpers, "_open_system_factory", MagicMock(return_value=factory))
    monkeypatch.setattr(cron_helpers, "release_abandoned_budget_reservations", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(cron_helpers, "prune_terminal_budget_reservations", AsyncMock(return_value=4))
    summary: dict[str, object] = {}

    await cron_helpers._sweep_budget_reservations(summary)

    assert summary["budget_reservations_released"] == 0
    assert summary["budget_reservations_pruned"] == 0


@pytest.mark.asyncio
async def test_sweep_reraises_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    factory = MagicMock(return_value=session)
    monkeypatch.setattr(cron_helpers, "_open_system_factory", MagicMock(return_value=factory))
    monkeypatch.setattr(
        cron_helpers,
        "release_abandoned_budget_reservations",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    monkeypatch.setattr(cron_helpers, "prune_terminal_budget_reservations", AsyncMock(return_value=0))
    with pytest.raises(asyncio.CancelledError):
        await cron_helpers._sweep_budget_reservations({})


@pytest.mark.asyncio
async def test_reconcile_sweeps_invokes_budget_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    names = (
        "_sweep_classification_counts",
        "_sweep_budget_reservations",
        "_sweep_workspace_input_drift",
        "_sweep_delivery_streaks",
        "_sweep_capacity_alerts",
        "_sweep_pipeline_decay_alerts",
        "_sweep_audit_chain_continuity",
        "_sweep_run_api_keys",
        "_sweep_agent_bundle_grants",
        "_sweep_rollback_thresholds",
        "_sweep_runner_dispatch_markers",
        "_sweep_schema_enforcement_facts",
    )
    mocks = {}
    for name in names:
        mock = AsyncMock()
        mocks[name] = mock
        monkeypatch.setattr(cron_helpers, name, mock)
    summary: dict[str, object] = {}

    await cron_helpers._run_reconcile_sweeps(MagicMock(), summary)

    mocks["_sweep_budget_reservations"].assert_awaited_once_with(summary)
