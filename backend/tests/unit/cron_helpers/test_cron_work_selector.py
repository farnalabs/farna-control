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

from farna.core import cron_helpers
from farna.core.exceptions import TriggersPausedError
from farna.core.trigger_engine.work_selector import WorkSelectorConfig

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
) -> dict[str, Any]:
    trigger = SimpleNamespace(id=_TRIGGER_ID, pipeline_id=_PIPELINE_ID, config_json={})
    with (
        patch.object(cron_helpers, "_count_active_runs", new=AsyncMock(return_value=in_progress)),
        patch.object(cron_helpers, "_build_polling_connector", new=AsyncMock(return_value=(MagicMock(), None))),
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
        )
        return {"result": result, "poll": poll, "log_event": log_event}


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
