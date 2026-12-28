"""Route-level unit tests for the tracker intake's transaction boundaries (FAR-2960).

The engine writes the refusal / duplicate / paused event INSIDE the request
transaction; ``_receive_tracker_intake`` must catch the typed error there (so the
commit survives) and hand the outcome to the route afterwards. These tests prove
that contract without a database.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError

from farna.api.routes import webhooks
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core.trigger_engine import DuplicateWebhookError, WorkItemRefsRequiredHTTPError
from farna.core.trigger_engine.pre_guardrail import GuardrailBlockedAtIntakeError
from farna.core.trigger_engine.tracker_intake import TrackerAuthError, TrackerPayloadError
from farna.db.models.trigger import Trigger
from farna.ports import UnboundSlotError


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
    auth_error: Exception | None = None,
    resumable_error: Exception | None = None,
    parse_error: Exception | None = None,
) -> tuple[webhooks._TrackerState, AsyncMock]:
    session = MagicMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    state = webhooks._TrackerState()
    paused_writer = AsyncMock()
    request = MagicMock()
    request.json = AsyncMock(return_value={}) if parse_error is None else AsyncMock(side_effect=parse_error)

    patches = [
        patch("farna.api.routes.webhooks.load_trigger_and_org_global", new=AsyncMock(return_value=(trigger, org_id))),
        patch("farna.api.routes.webhooks._bind_webhook_org_context", new=MagicMock()),
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.set_rls_execution_context", new=AsyncMock()),
        patch.object(
            webhooks._trigger_engine,
            "_authenticate_tracker_or_refuse",
            new=AsyncMock(side_effect=auth_error),
        ),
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
            request=request,
            raw_body=b"{}",
            headers={},
            state=state,
        )
    return state, paused_writer


async def test_intake_catches_a_refusal_so_the_event_commits() -> None:
    state, _writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(),
        auth_error=TrackerAuthError("signature mismatch"),
    )

    assert isinstance(state.refusal, TrackerAuthError)
    assert state.refusal.status_code == 401
    assert state.run is None
    assert state.authenticated is False


async def test_intake_authenticates_before_parsing_and_pausing() -> None:
    """An auth failure is answered before parse and pause work (FAR-2960 review).

    A malformed, unauthenticated body must not commit a parse_failed event and an
    unauthenticated caller to a paused org must not receive a paused ack.
    """
    recorder = AsyncMock()
    resumable = AsyncMock()
    with (
        patch.object(webhooks._trigger_engine, "record_tracker_refusal", new=recorder),
        patch("farna.api.routes.webhooks.ensure_triggers_resumable", new=resumable),
    ):
        state, writer = await _run_intake(
            trigger=_trigger(),
            org_id=uuid.uuid4(),
            engine=AsyncMock(),
            auth_error=TrackerAuthError("missing signature"),
            parse_error=ValueError("not json"),
        )

    assert isinstance(state.refusal, TrackerAuthError)
    assert state.authenticated is False
    recorder.assert_not_awaited()
    resumable.assert_not_awaited()
    writer.assert_not_awaited()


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


async def test_intake_records_a_parse_failure_in_the_transaction() -> None:
    """A malformed body is recorded as a parse_failed event, not dropped.

    The parse now runs INSIDE the transaction, so the refusal event commits and
    the route answers 400 with the event log intact (FAR-2960 review).
    """
    recorder = AsyncMock()
    with patch.object(webhooks._trigger_engine, "record_tracker_refusal", new=recorder):
        state, _writer = await _run_intake(
            trigger=_trigger(),
            org_id=uuid.uuid4(),
            engine=AsyncMock(),
            parse_error=ValueError("not json"),
        )

    assert isinstance(state.refusal, TrackerPayloadError)
    assert state.refusal.status_code == 400
    assert state.run is None
    recorder.assert_awaited_once()
    assert recorder.call_args.kwargs["result"] == "parse_failed"


async def test_intake_records_a_guardrail_block_so_it_commits() -> None:
    """A pre-trigger guardrail block is caught in-transaction so it commits."""
    state, _writer = await _run_intake(
        trigger=_trigger(),
        org_id=uuid.uuid4(),
        engine=AsyncMock(side_effect=GuardrailBlockedAtIntakeError("blocked at intake")),
    )

    assert state.guardrail_block_detail == "blocked at intake"
    assert state.run is None
    assert state.refusal is None


# ---------------------------------------------------------------------------
# Route-body tests: exercise ``receive_tracker_event`` itself (the transaction
# and outcome mapping), not just the ``_receive_tracker_intake`` helper. The
# intake is patched to drive each post-transaction branch.
# ---------------------------------------------------------------------------


class _AsyncCM:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _request(payload: dict[str, Any] | None = None) -> MagicMock:
    request = MagicMock()
    request.body = AsyncMock(return_value=b"{}")
    request.json = AsyncMock(return_value=payload if payload is not None else {})
    request.headers = {}
    request.state = MagicMock()
    return request


def _session() -> MagicMock:
    session = MagicMock()
    session.begin = MagicMock(return_value=_AsyncCM())
    return session


async def _call_route(
    intake: Any,
    *,
    request: MagicMock | None = None,
    session: MagicMock | None = None,
) -> tuple[Any, MagicMock, MagicMock]:
    request = request or _request()
    session = session or _session()
    background = MagicMock()
    bind = MagicMock()
    with (
        patch("farna.api.routes.webhooks._receive_tracker_intake", new=intake),
        patch("farna.api.routes.webhooks.system_engine_is_fallback", return_value=False),
        patch("farna.api.routes.webhooks.bind_audit_actor_source", new=bind),
    ):
        result = await webhooks.receive_tracker_event(
            uuid.uuid4(),
            "github",
            request,
            background,
            session=session,
            system_session=MagicMock(),
            principal=None,
            _engine=MagicMock(),
        )
    return result, background, bind


def _run(error_code: str | None = None) -> MagicMock:
    run = MagicMock()
    run.id = uuid.uuid4()
    run.error_code = error_code
    return run


async def test_route_promotes_actor_source_and_dispatches_on_accept() -> None:
    run = _run()

    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].run = run
        kwargs["state"].org_id = uuid.uuid4()

    result, background, bind = await _call_route(_intake)

    assert result.status == "accepted"
    assert result.run_id == run.id
    bind.assert_called_once()
    assert bind.call_args.args[1] == "signature_verified"
    background.add_task.assert_called_once()


async def test_route_promotes_actor_source_on_duplicate() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].duplicate = True

    result, background, bind = await _call_route(_intake)

    assert result.status == "duplicate"
    assert result.run_id is None
    bind.assert_called_once()
    assert bind.call_args.args[1] == "signature_verified"
    background.add_task.assert_not_called()


async def test_route_does_not_promote_on_unauthenticated_paused() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].paused_ack = {"run_id": None, "status": "paused"}

    result, _background, bind = await _call_route(_intake)

    assert result.status == "paused"
    bind.assert_not_called()


async def test_route_promotes_on_authenticated_paused_delivery() -> None:
    """A signed delivery to a paused org is attributed to a verified signature.

    Auth runs before the pause check (FAR-2960 review), so a paused ack that
    passed authentication carries ``signature_verified`` provenance rather than
    the default unauthenticated actor source.
    """

    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].authenticated = True
        kwargs["state"].paused_ack = {"run_id": None, "status": "paused"}

    result, _background, bind = await _call_route(_intake)

    assert result.status == "paused"
    bind.assert_called_once()
    assert bind.call_args.args[1] == "signature_verified"


async def test_route_answers_422_without_dispatch_for_guardrail_blocked_run() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].run = _run(error_code="check_blocked")
        kwargs["state"].org_id = uuid.uuid4()

    with pytest.raises(webhooks.HTTPException) as excinfo:
        await _call_route(_intake)

    assert excinfo.value.status_code == 422


async def test_route_answers_400_for_an_intake_guardrail_block() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].guardrail_block_detail = "blocked at intake"
        kwargs["state"].org_id = uuid.uuid4()

    with pytest.raises(webhooks.HTTPException) as excinfo:
        await _call_route(_intake)

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "blocked at intake"


async def test_route_rerecords_required_refs_refusal() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = uuid.uuid4()
        raise WorkItemRefsRequiredHTTPError(uuid.uuid4())

    recorder = AsyncMock()
    with (
        patch("farna.api.routes.webhooks._record_rejected_delivery", new=recorder),
        pytest.raises(webhooks.HTTPException) as excinfo,
    ):
        await _call_route(_intake)

    assert excinfo.value.status_code == 422
    recorder.assert_awaited_once()
    assert recorder.call_args.kwargs["kind"] == "required_refs_missing"


async def test_route_maps_db_programming_error_to_501() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = uuid.uuid4()
        raise ProgrammingError("stmt", {}, Exception("orig"))

    with pytest.raises(webhooks.HTTPException) as excinfo:
        await _call_route(_intake)

    assert excinfo.value.status_code == 501


async def test_route_passes_http_exception_through() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = uuid.uuid4()
        raise webhooks.HTTPException(status_code=503, detail="snapshot unavailable")

    with pytest.raises(webhooks.HTTPException) as excinfo:
        await _call_route(_intake)

    assert excinfo.value.status_code == 503


async def test_route_records_snapshot_mismatch_refusal_and_returns_409() -> None:
    from farna.core.exceptions import SnapshotPipelineMismatchError

    org_id = uuid.uuid4()

    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = org_id
        raise SnapshotPipelineMismatchError(pipeline_id=uuid.uuid4())

    recorder = AsyncMock()
    with (
        patch("farna.api.routes.webhooks._record_refused_delivery", new=recorder),
        pytest.raises(webhooks.HTTPException) as excinfo,
    ):
        await _call_route(_intake)

    assert excinfo.value.status_code == 409
    recorder.assert_awaited_once()
    assert recorder.call_args.kwargs["validation_result"] == "validation_failed"
    assert recorder.call_args.kwargs["org_id"] == org_id


async def test_route_maps_unexpected_error_to_500() -> None:
    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = uuid.uuid4()
        raise RuntimeError("boom")

    with pytest.raises(webhooks.HTTPException) as excinfo:
        await _call_route(_intake)

    assert excinfo.value.status_code == 500


async def test_run_tracker_intake_unbound_slot_returns_409_naming_slot_and_requirement() -> None:
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider")
    session = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    with (
        patch("farna.api.routes.webhooks._receive_tracker_intake", AsyncMock(side_effect=error)),
        pytest.raises(HTTPException) as exc_info,
    ):
        await webhooks._run_tracker_intake(
            session=session,
            system_session=MagicMock(),
            principal=None,
            trigger_id=uuid.uuid4(),
            provider="github",
            request=MagicMock(),
            raw_body=b"{}",
            headers={},
            state=webhooks._TrackerState(),
        )

    assert exc_info.value.status_code == 409
    assert error.slot in exc_info.value.detail
    assert error.requirement in exc_info.value.detail


async def test_route_rerecords_budget_reservation_refusal() -> None:
    from farna.core.trigger_engine import BudgetReservationHTTPError

    detail = {"error": "budget.reservation_exceeded", "scope": "organisation", "detail": "budget reservation exceeded: scope=organisation"}

    async def _intake(**kwargs: Any) -> None:
        kwargs["state"].org_id = uuid.uuid4()
        raise BudgetReservationHTTPError(detail)

    recorder = AsyncMock()
    with (
        patch("farna.api.routes.webhooks._record_rejected_delivery", new=recorder),
        pytest.raises(webhooks.HTTPException) as excinfo,
    ):
        await _call_route(_intake)

    assert excinfo.value.status_code == 409
    recorder.assert_awaited_once()
    assert recorder.call_args.kwargs["kind"] == "budget_reservation"


def test_budget_refusal_error_detail_falls_back_when_payload_lacks_detail() -> None:
    from farna.core.trigger_engine import BudgetReservationHTTPError
    from farna.db.crud.daily_run_count import BUDGET_RESERVATION_REFUSAL_ERROR_DETAIL

    exc = BudgetReservationHTTPError({"error": "budget.reservation_exceeded"})

    detail = webhooks._budget_refusal_error_detail(exc)

    assert detail == BUDGET_RESERVATION_REFUSAL_ERROR_DETAIL
