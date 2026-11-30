"""Route-level unit tests for the tracker intake's transaction boundaries (FAR-2960).

The engine writes the refusal / duplicate / paused event INSIDE the request
transaction; ``_receive_tracker_intake`` must catch the typed error there (so the
commit survives) and hand the outcome to the route afterwards. These tests prove
that contract without a database.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from farna.api.routes import webhooks
from farna.core.trigger_engine import DuplicateWebhookError
from farna.core.trigger_engine.tracker_intake import TrackerAuthError
from farna.db.models.trigger import Trigger


def _trigger() -> MagicMock:
    trigger = MagicMock(spec=Trigger)
    trigger.id = uuid.uuid4()
    trigger.pipeline_id = uuid.uuid4()
    trigger.active = True
    trigger.config_json = {"tracker_provider": "github", "hmac_secret": "secret"}
    return trigger


async def _run_intake(
    *,
    trigger: MagicMock,
    org_id: uuid.UUID,
    engine: AsyncMock,
    resumable_error: Exception | None = None,
) -> tuple[webhooks._TrackerState, AsyncMock]:
    session = MagicMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    state = webhooks._TrackerState()
    paused_writer = AsyncMock()

    patches = [
        patch("farna.api.routes.webhooks.load_trigger_and_org_global", new=AsyncMock(return_value=(trigger, org_id))),
        patch("farna.api.routes.webhooks._bind_webhook_org_context", new=MagicMock()),
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.set_rls_execution_context", new=AsyncMock()),
        patch("farna.api.routes.webhooks.ensure_triggers_resumable", new=AsyncMock(side_effect=resumable_error)),
        patch(
            "farna.api.routes.webhooks.pipeline_snapshot.create_snapshot_from_live_graph",
            new=AsyncMock(return_value=snapshot),
        ),
        patch("farna.api.routes.webhooks.write_paused_trigger_event", new=paused_writer),
        patch.object(webhooks._trigger_engine, "handle_tracker_event", new=engine),
    ]
    with ExitStack() as stack:
        for context in patches:
            stack.enter_context(context)
        await webhooks._receive_tracker_intake(
            session=session,
            system_session=MagicMock(),
            principal=None,
            trigger_id=trigger.id,
            provider="github",
            request=MagicMock(),
            raw_body=b"{}",
            raw_payload={},
            headers={},
            state=state,
        )
    return state, paused_writer


async def test_intake_catches_a_refusal_so_the_event_commits() -> None:
    state, _writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(side_effect=TrackerAuthError("signature mismatch")),
    )

    assert isinstance(state.refusal, TrackerAuthError)
    assert state.refusal.status_code == 401
    assert state.run is None


async def test_intake_catches_a_duplicate_delivery() -> None:
    state, _writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(side_effect=DuplicateWebhookError("dedup-hash")),
    )

    assert state.duplicate is True
    assert state.run is None


async def test_intake_records_a_paused_delivery() -> None:
    state, writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(),
        resumable_error=webhooks.TriggersPausedError(),
    )

    assert state.paused_ack == {"run_id": None, "status": "paused"}
    assert state.run is None
    assert writer.await_count == 1


async def test_intake_sets_the_run_on_success() -> None:
    run = MagicMock()
    run.id = uuid.uuid4()
    event = MagicMock()
    payload: dict[str, Any] = {"ticket_id": "acme/repo#1"}

    state, _writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(return_value=(run, event, payload)),
    )

    assert state.run is run
    assert state.refusal is None
    assert state.duplicate is False
