"""FAR-2086: dispatcher_reconcile wiring for the tool-event absence sweep."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core import cron_helpers


async def test_sweep_tool_event_streams_records_summary_and_logs(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    sweep = AsyncMock(return_value={"scanned": 3, "marked": 1, "notified": 1, "notify_failed": 0, "errors": 0})
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.sweep_tool_event_stream_absence", sweep)
    factory = object()
    engine = object()
    monkeypatch.setattr(cron_helpers, "_open_system_factory", lambda: factory)
    monkeypatch.setattr(cron_helpers, "_get_engine", lambda: engine)
    summary: dict[str, Any] = {}
    with caplog.at_level("INFO", logger="farna.core.cron_helpers"):
        await cron_helpers._sweep_tool_event_streams(summary)
    sweep.assert_awaited_once_with(factory, engine=engine)
    assert summary["tool_event_streams_scanned"] == 3
    assert summary["tool_event_streams_marked_unavailable"] == 1
    assert summary["tool_event_streams_notified"] == 1
    assert summary["tool_event_streams_notify_failed"] == 0
    assert summary["tool_event_streams_errors"] == 0
    assert any("dispatcher_reconcile.tool_event_stream_sweep" in message for message in caplog.messages)


async def test_sweep_tool_event_streams_quiet_result_sets_zero_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.core.guardrails.tool_event_ingest.sweep_tool_event_stream_absence", AsyncMock(return_value={}))
    monkeypatch.setattr(cron_helpers, "_open_system_factory", lambda: object())
    monkeypatch.setattr(cron_helpers, "_get_engine", lambda: object())
    summary: dict[str, Any] = {}
    await cron_helpers._sweep_tool_event_streams(summary)
    assert summary["tool_event_streams_scanned"] == 0
    assert summary["tool_event_streams_marked_unavailable"] == 0
    assert summary["tool_event_streams_notified"] == 0
    assert summary["tool_event_streams_notify_failed"] == 0
    assert summary["tool_event_streams_errors"] == 0


async def test_sweep_tool_event_streams_swallows_failure(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(
        "farna.core.guardrails.tool_event_ingest.sweep_tool_event_stream_absence",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    monkeypatch.setattr(cron_helpers, "_open_system_factory", lambda: object())
    monkeypatch.setattr(cron_helpers, "_get_engine", lambda: object())
    summary: dict[str, Any] = {}
    with caplog.at_level("WARNING", logger="farna.core.cron_helpers"):
        await cron_helpers._sweep_tool_event_streams(summary)
    assert summary["tool_event_streams_errors"] == 0
    assert any("dispatcher_reconcile.tool_event_stream_sweep_failed" in message for message in caplog.messages)


async def test_sweep_tool_event_streams_reraises_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "farna.core.guardrails.tool_event_ingest.sweep_tool_event_stream_absence",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    monkeypatch.setattr(cron_helpers, "_open_system_factory", lambda: object())
    monkeypatch.setattr(cron_helpers, "_get_engine", lambda: object())
    with pytest.raises(asyncio.CancelledError):
        await cron_helpers._sweep_tool_event_streams({})


async def test_run_reconcile_sweeps_invokes_tool_event_stream_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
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
        "_sweep_tool_event_streams",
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
    mocks["_sweep_tool_event_streams"].assert_awaited_once_with(summary)
