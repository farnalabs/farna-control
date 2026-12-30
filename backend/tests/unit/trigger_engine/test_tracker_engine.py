"""Unit tests for ``TriggerEngine.handle_tracker_event`` (FAR-2960).

Uses a mocked ``AsyncSession`` (no database) to prove the engine wiring: each
provider starts a run with the canonical ticket id and work-item ref, the run
carries the ticket as its input contract and work-item anchor, the
``tracker`` intake wiring: each provider starts a run with the canonical ticket
id and work-item ref, the run carries the ticket as its input contract and
work-item anchor, the ``webhook`` TriggerEvent records the outcome, a replayed
delivery is deduplicated, and every refusal (auth / unparseable /
non-actionable / provider mismatch) is recorded with its reason.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core.trigger_engine import DuplicateWebhookError, TriggerEngine
from farna.core.trigger_engine.tracker_intake import (
    TrackerAuthError,
    TrackerEventNotActionableError,
    TrackerPayloadError,
)
from farna.db.lifecycle_refs import canonical_work_item_id
from farna.db.models.trigger import Trigger
from farna.db.models.trigger_event import TriggerEvent
from farna.ports import UnboundSlotError

_SECRET = "provider-secret"
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")


def _sign_prefixed(body: bytes) -> str:
    return "sha256=" + hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _sign_bare(body: bytes) -> str:
    return hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _make_trigger(provider: str | None) -> MagicMock:
    trigger = MagicMock(spec=Trigger)
    trigger.id = uuid.uuid4()
    trigger.pipeline_id = uuid.uuid4()
    trigger.organisation_id = _ORG_ID
    trigger.active = True
    trigger.max_concurrent_runs = 5
    trigger.last_fired_at = None
    config: dict[str, Any] = {"hmac_secret": _SECRET}
    if provider is not None:
        config["tracker_provider"] = provider
    trigger.config_json = config
    return trigger


def _make_session(trigger: MagicMock, *, dedup_exists: bool = False) -> AsyncMock:
    session = AsyncMock()
    trigger_result = MagicMock()
    trigger_result.scalar_one_or_none.return_value = trigger
    dedup_result = MagicMock()
    dedup_result.scalar_one_or_none.return_value = MagicMock() if dedup_exists else None
    generic = MagicMock()

    async def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        statement = str(stmt)
        if "FROM triggers" in statement:
            return trigger_result
        if "FROM webhook_dedup_hashes" in statement and statement.lstrip().upper().startswith("SELECT"):
            return dedup_result
        return generic

    session.execute = _execute
    session.add = MagicMock()
    session.flush = AsyncMock()
    nested = AsyncMock()
    nested.__aenter__ = AsyncMock(return_value=None)
    nested.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=nested)
    return session


def _added_events(session: AsyncMock) -> list[TriggerEvent]:
    return [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], TriggerEvent)]


class _Delivery:
    """One signed tracker delivery for a provider."""

    def __init__(self, provider: str, body: bytes, headers: dict[str, str], payload: dict[str, Any], ticket: str, kind: str) -> None:
        self.provider = provider
        self.body = body
        self.headers = headers
        self.payload = payload
        self.ticket = ticket
        self.kind = kind


def _github_delivery(*, action: str = "opened", number: int = 42) -> _Delivery:
    body = f'{{"action":"{action}","issue":{{"number":{number}}}}}'.encode()
    return _Delivery(
        provider="github",
        body=body,
        headers={
            "x-github-event": "issues",
            "x-github-delivery": "delivery-gh-1",
            "x-hub-signature-256": _sign_prefixed(body),
        },
        payload={
            "action": action,
            "issue": {"number": number, "title": "Bug", "html_url": "https://github.com/acme/repo/issues/42"},
            "repository": {"full_name": "acme/repo"},
        },
        ticket="acme/repo#42",
        kind="github_issue",
    )


def _linear_delivery(*, action: str = "update") -> _Delivery:
    body = f'{{"type":"Issue","action":"{action}","data":{{"identifier":"far 123"}}}}'.encode()
    return _Delivery(
        provider="linear",
        body=body,
        headers={"linear-delivery": "delivery-linear-1", "linear-signature": _sign_bare(body)},
        payload={"type": "Issue", "action": action, "data": {"identifier": "far 123", "state": {"name": "Todo"}}},
        ticket="FAR-123",
        kind="linear",
    )


def _jira_delivery() -> _Delivery:
    body = b'{"webhookEvent":"jira:issue_created"}'
    return _Delivery(
        provider="jira",
        body=body,
        headers={"x-atlassian-webhook-identifier": "delivery-jira-1", "x-hub-signature": _sign_prefixed(body)},
        payload={"webhookEvent": "jira:issue_created", "issue": {"key": "proj-9"}},
        ticket="PROJ-9",
        kind="jira",
    )


_DELIVERIES = [_github_delivery(), _linear_delivery(), _jira_delivery()]


async def _call(
    engine: TriggerEngine,
    session: AsyncMock,
    trigger: MagicMock,
    delivery: _Delivery,
    *,
    provider: str | None = None,
    create_snapshot: AsyncMock | None = None,
) -> tuple[Any, TriggerEvent, dict[str, Any]]:
    if create_snapshot is None:
        create_snapshot = AsyncMock(return_value=_snapshot())
    return await engine.handle_tracker_event(
        session,
        trigger_id=trigger.id,
        org_id=_ORG_ID,
        provider=provider if provider is not None else delivery.provider,
        headers=delivery.headers,
        raw_body=delivery.body,
        raw_payload=delivery.payload,
        create_snapshot=create_snapshot,
    )


def _snapshot() -> MagicMock:
    snapshot = MagicMock()
    snapshot.id = _SNAPSHOT_ID
    return snapshot


def _fake_guardrail(session: Any, *, raw_payload: dict[str, Any], **_: Any) -> tuple[dict[str, Any], str, list[Any]]:
    """Pass the delivery through unchanged (no configured guardrail fires)."""
    return raw_payload, "canonical-hash", []


@contextmanager
def _patched_engine(create_run: AsyncMock) -> Iterator[None]:
    """Patch the run-admission seams so the test exercises only the tracker logic."""
    with (
        patch.object(TriggerEngine, "_acquire_trigger_lock", new=AsyncMock()),
        patch.object(TriggerEngine, "_release_trigger_lock", new=AsyncMock()),
        patch.object(TriggerEngine, "_enforce_concurrency_limit", new=AsyncMock()),
        patch.object(TriggerEngine, "_resolve_webhook_hmac_secret", new=AsyncMock(return_value=_SECRET)),
        patch.object(TriggerEngine, "_run_pre_trigger_guardrail", new=AsyncMock(side_effect=_fake_guardrail)),
        patch("farna.core.trigger_engine.create_run", new=create_run),
    ):
        yield


@pytest.mark.parametrize("delivery", _DELIVERIES, ids=[d.provider for d in _DELIVERIES])
async def test_each_provider_starts_a_run_with_ticket_and_ref(delivery: _Delivery) -> None:
    trigger = _make_trigger(delivery.provider)
    session = _make_session(trigger)
    run = MagicMock()
    run.id = uuid.uuid4()
    create_run = AsyncMock(return_value=run)

    with _patched_engine(create_run):
        result_run, event, input_payload = await _call(TriggerEngine(), session, trigger, delivery)

    assert result_run is run
    kwargs = create_run.await_args.kwargs
    assert kwargs["trigger_type"] == "webhook"
    assert kwargs["trigger_id"] == trigger.id
    assert kwargs["pipeline_id"] == trigger.pipeline_id
    assert kwargs["input_payload"]["ticket_id"] == delivery.ticket
    assert kwargs["work_item_refs"] == [{"kind": delivery.kind, "ref": delivery.ticket, "source": "derived"}]
    assert kwargs["work_item_id"] == canonical_work_item_id(_ORG_ID, delivery.kind, delivery.ticket)
    assert input_payload["tracker_event"]["provider"] == delivery.provider

    assert event.validation_result == "accepted"
    assert event.trigger_type == "webhook"
    assert event.run_id == run.id

    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "accepted"
    assert trigger.last_fired_at is not None


async def test_replayed_delivery_is_deduplicated_not_run() -> None:
    delivery = _github_delivery()
    trigger = _make_trigger("github")
    session = _make_session(trigger, dedup_exists=True)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(DuplicateWebhookError):
        await _call(TriggerEngine(), session, trigger, delivery)

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "deduplicated"
    assert events[0].trigger_type == "webhook"


async def test_unauthenticated_delivery_is_refused_and_recorded() -> None:
    delivery = _github_delivery()
    delivery.headers.pop("x-hub-signature-256")
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerAuthError):
        await _call(TriggerEngine(), session, trigger, delivery)

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "hmac_failed"
    assert events[0].error_detail


async def test_non_actionable_event_is_refused_and_recorded() -> None:
    delivery = _github_delivery(action="closed")
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerEventNotActionableError):
        await _call(TriggerEngine(), session, trigger, delivery)

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "event_type_not_accepted"


async def test_unparseable_event_is_refused_and_recorded() -> None:
    delivery = _github_delivery()
    delivery.payload = {"action": "opened", "issue": {}, "repository": {"full_name": "acme/repo"}}
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerPayloadError):
        await _call(TriggerEngine(), session, trigger, delivery)

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "parse_failed"


async def test_provider_mismatch_is_refused_and_recorded() -> None:
    delivery = _github_delivery()
    trigger = _make_trigger("linear")
    session = _make_session(trigger)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerEventNotActionableError):
        await _call(TriggerEngine(), session, trigger, delivery, provider="github")

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "event_type_not_accepted"


async def test_trigger_without_tracker_provider_is_refused_and_recorded() -> None:
    delivery = _linear_delivery()
    trigger = _make_trigger(None)
    session = _make_session(trigger)
    create_run = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerEventNotActionableError):
        await _call(TriggerEngine(), session, trigger, delivery)

    create_run.assert_not_awaited()
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "event_type_not_accepted"


async def test_refused_delivery_does_not_create_snapshot() -> None:
    """An unauthenticated delivery never performs durable snapshot work.

    The snapshot used to be created before authentication, so a refusal commit
    persisted it (FAR-2960 review). It is now created only after auth + dedup.
    """
    delivery = _github_delivery()
    delivery.headers.pop("x-hub-signature-256")
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    create_run = AsyncMock()
    create_snapshot = AsyncMock()

    with _patched_engine(create_run), pytest.raises(TrackerAuthError):
        await _call(TriggerEngine(), session, trigger, delivery, create_snapshot=create_snapshot)

    create_run.assert_not_awaited()
    create_snapshot.assert_not_awaited()


async def test_replayed_delivery_does_not_create_snapshot() -> None:
    """A deduplicated delivery never creates a snapshot."""
    delivery = _github_delivery()
    trigger = _make_trigger("github")
    session = _make_session(trigger, dedup_exists=True)
    create_run = AsyncMock()
    create_snapshot = AsyncMock()

    with _patched_engine(create_run), pytest.raises(DuplicateWebhookError):
        await _call(TriggerEngine(), session, trigger, delivery, create_snapshot=create_snapshot)

    create_run.assert_not_awaited()
    create_snapshot.assert_not_awaited()


async def test_accepted_delivery_creates_the_snapshot_once() -> None:
    """An accepted delivery creates exactly one snapshot, after dedup."""
    delivery = _github_delivery()
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    run = MagicMock()
    run.id = uuid.uuid4()
    create_run = AsyncMock(return_value=run)
    create_snapshot = AsyncMock(return_value=_snapshot())

    with _patched_engine(create_run):
        await _call(TriggerEngine(), session, trigger, delivery, create_snapshot=create_snapshot)

    create_snapshot.assert_awaited_once()
    assert create_run.await_args.kwargs["snapshot_id"] == _SNAPSHOT_ID


async def test_a_guardrail_block_refuses_before_dedup_and_snapshot() -> None:
    """A block-action guardrail rejects the delivery before dedup and snapshot."""
    from farna.core.trigger_engine.pre_guardrail import GuardrailBlockedAtIntakeError

    delivery = _github_delivery()
    trigger = _make_trigger("github")
    session = _make_session(trigger)
    create_run = AsyncMock()
    create_snapshot = AsyncMock()

    def _block(session: Any, *, raw_payload: dict[str, Any], **_: Any) -> tuple[dict[str, Any], str, list[Any]]:
        raise GuardrailBlockedAtIntakeError("payload blocked at intake")

    with (
        _patched_engine(create_run),
        patch.object(TriggerEngine, "_run_pre_trigger_guardrail", new=AsyncMock(side_effect=_block)),
        pytest.raises(GuardrailBlockedAtIntakeError),
    ):
        await _call(TriggerEngine(), session, trigger, delivery, create_snapshot=create_snapshot)

    create_run.assert_not_awaited()
    create_snapshot.assert_not_awaited()


async def test_tracker_create_run_unbound_slot_propagates_named_refusal() -> None:
    delivery = _github_delivery()
    trigger = _make_trigger(delivery.provider)
    session = _make_session(trigger)
    error = UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider")
    create_run = AsyncMock(side_effect=error)

    with _patched_engine(create_run), pytest.raises(UnboundSlotError) as exc_info:
        await _call(TriggerEngine(), session, trigger, delivery)

    assert exc_info.value.slot == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.slot
    assert exc_info.value.requirement == EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT.requirement
    assert not _added_events(session)


@pytest.mark.parametrize(
    ("trigger_type", "trigger_logical_type", "alert_provider", "expected"),
    [
        ("agent_signal", "webhook", None, "agent_signal"),
        (None, "webhook", None, "webhook"),
        (None, "observability_alert", "sentry", "observability_alert"),
        ("observability_alert", "observability_alert", "datadog", "observability_alert"),
    ],
)
async def test_log_event_resolves_trigger_type(
    trigger_type: str | None,
    trigger_logical_type: str,
    alert_provider: str | None,
    expected: str,
) -> None:
    trigger = SimpleNamespace(id=uuid.uuid4(), trigger_type=trigger_logical_type, alert_provider=alert_provider)
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    event = await TriggerEngine()._log_event(
        session,
        trigger=trigger,
        org_id=_ORG_ID,
        payload_hash="hash",
        result="accepted",
        trigger_type=trigger_type,
    )

    assert event.trigger_type == expected
    if expected == "observability_alert":
        assert event.stored_trigger_type == "webhook"
        assert event.alert_provider == alert_provider
    else:
        assert event.stored_trigger_type == expected
    session.add.assert_called_once_with(event)
    session.flush.assert_awaited_once()


async def test_tracker_delivery_budget_reservation_refusal_records_event_and_raises_409() -> None:
    from datetime import date
    from decimal import Decimal

    from farna.core.trigger_engine import BudgetReservationHTTPError
    from farna.db.crud.daily_run_count import BudgetReservationExceededError

    delivery = _github_delivery()
    trigger = _make_trigger(delivery.provider)
    session = _make_session(trigger)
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

    with _patched_engine(create_run), pytest.raises(BudgetReservationHTTPError) as raised:
        await _call(TriggerEngine(), session, trigger, delivery)

    assert raised.value.status_code == 409
    assert raised.value.detail_payload["error"] == "budget.reservation_exceeded"
    events = _added_events(session)
    assert len(events) == 1
    assert events[0].validation_result == "spend_limit_reached"
    assert "scope=organisation" in events[0].error_detail
