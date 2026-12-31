from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from farna.connectors.datadog import DatadogConnector
from farna.connectors.sentry import SentryConnector
from farna.core.exceptions import TriggersPausedError
from farna.core.trigger_engine import (
    ConcurrentRunLimitError,
    DuplicateWebhookError,
    EventNotAcceptedError,
    PipelineBackpressureError,
    PipelineRateLimitError,
    WorkItemRefsRequiredHTTPError,
)
from farna.core.trigger_engine import observability_alert as alert_mod
from farna.core.trigger_engine.observability_alert import (
    ObservabilityAlertConfigError,
    ObservabilityAlertPayloadError,
    ObservabilityAlertSignatureError,
    _datadog_site,
    _decode_connector_credentials,
    _load_connector_credentials,
    _require_credential,
    authenticate_observability_alert,
    handle_observability_alert,
    parse_alert_payload,
    parse_datadog_alert,
    parse_sentry_alert,
    record_observability_refusal,
    resolve_alert_provider_from_config,
    resolve_observability_connector,
)
from farna.core.trigger_engine.pre_guardrail import GuardrailBlockedAtIntakeError
from farna.db.crud.run import WorkItemRefsRequiredError
from farna.db.models.trigger import Trigger
from farna.settings import Settings

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-000000000002")
_CONNECTOR = uuid.UUID("00000000-0000-0000-0000-000000000003")
_SNAP = uuid.UUID("00000000-0000-0000-0000-000000000004")
_RUN = uuid.UUID("00000000-0000-0000-0000-000000000005")


def _settings(fernet_key: str | None = None) -> Settings:
    key = fernet_key or Fernet.generate_key().decode()
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key=key,
        admin_password="testpass",
    )


def _encrypted(credentials: str, key: str) -> bytes:
    return Fernet(key.encode()).encrypt(credentials.encode())


def _connector(
    *,
    connector_type_id: str = "sentry",
    config_json: dict[str, Any] | None = None,
    ciphertext: bytes = b"",
    allowed_operations: list[str] | None = None,
    visibility: str = "org",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=_CONNECTOR,
        organisation_id=_ORG,
        connector_type_id=connector_type_id,
        config_json=config_json or {},
        credentials_ciphertext=ciphertext,
        allowed_operations=allowed_operations if allowed_operations is not None else [],
        visibility=visibility,
        deleted_at=None,
    )


def _result(value: Any) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class TestPayloadMapping:
    def test_sentry_alert_maps_nested_event_fields(self) -> None:
        payload = {
            "action": "triggered",
            "data": {
                "event": {
                    "event_id": "evt-123",
                    "issue_id": "issue-77",
                    "level": "error",
                    "title": "TypeError: boom",
                    "web_url": "https://sentry.example/issues/77",
                }
            },
        }

        mapped = parse_sentry_alert(payload)

        assert mapped["provider"] == "sentry"
        assert mapped["error_group"] == "issue-77"
        assert mapped["severity"] == "error"
        assert mapped["stack_trace_ref"] == "evt-123"
        assert mapped["alert_id"] == "evt-123"
        assert mapped["title"] == "TypeError: boom"
        assert mapped["url"] == "https://sentry.example/issues/77"
        assert mapped["action"] == "triggered"

    def test_sentry_alert_falls_back_to_title_and_unknown_severity(self) -> None:
        mapped = parse_sentry_alert({"title": "Alert title"})

        assert mapped["error_group"] == "Alert title"
        assert mapped["severity"] == "unknown"
        assert mapped["stack_trace_ref"] == "Alert title"

    def test_sentry_alert_without_error_group_rejected(self) -> None:
        with pytest.raises(ObservabilityAlertPayloadError):
            parse_sentry_alert({"action": "triggered"})

    def test_datadog_alert_maps_alert_fields(self) -> None:
        payload = {
            "alert_id": "monitor-42",
            "alert_title": "High error rate",
            "alert_type": "error",
            "alert_priority": "P1",
            "alert_transition": "Triggered",
            "event_url": "https://app.datadoghq.com/monitors/42",
            "stack_trace": "trace-ref-99",
        }

        mapped = parse_datadog_alert(payload)

        assert mapped["provider"] == "datadog"
        assert mapped["error_group"] == "monitor-42"
        assert mapped["severity"] == "error"
        assert mapped["stack_trace_ref"] == "trace-ref-99"
        assert mapped["title"] == "High error rate"
        assert mapped["url"] == "https://app.datadoghq.com/monitors/42"
        assert mapped["action"] == "Triggered"

    def test_datadog_alert_uses_url_as_stack_trace_ref_when_no_stack(self) -> None:
        mapped = parse_datadog_alert({"monitor_id": "9", "event_url": "https://dd.example/9"})

        assert mapped["error_group"] == "9"
        assert mapped["stack_trace_ref"] == "https://dd.example/9"
        assert mapped["severity"] == "unknown"

    def test_datadog_alert_without_identifier_rejected(self) -> None:
        with pytest.raises(ObservabilityAlertPayloadError):
            parse_datadog_alert({"alert_type": "error"})

    def test_unknown_provider_fails_closed(self) -> None:
        with pytest.raises(ObservabilityAlertConfigError):
            parse_alert_payload("pagerduty", {})


class TestProviderResolution:
    async def test_resolves_sentry_connector(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(_connector(connector_type_id="sentry")))

        provider = await resolve_alert_provider_from_config(
            session,
            config={"connector_instance_id": str(_CONNECTOR)},
            org_id=_ORG,
        )

        assert provider == "sentry"

    async def test_resolves_datadog_connector(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(_connector(connector_type_id="datadog")))

        provider = await resolve_alert_provider_from_config(
            session,
            config={"connector_instance_id": str(_CONNECTOR)},
            org_id=_ORG,
        )

        assert provider == "datadog"

    async def test_missing_connector_id_rejected(self) -> None:
        session = AsyncMock()

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_alert_provider_from_config(session, config={}, org_id=_ORG)

    async def test_unknown_connector_rejected(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(None))

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_alert_provider_from_config(
                session,
                config={"connector_instance_id": str(_CONNECTOR)},
                org_id=_ORG,
            )

    async def test_non_observability_connector_rejected(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(_connector(connector_type_id="github")))

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_alert_provider_from_config(
                session,
                config={"connector_instance_id": str(_CONNECTOR)},
                org_id=_ORG,
            )


class TestCredentialLoading:
    def test_decode_bare_scalar_wraps_provider_key(self) -> None:
        assert _decode_connector_credentials("plain-token", "sentry") == {"token": "plain-token"}
        assert _decode_connector_credentials("plain-key", "datadog") == {"api_key": "plain-key"}

    def test_decode_json_scalar_wraps_provider_key(self) -> None:
        assert _decode_connector_credentials('"plain-token"', "sentry") == {"token": "plain-token"}

    def test_decode_non_object_rejected(self) -> None:
        with pytest.raises(ObservabilityAlertConfigError):
            _decode_connector_credentials("[1, 2]", "sentry")

    async def test_secrets_backend_value_used_first(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(return_value=json.dumps({"token": "t"}))
        connector = _connector()

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend):
            creds = await _load_connector_credentials(AsyncMock(), connector, settings)

        assert creds == {"token": "t"}

    async def test_ciphertext_fallback_when_secret_missing(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=KeyError("missing"))
        connector = _connector(ciphertext=_encrypted(json.dumps({"token": "t"}), key))

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend):
            creds = await _load_connector_credentials(AsyncMock(), connector, settings)

        assert creds == {"token": "t"}

    async def test_ciphertext_bare_scalar_fallback(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=KeyError("missing"))
        connector = _connector(ciphertext=_encrypted("legacy-token", key))

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend):
            creds = await _load_connector_credentials(AsyncMock(), connector, settings)

        assert creds == {"token": "legacy-token"}

    async def test_missing_credentials_rejected(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=KeyError("missing"))

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend), pytest.raises(ObservabilityAlertConfigError):
            await _load_connector_credentials(AsyncMock(), _connector(), settings)

    async def test_backend_returning_none_is_unconfigured(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(return_value=None)

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend), pytest.raises(ObservabilityAlertConfigError, match="not configured"):
            await _load_connector_credentials(AsyncMock(), _connector(), settings)

    async def test_empty_json_credentials_with_ciphertext_present_return_empty_dict(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(return_value="{}")
        connector = _connector(ciphertext=_encrypted("{}", settings.fernet_key))

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend):
            creds = await _load_connector_credentials(AsyncMock(), connector, settings)

        assert not creds

    async def test_undecryptable_ciphertext_rejected(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=KeyError("missing"))
        connector = _connector(ciphertext=b"not-a-fernet-token")

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend), pytest.raises(ObservabilityAlertConfigError):
            await _load_connector_credentials(AsyncMock(), connector, settings)

    async def test_backend_decrypt_error_rejected(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=ValueError("bad key"))

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend), pytest.raises(ObservabilityAlertConfigError):
            await _load_connector_credentials(AsyncMock(), _connector(), settings)

    async def test_backend_timeout_rejected(self) -> None:
        settings = _settings()
        backend = MagicMock()
        backend.get_secret = AsyncMock(side_effect=TimeoutError())

        with patch.object(alert_mod, "create_secrets_backend", return_value=backend), pytest.raises(ObservabilityAlertConfigError):
            await _load_connector_credentials(AsyncMock(), _connector(), settings)


class TestConnectorBuildAndAuth:
    def test_datadog_site_aliases(self) -> None:
        assert _datadog_site(None) == "us"
        assert _datadog_site("datadoghq.com") == "us"
        assert _datadog_site("datadoghq.eu") == "eu"
        assert _datadog_site("ap1") == "ap1"

    def test_unknown_datadog_site_rejected(self) -> None:
        with pytest.raises(ObservabilityAlertConfigError):
            _datadog_site("mars")

    async def test_resolve_sentry_connector(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        connector = _connector(
            connector_type_id="sentry",
            config_json={"organization": "acme"},
            ciphertext=_encrypted(json.dumps({"token": "t", "webhook_signing_secret": "s"}), key),
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(connector))

        with patch.object(alert_mod, "create_secrets_backend") as factory:
            factory.return_value.get_secret = AsyncMock(side_effect=KeyError("missing"))
            built = await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=settings,
            )

        assert isinstance(built, SentryConnector)
        body = b"body"
        sig = hmac.new(b"s", body, hashlib.sha256).hexdigest()
        assert built.verify_webhook_signature(body, {"Sentry-Hook-Signature": sig}) is True

    async def test_resolve_datadog_connector_with_site_alias(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        connector = _connector(
            connector_type_id="datadog",
            config_json={"site": "datadoghq.com"},
            ciphertext=_encrypted(json.dumps({"api_key": "a", "application_key": "b", "webhook_signing_secret": "s"}), key),
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(connector))

        with patch.object(alert_mod, "create_secrets_backend") as factory:
            factory.return_value.get_secret = AsyncMock(side_effect=KeyError("missing"))
            built = await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="datadog", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=settings,
            )

        assert isinstance(built, DatadogConnector)
        body = b"body"
        sig = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
        assert built.verify_webhook_signature(body, {"X-Datadog-Webhook-Signature": sig}) is True

    async def test_connector_missing_required_credential_rejected(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        connector = _connector(ciphertext=_encrypted(json.dumps({"token": "", "webhook_signing_secret": "s"}), key))
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(connector))

        with patch.object(alert_mod, "create_secrets_backend") as factory:
            factory.return_value.get_secret = AsyncMock(side_effect=KeyError("missing"))
            with pytest.raises(ObservabilityAlertConfigError):
                await resolve_observability_connector(
                    session,
                    trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                    org_id=_ORG,
                    settings=settings,
                )

    async def test_connector_missing_signing_secret_rejected(self) -> None:
        settings = _settings()
        key = settings.fernet_key
        connector = _connector(ciphertext=_encrypted(json.dumps({"token": "t"}), key))
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(connector))

        with patch.object(alert_mod, "create_secrets_backend") as factory:
            factory.return_value.get_secret = AsyncMock(side_effect=KeyError("missing"))
            with pytest.raises(ObservabilityAlertConfigError):
                await resolve_observability_connector(
                    session,
                    trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                    org_id=_ORG,
                    settings=settings,
                )

    async def test_connector_type_provider_mismatch_rejected(self) -> None:
        settings = _settings()
        connector = _connector(connector_type_id="datadog")
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(connector))

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=settings,
            )

    async def test_trigger_without_provider_rejected(self) -> None:
        session = AsyncMock()

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider=None, config_json={}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=_settings(),
            )

    async def test_connector_missing_uuid_rejected(self) -> None:
        session = AsyncMock()

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": "not-a-uuid"}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=_settings(),
            )

    async def test_connector_not_found_rejected(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_result(None))

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=_settings(),
            )

    async def test_connector_acl_denied_before_decryption(self) -> None:
        session = AsyncMock()
        connector = _connector(allowed_operations=["write"])
        session.execute = AsyncMock(return_value=_result(connector))

        with pytest.raises(ObservabilityAlertConfigError):
            await resolve_observability_connector(
                session,
                trigger=SimpleNamespace(alert_provider="sentry", config_json={"connector_instance_id": str(_CONNECTOR)}, pipeline_id=_PIPELINE),
                org_id=_ORG,
                settings=_settings(),
            )

    def _real_trigger(self, *, alert_provider: str | None = "sentry", stored: str = "webhook") -> Trigger:
        return Trigger(
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            name="alert",
            stored_trigger_type=stored,
            alert_provider=alert_provider,
            config_json={"connector_instance_id": str(_CONNECTOR)},
            account_id=uuid.uuid4(),
        )

    async def test_authenticate_checks_trigger_type_and_provider(self) -> None:
        session = AsyncMock()
        settings = _settings()
        fake_connector = MagicMock()
        fake_connector.verify_webhook_signature.return_value = True

        with patch.object(alert_mod, "resolve_observability_connector", new=AsyncMock(return_value=fake_connector)):
            await authenticate_observability_alert(
                session,
                trigger=self._real_trigger(),
                org_id=_ORG,
                provider="sentry",
                raw_body=b"{}",
                headers={},
                settings=settings,
            )
        fake_connector.verify_webhook_signature.assert_called_once()

    async def test_authenticate_rejects_invalid_signature(self) -> None:
        session = AsyncMock()
        settings = _settings()
        fake_connector = MagicMock()
        fake_connector.verify_webhook_signature.return_value = False

        with patch.object(alert_mod, "resolve_observability_connector", new=AsyncMock(return_value=fake_connector)), pytest.raises(ObservabilityAlertSignatureError):
            await authenticate_observability_alert(
                session,
                trigger=self._real_trigger(),
                org_id=_ORG,
                provider="sentry",
                raw_body=b"{}",
                headers={},
                settings=settings,
            )

    async def test_authenticate_rejects_wrong_trigger_type(self) -> None:
        session = AsyncMock()

        with pytest.raises(ObservabilityAlertConfigError):
            await authenticate_observability_alert(
                session,
                trigger=self._real_trigger(alert_provider=None, stored="cron"),
                org_id=_ORG,
                provider="sentry",
                raw_body=b"{}",
                headers={},
                settings=_settings(),
            )

    async def test_authenticate_rejects_provider_mismatch(self) -> None:
        session = AsyncMock()

        with pytest.raises(ObservabilityAlertConfigError):
            await authenticate_observability_alert(
                session,
                trigger=self._real_trigger(alert_provider="datadog"),
                org_id=_ORG,
                provider="sentry",
                raw_body=b"{}",
                headers={},
                settings=_settings(),
            )


def _trigger(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.UUID("00000000-0000-0000-0000-0000000000aa"),
        "pipeline_id": _PIPELINE,
        "organisation_id": _ORG,
        "trigger_type": "observability_alert",
        "alert_provider": "sentry",
        "active": True,
        "max_concurrent_runs": 1,
        "config_json": {"connector_instance_id": str(_CONNECTOR), "rate_limit": {}},
        "last_fired_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _patch_engine(
    trigger: Any,
    *,
    new_dedup: bool = True,
    active_runs: int = 0,
    recent_rate_limited: int = 0,
    create_run_side_effect: Exception | None = None,
    resumable_side_effect: Exception | None = None,
    guardrail_side_effect: Exception | None = None,
    guardrail_post_payload: dict[str, Any] | None = None,
    guardrail_results: list[Any] | None = None,
    backpressure_reason: str | None = None,
) -> tuple[list[Any], list[dict[str, Any]], AsyncMock]:
    logged: list[dict[str, Any]] = []

    async def _log_event(self: Any, _session: Any, **kwargs: Any) -> SimpleNamespace:
        logged.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    async def _guardrail(self: Any, _session: Any, **kwargs: Any) -> tuple[dict[str, Any], str, list[Any]]:
        if guardrail_side_effect is not None:
            raise guardrail_side_effect
        payload = guardrail_post_payload if guardrail_post_payload is not None else kwargs["raw_payload"]
        return payload, "guardrail-hash", guardrail_results if guardrail_results is not None else []

    create_run = AsyncMock(return_value=SimpleNamespace(id=_RUN), side_effect=create_run_side_effect)
    patches = [
        patch.object(alert_mod.TriggerEngine, "_acquire_trigger_lock", new=AsyncMock()),
        patch.object(alert_mod.TriggerEngine, "_release_trigger_lock", new=AsyncMock()),
        patch.object(alert_mod.TriggerEngine, "_load_trigger", new=AsyncMock(return_value=trigger)),
        patch.object(alert_mod.TriggerEngine, "_try_insert_dedup", new=AsyncMock(return_value=new_dedup)),
        patch.object(alert_mod.TriggerEngine, "_count_active_runs", new=AsyncMock(return_value=active_runs)),
        patch.object(alert_mod.TriggerEngine, "_log_event", new=_log_event),
        patch.object(alert_mod.TriggerEngine, "_store_raw_payload", new=AsyncMock()),
        patch.object(alert_mod.TriggerEngine, "_count_recent_rate_limited", new=AsyncMock(return_value=recent_rate_limited)),
        patch.object(alert_mod.TriggerEngine, "_compute_rate_limit_key", return_value="rl-key"),
        patch.object(alert_mod.TriggerEngine, "_run_pre_trigger_guardrail", new=_guardrail),
        patch.object(alert_mod, "create_run", new=create_run),
        patch.object(alert_mod, "ensure_triggers_resumable", new=AsyncMock(side_effect=resumable_side_effect)),
        patch.object(
            alert_mod,
            "evaluate_backpressure",
            new=AsyncMock(return_value=(backpressure_reason is not None, backpressure_reason or "")),
        ),
    ]
    return patches, logged, create_run


def _sentry_payload() -> dict[str, Any]:
    return {
        "action": "triggered",
        "data": {"event": {"event_id": "evt-1", "issue_id": "group-1", "level": "error", "title": "Boom"}},
    }


class _PatchStack:
    def __init__(self, patches: list[Any]) -> None:
        self._patches = patches

    def __enter__(self) -> None:
        for p in self._patches:
            p.start()

    def __exit__(self, *args: object) -> None:
        for p in reversed(self._patches):
            p.stop()


@pytest.fixture
def stubbed_snapshot() -> AsyncMock:
    return AsyncMock(return_value=SimpleNamespace(id=_SNAP))


async def test_handle_sentry_alert_starts_run_with_mapped_fields(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger)
    body = json.dumps(_sentry_payload()).encode()

    with _PatchStack(patches):
        run, event, input_payload = await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=body,
            raw_payload=_sentry_payload(),
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert run.id == _RUN
    assert input_payload["provider"] == "sentry"
    assert input_payload["error_group"] == "group-1"
    assert input_payload["severity"] == "error"
    assert input_payload["stack_trace_ref"] == "evt-1"
    assert create_run.await_count == 1
    assert create_run.call_args.kwargs["trigger_type"] == "observability_alert"
    assert create_run.call_args.kwargs["alert_provider"] == "sentry"
    assert create_run.call_args.kwargs["input_payload"] == input_payload
    assert event.id is not None
    assert any(entry.get("result") == "accepted" for entry in logged)

    accepted = next(entry for entry in logged if entry.get("result") == "accepted")
    assert accepted["trigger_type"] == "observability_alert"


async def test_handle_backpressure_refuses_without_creating_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger, backpressure_reason="queue_depth")
    body = json.dumps(_sentry_payload()).encode()

    with _PatchStack(patches), pytest.raises(PipelineBackpressureError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=body,
            raw_payload=_sentry_payload(),
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    backpressure_events = [entry for entry in logged if entry.get("result") == "backpressure_skipped"]
    assert len(backpressure_events) == 1
    assert backpressure_events[0]["error_detail"] == "queue_depth"


async def test_handle_datadog_alert_starts_run_with_mapped_fields(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(alert_provider="datadog")
    patches, _logged, create_run = _patch_engine(trigger)
    payload = {"alert_id": "mon-7", "alert_type": "warning", "event_url": "https://dd/mon-7"}
    body = json.dumps(payload).encode()

    with _PatchStack(patches):
        _run, _event, input_payload = await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="datadog",
            raw_body=body,
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert input_payload["provider"] == "datadog"
    assert input_payload["error_group"] == "mon-7"
    assert input_payload["severity"] == "warning"
    assert input_payload["stack_trace_ref"] == "https://dd/mon-7"
    assert create_run.await_count == 1


async def test_handle_applies_payload_mapping_override(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(
        config_json={
            "connector_instance_id": str(_CONNECTOR),
            "rate_limit": {},
            "payload_mapping": {"group": "error_group", "sev": "severity", "trace": "stack_trace_ref"},
        },
    )
    patches, _logged, create_run = _patch_engine(trigger)
    payload = _sentry_payload()

    with _PatchStack(patches):
        _run, _event, input_payload = await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert input_payload == {"group": "group-1", "sev": "error", "trace": "evt-1"}
    assert create_run.call_args.kwargs["input_payload"] == {"group": "group-1", "sev": "error", "trace": "evt-1"}


async def test_handle_duplicate_delivery_records_and_raises(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger, new_dedup=False)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(DuplicateWebhookError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    assert any(entry.get("result") == "deduplicated" for entry in logged)


async def test_handle_concurrency_cap_refuses_with_no_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(max_concurrent_runs=1)
    patches, logged, create_run = _patch_engine(trigger, active_runs=1)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(ConcurrentRunLimitError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    assert any(entry.get("result") == "concurrency_limit_reached" for entry in logged)


async def test_handle_rate_limit_refuses_with_no_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(config_json={"connector_instance_id": str(_CONNECTOR), "rate_limit": {"max_triggers": 1, "window_seconds": 60}})
    patches, logged, create_run = _patch_engine(trigger, recent_rate_limited=1)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(PipelineRateLimitError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    assert any(entry.get("result") == "rate_limited" for entry in logged)


async def test_handle_parse_failure_records_parse_failed_and_creates_no_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger)
    payload = {"action": "triggered"}

    with _PatchStack(patches), pytest.raises(ObservabilityAlertPayloadError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    assert any(entry.get("result") == "parse_failed" for entry in logged)


async def test_handle_invalid_signature_records_hmac_failed_and_creates_no_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger)

    with (
        _PatchStack(patches),
        patch.object(
            alert_mod,
            "authenticate_observability_alert",
            new=AsyncMock(side_effect=ObservabilityAlertSignatureError("bad signature")),
        ),
        pytest.raises(ObservabilityAlertSignatureError),
    ):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=b"{}",
            raw_payload={},
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=False,
        )

    create_run.assert_not_awaited()
    assert any(entry.get("result") == "hmac_failed" for entry in logged)


async def test_handle_paused_org_raises_before_snapshot(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    patches, logged, create_run = _patch_engine(trigger, resumable_side_effect=TriggersPausedError())

    with _PatchStack(patches), pytest.raises(TriggersPausedError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=b"{}",
            raw_payload=_sentry_payload(),
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    assert not logged


async def test_handle_invalid_payload_mapping_config_refused(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(config_json={"connector_instance_id": str(_CONNECTOR), "rate_limit": {}, "payload_mapping": "not-an-object"})
    patches, logged, create_run = _patch_engine(trigger)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(ObservabilityAlertConfigError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    assert any(entry.get("result") == "validation_failed" for entry in logged)


async def test_handle_rate_limit_conflict_on_create_maps_to_rate_limit_error(stubbed_snapshot: AsyncMock) -> None:
    from farna.core.exceptions import RateLimitConflictError

    trigger = _trigger(config_json={"connector_instance_id": str(_CONNECTOR), "rate_limit": {"max_triggers": 5, "window_seconds": 60}})
    conflict = RateLimitConflictError(pipeline_id=_PIPELINE, rate_limit_key="rl-key")
    patches, logged, _create_run = _patch_engine(trigger, create_run_side_effect=conflict)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(PipelineRateLimitError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert any(entry.get("result") == "rate_limited" for entry in logged)


async def test_record_observability_refusal_writes_event() -> None:
    logged: list[dict[str, Any]] = []

    async def _log_event(self: Any, _session: Any, **kwargs: Any) -> MagicMock:
        logged.append(kwargs)
        return MagicMock()

    trigger = _trigger()
    with patch.object(alert_mod.TriggerEngine, "_log_event", new=_log_event):
        await record_observability_refusal(
            AsyncMock(),
            trigger=trigger,
            org_id=_ORG,
            raw_body=b"payload",
            error=ObservabilityAlertConfigError("bad config"),
        )

    assert logged[0]["result"] == "validation_failed"
    assert logged[0]["trigger_type"] == "observability_alert"


def test_sentry_alert_skips_blank_field_values() -> None:
    mapped = parse_sentry_alert({"data": {"event": {"issue_id": "   ", "title": "Fallback title"}}})

    assert mapped["error_group"] == "Fallback title"


def test_require_credential_missing_or_empty_rejected() -> None:
    with pytest.raises(ObservabilityAlertConfigError):
        _require_credential({}, "token")
    with pytest.raises(ObservabilityAlertConfigError):
        _require_credential({"token": ""}, "token")


async def test_record_observability_refusal_records_payload_failure() -> None:
    logged: list[dict[str, Any]] = []

    async def _log_event(self: Any, _session: Any, **kwargs: Any) -> MagicMock:
        logged.append(kwargs)
        return MagicMock()

    trigger = _trigger()
    with patch.object(alert_mod.TriggerEngine, "_log_event", new=_log_event):
        await record_observability_refusal(
            AsyncMock(),
            trigger=trigger,
            org_id=_ORG,
            raw_body=b"payload",
            error=ObservabilityAlertPayloadError("bad payload"),
        )

    assert logged[0]["result"] == "parse_failed"


async def test_handle_uses_post_guardrail_payload_and_persists_evidence(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    raw = _sentry_payload()
    post_guardrail = {
        "action": "triggered",
        "data": {"event": {"event_id": "evt-1", "issue_id": "redacted-group", "level": "error", "title": "Boom"}},
    }
    guardrail_results = [object()]
    patches, _logged, create_run = _patch_engine(
        trigger,
        guardrail_post_payload=post_guardrail,
        guardrail_results=guardrail_results,
    )
    persist = MagicMock()
    dedup_insert = AsyncMock(return_value=True)

    with (
        _PatchStack(patches),
        patch.object(alert_mod.TriggerEngine, "_persist_pre_trigger_guardrail_evidence", new=persist),
        patch.object(alert_mod.TriggerEngine, "_try_insert_dedup", new=dedup_insert),
    ):
        _run, _event, input_payload = await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(raw).encode(),
            raw_payload=raw,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert input_payload["error_group"] == "redacted-group"
    assert create_run.call_args.kwargs["input_payload"]["error_group"] == "redacted-group"
    persist.assert_called_once()
    assert persist.call_args.kwargs["guardrail_results"] == guardrail_results
    assert dedup_insert.await_args.args[3] == "guardrail-hash"


async def test_handle_guardrail_block_propagates_without_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    blocked = GuardrailBlockedAtIntakeError("blocked by guardrail", guardrail_name="test-guardrail")
    patches, _logged, create_run = _patch_engine(trigger, guardrail_side_effect=blocked)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(GuardrailBlockedAtIntakeError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()


async def test_handle_event_not_accepted_records_and_creates_no_run(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger(
        config_json={
            "connector_instance_id": str(_CONNECTOR),
            "rate_limit": {},
            "accepted_events": ["issue"],
        },
    )
    patches, logged, create_run = _patch_engine(trigger)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(EventNotAcceptedError):
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    create_run.assert_not_awaited()
    stubbed_snapshot.assert_not_awaited()
    assert any(entry.get("result") == "event_type_not_accepted" for entry in logged)


async def test_handle_required_refs_missing_maps_to_422(stubbed_snapshot: AsyncMock) -> None:
    trigger = _trigger()
    missing = WorkItemRefsRequiredError(_PIPELINE)
    patches, logged, create_run = _patch_engine(trigger, create_run_side_effect=missing)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(WorkItemRefsRequiredHTTPError) as exc_info:
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert exc_info.value.status_code == 422
    create_run.assert_awaited_once()
    assert any(entry.get("result") == "required_refs_missing" for entry in logged)


async def test_handle_budget_reservation_refusal_maps_to_structured_409(stubbed_snapshot: AsyncMock) -> None:
    from datetime import date
    from decimal import Decimal

    from farna.core.trigger_engine import BudgetReservationHTTPError
    from farna.db.crud.daily_run_count import BudgetReservationExceededError

    trigger = _trigger()
    exc = BudgetReservationExceededError(
        scope="organisation",
        limit_usd=Decimal("2.000000"),
        spent_usd=Decimal("1.000000"),
        reserved_usd=Decimal("1.000000"),
        estimate_usd=Decimal("1.000000"),
        tolerance_usd=Decimal("0.000000"),
        day=date(2026, 12, 28),
    )
    patches, logged, _create_run = _patch_engine(trigger, create_run_side_effect=exc)
    payload = _sentry_payload()

    with _PatchStack(patches), pytest.raises(BudgetReservationHTTPError) as exc_info:
        await handle_observability_alert(
            AsyncMock(),
            trigger_id=trigger.id,
            org_id=_ORG,
            provider="sentry",
            raw_body=json.dumps(payload).encode(),
            raw_payload=payload,
            headers={},
            create_snapshot=stubbed_snapshot,
            pre_authenticated=True,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail_payload["error"] == "budget.reservation_exceeded"
    assert any(entry.get("result") == "spend_limit_reached" for entry in logged)
