"""FAR-3521 - compensating bundle-grant sweep wiring into dispatcher_reconcile."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core import cron_helpers as ch


@pytest.mark.asyncio
async def test_sweep_agent_bundle_grants_folds_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = MagicMock()
    sweep = AsyncMock(return_value={"scanned": 4, "revoked": 3, "errors": 1})
    monkeypatch.setattr(ch, "_open_system_factory", lambda: factory)
    monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grant_sweep", sweep)
    summary: dict[str, object] = {}
    await ch._sweep_agent_bundle_grants(summary)
    sweep.assert_awaited_once_with(factory)
    assert summary["agent_bundle_grants_scanned"] == 4
    assert summary["agent_bundle_grants_revoked"] == 3
    assert summary["agent_bundle_grants_errors"] == 1


@pytest.mark.asyncio
async def test_sweep_agent_bundle_grants_failure_folds_zeros(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch, "_open_system_factory", lambda: MagicMock())
    monkeypatch.setattr("farna.core.agent_bundle_grants.revoke_agent_bundle_grant_sweep", AsyncMock(side_effect=RuntimeError("boom")))
    summary: dict[str, object] = {}
    await ch._sweep_agent_bundle_grants(summary)
    assert summary["agent_bundle_grants_scanned"] == 0
    assert summary["agent_bundle_grants_revoked"] == 0
    assert summary["agent_bundle_grants_errors"] == 0


@pytest.mark.asyncio
async def test_run_reconcile_sweeps_invokes_agent_bundle_grant_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    sweep = AsyncMock()
    for name in (
        "_sweep_classification_counts",
        "_sweep_workspace_input_drift",
        "_sweep_delivery_streaks",
        "_sweep_capacity_alerts",
        "_sweep_pipeline_decay_alerts",
        "_sweep_run_api_keys",
        "_sweep_rollback_thresholds",
        "_sweep_runner_dispatch_markers",
        "_sweep_schema_enforcement_facts",
    ):
        monkeypatch.setattr(ch, name, AsyncMock())
    monkeypatch.setattr(ch, "_sweep_agent_bundle_grants", sweep)
    await ch._run_reconcile_sweeps(MagicMock(), {})
    sweep.assert_awaited_once()
