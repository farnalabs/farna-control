"""Route-level tests for observability alert webhook delivery (FAR-59).

Proves the existing webhook route branches to the connector-authenticated
observability-alert intake for an ``observability_alert`` trigger, starts a run
for a valid delivery, answers 401 with no run for a bad signature, and leaves
plain webhook triggers on the generic HMAC path.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context, get_system_db_session
from farna.api.main import app
from farna.api.routes.webhooks import _create_observability_snapshot
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.environment_profile_pinning import EnvironmentProfileBindingError
from farna.core.exceptions import TriggersPausedError
from farna.core.trigger_engine import DuplicateWebhookError, EventNotAcceptedError
from farna.core.trigger_engine.observability_alert import (
    ObservabilityAlertConfigError,
    ObservabilityAlertPayloadError,
    ObservabilityAlertSignatureError,
)
from farna.core.trigger_engine.pre_guardrail import GuardrailBlockedAtIntakeError
from farna.db.models.trigger_event import TriggerEvent
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session, configure_rls_preamble

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TRIGGER_ID = uuid.uuid4()
_RUN_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _stub_audit_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    nested_cm = AsyncMock()
    nested_cm.__aenter__ = AsyncMock(return_value=None)
    nested_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=nested_cm)

    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncMock, None]:
        yield session

    monkeypatch.setattr("farna.core.audit_coverage._shared_session_factory", lambda: _factory)


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="testpass",
    )


def _make_trigger(
    *,
    trigger_type: str = "observability_alert",
    alert_provider: str | None = "sentry",
    config_json: dict[str, Any] | None = None,
) -> MagicMock:
    trigger = MagicMock()
    trigger.id = _TRIGGER_ID
    trigger.pipeline_id = uuid.uuid4()
    trigger.organisation_id = _ORG_ID
    trigger.active = True
    trigger.trigger_type = trigger_type
    trigger.alert_provider = alert_provider
    trigger.config_json = config_json if config_json is not None else {"connector_instance_id": str(uuid.uuid4())}
    return trigger


def _make_session(trigger: MagicMock) -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    result = MagicMock()
    result.scalar_one_or_none.return_value = trigger
    session.execute = AsyncMock(return_value=result)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


def _make_system_session(trigger: MagicMock) -> AsyncMock:
    session = AsyncMock()
    configure_rls_preamble(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    result = MagicMock()
    result.scalar_one_or_none.return_value = trigger
    session.execute = AsyncMock(return_value=result)
    return session


def _sentry_body() -> dict[str, Any]:
    return {
        "action": "triggered",
        "data": {"event": {"event_id": "evt-1", "issue_id": "group-1", "level": "error", "title": "Boom"}},
    }


@pytest.fixture
def setup_client() -> Generator[Any, None, None]:
    def _build(trigger: MagicMock) -> tuple[TestClient, AsyncMock]:
        app_session = _make_session(trigger)
        system_session = _make_system_session(trigger)

        async def override_app() -> AsyncGenerator[AsyncMock, None]:
            yield app_session

        async def override_system() -> AsyncGenerator[AsyncMock, None]:
            yield system_session

        app.dependency_overrides[get_settings] = _make_settings
        app.dependency_overrides[get_db_session] = override_app
        app.dependency_overrides[get_system_db_session] = override_system
        app.dependency_overrides[_get_engine] = lambda: MagicMock()
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
            username="testuser",
            organisation_id=_ORG_ID,
            account_id=_USER_ID,
            org_role="admin",
        )
        mock_plan = MagicMock()
        mock_plan.feature_enabled.return_value = True
        app.dependency_overrides[get_plan_context] = lambda: mock_plan
        return TestClient(app), app_session

    yield _build
    app.dependency_overrides.clear()


def test_observability_sentry_webhook_starts_run(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    run = SimpleNamespace(id=_RUN_ID, error_code=None)
    handle = AsyncMock(return_value=(run, MagicMock(), {"error_group": "group-1"}))
    authenticate = AsyncMock()
    verify_generic = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks._verify_webhook_auth", new=verify_generic),
        patch("farna.api.routes.webhooks.dispatch_run", new=AsyncMock(return_value=("enqueued", "job-1"))),
    ):
        resp = client.post(
            f"/api/v1/triggers/{_TRIGGER_ID}/webhook",
            json=_sentry_body(),
            headers={"Sentry-Hook-Signature": "whatever"},
        )

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["run_id"] == str(_RUN_ID)
    authenticate.assert_awaited_once()
    handle.assert_awaited_once()
    assert handle.call_args.kwargs["provider"] == "sentry"
    assert handle.call_args.kwargs["pre_authenticated"] is True
    # The observability branch runs BEFORE the generic HMAC path.
    verify_generic.assert_not_awaited()


def test_observability_invalid_signature_returns_401_and_no_run(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, session = setup_client(trigger)
    authenticate = AsyncMock(side_effect=ObservabilityAlertSignatureError("observability alert payload signature is missing or invalid"))
    handle = AsyncMock()
    dispatch = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks.dispatch_run", new=dispatch),
    ):
        resp = client.post(
            f"/api/v1/triggers/{_TRIGGER_ID}/webhook",
            json=_sentry_body(),
            headers={"Sentry-Hook-Signature": "invalid"},
        )

    assert resp.status_code == 401
    assert resp.json()["detail"] == "observability alert payload signature is missing or invalid"
    handle.assert_not_awaited()
    dispatch.assert_not_awaited()
    added_events = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], TriggerEvent)]
    assert len(added_events) == 1
    assert added_events[0].validation_result == "hmac_failed"
    assert added_events[0].trigger_type == "webhook"


def test_observability_config_error_returns_400(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    authenticate = AsyncMock(side_effect=ObservabilityAlertConfigError("connector credentials are missing 'token'"))
    handle = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json=_sentry_body())

    assert resp.status_code == 400
    assert "missing" in resp.json()["detail"]
    handle.assert_not_awaited()


def test_observability_payload_error_returns_400(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    authenticate = AsyncMock()
    handle = AsyncMock(side_effect=ObservabilityAlertPayloadError("Sentry alert payload is missing an error group"))
    dispatch = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks.dispatch_run", new=dispatch),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json={"action": "triggered"})

    assert resp.status_code == 400
    assert "error group" in resp.json()["detail"]
    dispatch.assert_not_awaited()


def test_observability_paused_org_returns_paused(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, session = setup_client(trigger)
    authenticate = AsyncMock()
    handle = AsyncMock(side_effect=TriggersPausedError())

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json=_sentry_body())

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "paused"
    assert body["run_id"] is None
    added_events = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], TriggerEvent)]
    assert len(added_events) == 1
    assert added_events[0].validation_result == "paused"


def test_plain_webhook_trigger_stays_on_generic_hmac_path(setup_client: Any) -> None:
    trigger = _make_trigger(trigger_type="webhook", alert_provider=None, config_json={})
    client, _session = setup_client(trigger)
    run = SimpleNamespace(id=_RUN_ID, error_code=None)
    verify_generic = AsyncMock(return_value=False)
    handle_generic = AsyncMock(return_value=(run, MagicMock(), {}))
    observability_auth = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=observability_auth),
        patch("farna.api.routes.webhooks._verify_webhook_auth", new=verify_generic),
        patch("farna.api.routes.webhooks._trigger_engine.handle_webhook", new=handle_generic),
        patch("farna.api.routes.webhooks.ensure_triggers_resumable", new=AsyncMock()),
        patch("farna.api.routes.webhooks.pipeline_snapshot.create_snapshot_from_live_graph", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))),
        patch("farna.api.routes.webhooks.dispatch_run", new=AsyncMock(return_value=("enqueued", "job-1"))),
    ):
        resp = client.post(
            f"/api/v1/triggers/{_TRIGGER_ID}/webhook",
            json={"event": "test"},
            headers={"X-Farna-Control-Timestamp": "1700000000"},
        )

    assert resp.status_code == 202
    verify_generic.assert_awaited_once()
    handle_generic.assert_awaited_once()
    observability_auth.assert_not_awaited()


async def test_create_observability_snapshot_returns_snapshot() -> None:
    snapshot = SimpleNamespace(id=uuid.uuid4())

    with patch(
        "farna.api.routes.webhooks.pipeline_snapshot.create_snapshot_from_live_graph",
        new=AsyncMock(return_value=snapshot),
    ):
        result = await _create_observability_snapshot(AsyncMock(), uuid.uuid4())

    assert result is snapshot


async def test_create_observability_snapshot_none_returns_500() -> None:
    with (
        patch(
            "farna.api.routes.webhooks.pipeline_snapshot.create_snapshot_from_live_graph",
            new=AsyncMock(return_value=None),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _create_observability_snapshot(AsyncMock(), uuid.uuid4())

    assert exc_info.value.status_code == 500


async def test_create_observability_snapshot_binding_error_returns_422() -> None:
    error = EnvironmentProfileBindingError("node profile missing", error_code="node_environment_profile_invalid")
    with (
        patch(
            "farna.api.routes.webhooks.pipeline_snapshot.create_snapshot_from_live_graph",
            new=AsyncMock(side_effect=error),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _create_observability_snapshot(AsyncMock(), uuid.uuid4())

    assert exc_info.value.status_code == 422
    assert "node_environment_profile_invalid" in exc_info.value.detail


def test_observability_duplicate_delivery_returns_400_and_no_dispatch(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    authenticate = AsyncMock()
    handle = AsyncMock(side_effect=DuplicateWebhookError("dedup-hash"))
    dispatch = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks.dispatch_run", new=dispatch),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json=_sentry_body())

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Duplicate webhook payload"
    dispatch.assert_not_awaited()


def test_observability_guardrail_block_returns_400_and_no_dispatch(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    authenticate = AsyncMock()
    handle = AsyncMock(side_effect=GuardrailBlockedAtIntakeError("blocked by guardrail", guardrail_name="g"))
    dispatch = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks.dispatch_run", new=dispatch),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json=_sentry_body())

    assert resp.status_code == 400
    assert resp.json()["detail"] == "blocked by guardrail"
    dispatch.assert_not_awaited()


def test_observability_event_not_accepted_returns_400_and_no_dispatch(setup_client: Any) -> None:
    trigger = _make_trigger()
    client, _session = setup_client(trigger)
    authenticate = AsyncMock()
    handle = AsyncMock(side_effect=EventNotAcceptedError(_TRIGGER_ID, reason="not accepted"))
    dispatch = AsyncMock()

    with (
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=authenticate),
        patch("farna.api.routes.webhooks.handle_observability_alert", new=handle),
        patch("farna.api.routes.webhooks.dispatch_run", new=dispatch),
    ):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/webhook", json=_sentry_body())

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Event type not accepted by trigger configuration"
    dispatch.assert_not_awaited()


async def test_replay_intake_rejects_observability_alert_trigger() -> None:
    from farna.api.routes import webhooks

    trigger = _make_trigger()
    with (
        patch("farna.api.routes.webhooks.load_trigger_and_org_global", new=AsyncMock(return_value=(trigger, _ORG_ID))),
        patch("farna.api.routes.webhooks._bind_webhook_org_context"),
        patch("farna.api.routes.webhooks.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.webhooks.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await webhooks._replay_webhook_intake(
            session=AsyncMock(),
            system_session=AsyncMock(),
            principal=None,
            trigger_id=_TRIGGER_ID,
            event_id=uuid.uuid4(),
            request=MagicMock(),
            state=webhooks._WebhookState(),
        )

    assert exc_info.value.status_code == 400
    assert "replay" in exc_info.value.detail


async def test_observability_intake_catches_duplicate_in_transaction() -> None:
    from farna.api.routes import webhooks

    trigger = _make_trigger()
    session = _make_session(trigger)
    state = webhooks._WebhookState()
    with (
        patch("farna.api.routes.webhooks.authenticate_observability_alert", new=AsyncMock()),
        patch(
            "farna.api.routes.webhooks.handle_observability_alert",
            new=AsyncMock(side_effect=DuplicateWebhookError("dedup-hash")),
        ),
    ):
        await webhooks._receive_observability_alert_intake(
            session=session,
            request=MagicMock(),
            trigger=trigger,
            trigger_id=_TRIGGER_ID,
            org_id=_ORG_ID,
            raw_body=b"{}",
            raw_payload=_sentry_body(),
            headers={},
            state=state,
        )

    assert state.observability_duplicate is True
    assert state.observability_refusal is None
