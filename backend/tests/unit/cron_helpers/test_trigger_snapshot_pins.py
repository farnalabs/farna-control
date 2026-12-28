import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core import cron_helpers as ch
from farna.db.crud.pipeline_snapshot import EnvironmentProfileBindingError
from tests.unit.cron_helpers.test_cron_helpers import (
    ORG,
    _lock_result,
    _make_trigger,
    _MockSession,
    _settings,
    _tick_scope,
    _trigger_result,
)

_SNAPSHOT_FACTORY = "farna.db.crud.pipeline_snapshot.create_snapshot_from_live_graph"


@contextmanager
def _polling_fire(config: dict[str, Any], *, pin_row: Any = "found") -> Iterator[SimpleNamespace]:
    trigger = _make_trigger(config_json=config)
    connector_instance = SimpleNamespace(id=uuid.uuid4(), connector_type_id="github", config_json={})
    conn_result = MagicMock()
    conn_result.scalar_one_or_none.return_value = connector_instance
    connector = MagicMock()
    connector.query = AsyncMock(return_value=SimpleNamespace(records=[{"id": 1}], total=1))
    backend = MagicMock()
    backend.get_secret = AsyncMock(return_value=json.dumps({"token": "x"}))
    event = SimpleNamespace(id=uuid.uuid4())
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(id=uuid.uuid4())

    pin_result = MagicMock()
    pin_result.scalar_one_or_none.return_value = pin_row

    with (
        _tick_scope([_lock_result(True), _trigger_result(trigger), conn_result, pin_result, MagicMock()], redis=False),
        patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
        patch.object(ch, "_org_is_paused_degraded", new_callable=AsyncMock, return_value=False),
        patch.object(ch, "_count_active_runs", new_callable=AsyncMock, return_value=0),
        patch.object(ch, "get_settings", return_value=_settings()),
        patch("farna.core.run_admission.evaluate_backpressure", new_callable=AsyncMock, return_value=(False, "")),
        patch("farna.core.secrets_backend.create_secrets_backend", return_value=backend),
        patch.object(ch, "_build_polling_connector", new_callable=AsyncMock, return_value=(connector, None)),
        patch("farna.core.trigger_engine.polling.evaluate_condition", return_value=True),
        patch.object(ch, "_log_poll_event", new_callable=AsyncMock, return_value=event) as log_event,
        patch(_SNAPSHOT_FACTORY, new_callable=AsyncMock, return_value=snapshot) as make_snapshot,
        patch("farna.db.crud.run.create_run", new_callable=AsyncMock, return_value=run) as create_run,
    ):

        async def fire() -> dict[str, Any]:
            return await ch.fire_polling_trigger(
                trigger_id=trigger.id,
                org_id=ORG,
                pipeline_id=trigger.pipeline_id,
                connector_instance_id=connector_instance.id,
                poll_query="issues",
                condition_expression=None,
            )

        yield SimpleNamespace(fire=fire, snapshot=snapshot, make_snapshot=make_snapshot, create_run=create_run, log_event=log_event)


class TestPollingSnapshotPin:
    @pytest.mark.asyncio
    async def test_unpinned_polling_fire_runs_a_snapshot_of_the_live_graph(self) -> None:
        with _polling_fire({}) as ctx:
            result = await ctx.fire()

        assert result["status"] == "fired"
        ctx.make_snapshot.assert_awaited_once()
        assert ctx.create_run.await_args.kwargs["snapshot_id"] == ctx.snapshot.id

    @pytest.mark.asyncio
    async def test_malformed_polling_pin_is_refused_with_an_event(self) -> None:
        with _polling_fire({"snapshot_id": "not-a-uuid"}) as ctx:
            result = await ctx.fire()

        assert result == {"status": "skipped", "reason": "invalid_pinned_snapshot"}
        ctx.make_snapshot.assert_not_awaited()
        ctx.create_run.assert_not_awaited()
        assert ctx.log_event.await_args.kwargs["result"] == "no_pipeline"
        assert "not-a-uuid" in ctx.log_event.await_args.kwargs["error_detail"]

    @pytest.mark.asyncio
    async def test_polling_pin_to_a_missing_snapshot_is_refused_with_an_event(self) -> None:
        pinned = uuid.uuid4()
        with _polling_fire({"snapshot_id": str(pinned)}, pin_row=None) as ctx:
            result = await ctx.fire()

        assert result == {"status": "skipped", "reason": "pinned_snapshot_missing"}
        ctx.make_snapshot.assert_not_awaited()
        ctx.create_run.assert_not_awaited()
        assert ctx.log_event.await_args.kwargs["result"] == "no_pipeline"
        assert str(pinned) in ctx.log_event.await_args.kwargs["error_detail"]

    @pytest.mark.asyncio
    async def test_polling_pin_to_an_existing_snapshot_is_fired(self) -> None:
        pinned = uuid.uuid4()
        with _polling_fire({"snapshot_id": str(pinned)}) as ctx:
            result = await ctx.fire()

        assert result["status"] == "fired"
        ctx.make_snapshot.assert_not_awaited()
        assert ctx.create_run.await_args.kwargs["snapshot_id"] == pinned

    @pytest.mark.asyncio
    async def test_unpinned_polling_fire_skips_when_the_pipeline_is_missing(self) -> None:
        with _polling_fire({}) as ctx:
            ctx.make_snapshot.return_value = None
            result = await ctx.fire()

        assert result == {"status": "skipped", "reason": "pipeline_not_found"}
        ctx.create_run.assert_not_awaited()
        assert ctx.log_event.await_args.kwargs["result"] == "no_pipeline"

    @pytest.mark.asyncio
    async def test_unpinned_polling_fire_records_an_environment_profile_refusal(self) -> None:
        error = EnvironmentProfileBindingError("profile missing", error_code="profile_missing")
        with _polling_fire({}) as ctx:
            ctx.make_snapshot.side_effect = error
            result = await ctx.fire()

        assert result == {"status": "skipped", "reason": "environment_profile_binding_invalid", "error_code": "profile_missing"}
        ctx.create_run.assert_not_awaited()
        assert ctx.log_event.await_args.kwargs["result"] == "validation_failed"


class TestCronSnapshotPin:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [{}, {"work_selector": {"connector_instance_id": str(uuid.uuid4()), "kind": "github", "poll_query": "q", "wip_limit": 1}}],
        ids=["single_run", "work_selector"],
    )
    async def test_malformed_cron_pin_is_refused_and_never_runs_the_live_graph(self, extra: dict[str, Any]) -> None:
        trigger = _make_trigger(config_json={"snapshot_id": "not-a-uuid", **extra})
        session = _MockSession([_lock_result(True), _trigger_result(trigger)])
        snapshot = SimpleNamespace(id=uuid.uuid4())

        with (
            patch.object(ch, "_open_factory", return_value=MagicMock(return_value=session)),
            patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
            patch.object(ch, "_org_is_paused_degraded", new_callable=AsyncMock, return_value=False),
            patch.object(ch, "_count_active_runs", new_callable=AsyncMock, return_value=0),
            patch.object(ch, "_log_event", new_callable=AsyncMock) as log_event,
            patch("farna.core.run_admission.evaluate_backpressure", new_callable=AsyncMock, return_value=(False, "")),
            patch(_SNAPSHOT_FACTORY, new_callable=AsyncMock, return_value=snapshot) as make_snapshot,
            patch("farna.db.crud.run.create_run", new_callable=AsyncMock) as create_run,
        ):
            result = await ch.fire_cron_trigger(
                trigger_id=trigger.id,
                org_id=ORG,
                pipeline_id=trigger.pipeline_id,
                cron_expression="* * * * *",
                snapshot_id=None,
            )

        assert result == {"status": "skipped", "reason": "invalid_pinned_snapshot"}
        make_snapshot.assert_not_awaited()
        create_run.assert_not_awaited()
        assert log_event.await_args.kwargs["result"] == "no_pipeline"
        assert "last_fired_at" in str(session.executed[-1][0].compile())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [{}, {"work_selector": {"connector_instance_id": str(uuid.uuid4()), "kind": "github", "poll_query": "q", "wip_limit": 1}}],
        ids=["single_run", "work_selector"],
    )
    async def test_cron_pin_to_a_missing_snapshot_is_refused(self, extra: dict[str, Any]) -> None:
        pinned = uuid.uuid4()
        trigger = _make_trigger(config_json={"snapshot_id": str(pinned), **extra})
        missing = MagicMock()
        missing.scalar_one_or_none.return_value = None
        session = _MockSession([_lock_result(True), _trigger_result(trigger), missing])

        with (
            patch.object(ch, "_open_factory", return_value=MagicMock(return_value=session)),
            patch.object(ch, "_set_rls_org", new_callable=AsyncMock),
            patch.object(ch, "_org_is_paused_degraded", new_callable=AsyncMock, return_value=False),
            patch.object(ch, "_count_active_runs", new_callable=AsyncMock, return_value=0),
            patch.object(ch, "_log_event", new_callable=AsyncMock) as log_event,
            patch("farna.core.run_admission.evaluate_backpressure", new_callable=AsyncMock, return_value=(False, "")),
            patch("farna.db.crud.run.create_run", new_callable=AsyncMock) as create_run,
        ):
            result = await ch.fire_cron_trigger(
                trigger_id=trigger.id,
                org_id=ORG,
                pipeline_id=trigger.pipeline_id,
                cron_expression="* * * * *",
                snapshot_id=pinned,
            )

        assert result == {"status": "skipped", "reason": "pinned_snapshot_missing"}
        create_run.assert_not_awaited()
        assert log_event.await_args.kwargs["result"] == "no_pipeline"
        assert str(pinned) in log_event.await_args.kwargs["error_detail"]
        assert "last_fired_at" in str(session.executed[-1][0].compile())
