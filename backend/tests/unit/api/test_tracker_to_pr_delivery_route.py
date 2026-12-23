"""Unit tests for the tracker-intake ticket-to-PR background wiring."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.routes import webhooks


def _state(*, config: dict[str, Any] | None) -> tuple[webhooks._TrackerState, MagicMock, uuid.UUID, uuid.UUID]:
    run = MagicMock()
    run.id = uuid.uuid4()
    run.error_code = None
    trigger = MagicMock()
    trigger.config_json = {"tracker_provider": "linear", "hmac_secret": "secret"} if config is None else config
    org_id = uuid.uuid4()
    state = webhooks._TrackerState()
    state.run = run
    state.org_id = org_id
    state.trigger = trigger
    return state, run, org_id, trigger.id


def test_finish_tracker_intake_schedules_ticket_to_pr_when_configured() -> None:
    ticket_config = {"repository": "acme/repo"}
    state, run, org_id, _trigger_id = _state(config={"ticket_to_pr": ticket_config})
    background = MagicMock()
    engine = MagicMock()
    result = webhooks._finish_tracker_intake(state, background, engine=engine)
    assert result.status == "accepted"
    calls = [call.args for call in background.add_task.call_args_list]
    assert calls[0] == (webhooks._dispatch_webhook_run, str(run.id), str(org_id))
    assert calls[1] == (
        webhooks._dispatch_ticket_to_pr_delivery,
        str(run.id),
        str(org_id),
        engine,
        ticket_config,
    )


def test_finish_tracker_intake_does_not_schedule_ticket_to_pr_without_config() -> None:
    state, run, org_id, _trigger_id = _state(config=None)
    background = MagicMock()
    result = webhooks._finish_tracker_intake(state, background, engine=MagicMock())
    assert result.status == "accepted"
    calls = [call.args for call in background.add_task.call_args_list]
    assert calls == [(webhooks._dispatch_webhook_run, str(run.id), str(org_id))]


def test_finish_tracker_intake_schedules_malformed_ticket_to_pr_block_for_error_logging() -> None:
    state, run, org_id, _trigger_id = _state(config={"ticket_to_pr": "not-a-mapping"})
    background = MagicMock()
    engine = MagicMock()
    result = webhooks._finish_tracker_intake(state, background, engine=engine)
    assert result.status == "accepted"
    calls = [call.args for call in background.add_task.call_args_list]
    assert calls[1] == (
        webhooks._dispatch_ticket_to_pr_delivery,
        str(run.id),
        str(org_id),
        engine,
        "not-a-mapping",
    )


def test_finish_tracker_intake_uses_process_engine_when_none_supplied() -> None:
    state, _run, _org_id, _trigger_id = _state(config={"ticket_to_pr": {"repository": "acme/repo"}})
    background = MagicMock()
    process_engine = MagicMock()
    with patch.object(webhooks, "get_or_create_engine", return_value=process_engine) as resolve_engine:
        result = webhooks._finish_tracker_intake(state, background)
    assert result.status == "accepted"
    resolve_engine.assert_called_once()
    calls = [call.args for call in background.add_task.call_args_list]
    assert calls[1][3] is process_engine


async def test_dispatch_ticket_to_pr_delivery_passes_parsed_ids_and_config() -> None:
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    engine = MagicMock()
    raw_config = {"repository": "acme/repo"}
    execute = AsyncMock()
    with patch(
        "farna.api.routes.webhooks.execute_ticket_to_pr_trigger_delivery",
        new=execute,
    ):
        await webhooks._dispatch_ticket_to_pr_delivery(str(run_id), str(org_id), engine, raw_config)
    execute.assert_awaited_once_with(
        engine=engine,
        organisation_id=org_id,
        run_id=run_id,
        raw_config=raw_config,
    )


async def test_dispatch_ticket_to_pr_delivery_logs_and_swallows_failures() -> None:
    execute = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    with (
        patch(
            "farna.api.routes.webhooks.execute_ticket_to_pr_trigger_delivery",
            new=execute,
        ),
        patch.object(webhooks._log, "exception") as log_exception,
    ):
        await webhooks._dispatch_ticket_to_pr_delivery(str(uuid.uuid4()), str(uuid.uuid4()), MagicMock(), {})
    log_exception.assert_called_once()


async def test_dispatch_ticket_to_pr_delivery_propagates_cancellation() -> None:
    execute = AsyncMock(side_effect=asyncio.CancelledError())
    with (
        patch(
            "farna.api.routes.webhooks.execute_ticket_to_pr_trigger_delivery",
            new=execute,
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await webhooks._dispatch_ticket_to_pr_delivery(str(uuid.uuid4()), str(uuid.uuid4()), MagicMock(), {})
