from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.datadog import DatadogConnector
from farna.connectors.sentry import SentryConnector
from farna.core.connector_hub import (
    _bare_credential_key,
    fetch_connector_raw_credentials,
)
from farna.core.exceptions import RateLimitConflictError
from farna.core.run_admission import evaluate_backpressure
from farna.core.secrets_backend import create_secrets_backend
from farna.core.trigger_engine import (
    BudgetReservationHTTPError,
    PipelineBackpressureError,
    PipelineRateLimitError,
    TriggerEngine,
    WorkItemRefsRequiredHTTPError,
    _apply_payload_mapping,
    _extract_field,
    _extract_work_item_refs,
    _warn_unrecognised_config_keys,
    _WebhookDelivery,
    sha256_hex,
)
from farna.core.wire_keys import DATADOG_PROVIDER, SENTRY_PROVIDER
from farna.db.crud.daily_run_count import BUDGET_RESERVATION_EVENT_RESULT, BudgetReservationExceededError
from farna.db.crud.run import WorkItemRefsRequiredError, create_run
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.run import Run
from farna.db.models.trigger import (
    OBSERVABILITY_ALERT_PROVIDERS,
    OBSERVABILITY_ALERT_TRIGGER_TYPE,
    Trigger,
)
from farna.db.models.trigger_event import TriggerEvent
from farna.db.settings_resolver import ensure_triggers_resumable
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

_DATADOG_SITE_ALIASES: dict[str, str] = {
    "us": "us",
    "datadoghq.com": "us",
    "eu": "eu",
    "datadoghq.eu": "eu",
    "us3": "us3",
    "us3.datadoghq.com": "us3",
    "us5": "us5",
    "us5.datadoghq.com": "us5",
    "ap1": "ap1",
    "ap1.datadoghq.com": "ap1",
}


class ObservabilityAlertError(Exception):
    status_code: int = 400

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ObservabilityAlertConfigError(ObservabilityAlertError):
    status_code = 400


class ObservabilityAlertSignatureError(ObservabilityAlertError):
    status_code = 401


class ObservabilityAlertPayloadError(ObservabilityAlertError):
    status_code = 400


def _text_value(payload: dict[str, Any], *paths: str) -> str | None:
    for path in paths:
        value = _extract_field(payload, path)
        if value is None or isinstance(value, (bool, dict, list)):
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _normalised_alert(
    *,
    provider: str,
    error_group: str,
    severity: str,
    stack_trace_ref: str,
    alert_id: str | None,
    title: str,
    url: str | None,
    action: str | None,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "error_group": error_group,
        "severity": severity,
        "stack_trace_ref": stack_trace_ref,
        "alert_id": alert_id or error_group,
        "title": title,
        "url": url or "",
        "action": action or "",
    }


def parse_sentry_alert(payload: dict[str, Any]) -> dict[str, Any]:
    event_id = _text_value(payload, "data.event.event_id", "data.event.eventID", "data.event.id", "event.event_id", "event.id", "event_id", "id")
    issue_id = _text_value(payload, "data.event.issue_id", "data.event.group_id", "data.issue.id", "data.issue_id", "data.group.id", "issue.id", "group_id")
    title = _text_value(payload, "data.event.title", "data.event.message", "data.issue.title", "event.title", "title")
    url = _text_value(payload, "data.event.web_url", "data.event.url", "data.issue.permalink", "data.issue.url", "event.web_url", "url")
    severity = _text_value(payload, "data.event.level", "data.event.severity", "data.issue.level", "event.level", "level", "severity")
    action = _text_value(payload, "action")
    error_group = issue_id or event_id or title
    if error_group is None:
        raise ObservabilityAlertPayloadError("Sentry alert payload is missing an error group")
    return _normalised_alert(
        provider=SENTRY_PROVIDER,
        error_group=error_group,
        severity=severity or "unknown",
        stack_trace_ref=event_id or url or error_group,
        alert_id=event_id or issue_id,
        title=title or "Sentry alert",
        url=url,
        action=action,
    )


def parse_datadog_alert(payload: dict[str, Any]) -> dict[str, Any]:
    alert_id = _text_value(payload, "alert_id", "monitor_id", "monitor.id", "id")
    title = _text_value(payload, "alert_title", "title", "event_title")
    url = _text_value(payload, "event_url", "url", "link", "href", "monitor.url")
    severity = _text_value(payload, "alert_type", "alert_priority", "priority", "alert_transition", "alert_status", "event_type")
    action = _text_value(payload, "alert_transition", "alert_type", "alert_priority")
    stack = _text_value(payload, "stack_trace", "stacktrace", "error.stack", "error.message")
    error_group = alert_id or title
    if error_group is None:
        raise ObservabilityAlertPayloadError("Datadog alert payload is missing an alert identifier")
    return _normalised_alert(
        provider=DATADOG_PROVIDER,
        error_group=error_group,
        severity=severity or "unknown",
        stack_trace_ref=stack or url or error_group,
        alert_id=alert_id,
        title=title or "Datadog alert",
        url=url,
        action=action,
    )


def parse_alert_payload(provider: str, payload: dict[str, Any]) -> dict[str, Any]:
    if provider == SENTRY_PROVIDER:
        return parse_sentry_alert(payload)
    if provider == DATADOG_PROVIDER:
        return parse_datadog_alert(payload)
    raise ObservabilityAlertConfigError(f"unsupported observability alert provider: {provider!r}")


def _decode_connector_credentials(raw: str, connector_type_id: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {_bare_credential_key(connector_type_id): raw}
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, (str, int, float, bool)):
        return {_bare_credential_key(connector_type_id): str(parsed)}
    raise ObservabilityAlertConfigError("connector credentials must be a JSON object or scalar")


async def _load_connector_credentials(
    session: AsyncSession,
    connector: ConnectorInstance,
    settings: Settings,
) -> dict[str, Any]:
    backend = create_secrets_backend(
        fernet_key=settings.fernet_key,
        old_fernet_key=settings.fernet_key_old,
        session=session,
    )
    try:
        raw = await fetch_connector_raw_credentials(
            connector,
            secrets_backend=backend,
            fernet_key=settings.fernet_key,
        )
    except ValueError:
        _log.warning("observability_alert.connector_credentials_decrypt_failed connector=%s", connector.id)
        raise ObservabilityAlertConfigError("connector credentials could not be decrypted") from None
    except TimeoutError:
        _log.warning("observability_alert.connector_credentials_timeout connector=%s", connector.id)
        raise ObservabilityAlertConfigError("connector credentials lookup timed out") from None
    if raw is None:
        raise ObservabilityAlertConfigError("connector credentials are not configured")
    if raw == "{}" and not getattr(connector, "credentials_ciphertext", None):
        raise ObservabilityAlertConfigError("connector credentials are not configured")
    return _decode_connector_credentials(raw, connector.connector_type_id)


def _require_credential(credentials: dict[str, Any], key: str) -> str:
    value = credentials.get(key)
    if not isinstance(value, str) or not value:
        raise ObservabilityAlertConfigError(f"connector credentials are missing {key!r}")
    return value


def _datadog_site(raw: Any) -> str:
    site = _DATADOG_SITE_ALIASES.get(str(raw).strip()) if raw is not None else "us"
    if site is None:
        raise ObservabilityAlertConfigError(f"unsupported Datadog site: {raw!r}")
    return site


def _build_alert_connector(
    provider: str,
    credentials: dict[str, Any],
    config: dict[str, Any],
) -> SentryConnector | DatadogConnector:
    signing_secret = _require_credential(credentials, "webhook_signing_secret")
    if provider == SENTRY_PROVIDER:
        organization = config.get("organization") or config.get("organization_slug") or ""
        base_url = config.get("base_url") or "https://sentry.io"
        return SentryConnector(
            token=_require_credential(credentials, "token"),
            organization=str(organization),
            base_url=base_url,
            webhook_signing_secret=signing_secret,
        )
    return DatadogConnector(
        api_key=_require_credential(credentials, "api_key"),
        app_key=_require_credential(credentials, "application_key"),
        site=_datadog_site(config.get("site", "us")),
        webhook_signing_secret=signing_secret,
    )


async def _load_connector_instance(
    session: AsyncSession,
    *,
    config: dict[str, Any] | None,
    org_id: uuid.UUID,
    invalid_message: str,
    not_found_message: str,
) -> ConnectorInstance:
    raw_id = (config or {}).get("connector_instance_id")
    try:
        connector_id = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        raise ObservabilityAlertConfigError(invalid_message) from None
    result = await session.execute(
        select(ConnectorInstance).where(
            ConnectorInstance.id == connector_id,
            ConnectorInstance.organisation_id == org_id,
            ConnectorInstance.deleted_at.is_(None),
        )
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise ObservabilityAlertConfigError(not_found_message)
    return connector


async def _lookup_connector(session: AsyncSession, *, trigger: Trigger, org_id: uuid.UUID) -> ConnectorInstance:
    return await _load_connector_instance(
        session,
        config=trigger.config_json,
        org_id=org_id,
        invalid_message="observability alert trigger requires a connector_instance_id UUID",
        not_found_message="configured connector instance was not found",
    )


async def resolve_alert_provider_from_config(
    session: AsyncSession,
    *,
    config: dict[str, Any] | None,
    org_id: uuid.UUID,
) -> str:
    connector = await _load_connector_instance(
        session,
        config=config,
        org_id=org_id,
        invalid_message="observability_alert triggers require config_json.connector_instance_id (a connector UUID)",
        not_found_message="configured connector_instance_id was not found",
    )
    if connector.connector_type_id not in OBSERVABILITY_ALERT_PROVIDERS:
        raise ObservabilityAlertConfigError(
            f"connector type {connector.connector_type_id!r} is not a supported observability alert provider (sentry, datadog)",
        )
    return str(connector.connector_type_id)


async def resolve_observability_connector(
    session: AsyncSession,
    *,
    trigger: Trigger,
    org_id: uuid.UUID,
    settings: Settings,
) -> SentryConnector | DatadogConnector:
    provider = trigger.alert_provider
    if provider not in OBSERVABILITY_ALERT_PROVIDERS:
        raise ObservabilityAlertConfigError("trigger is not configured with an observability alert provider")
    connector = await _lookup_connector(session, trigger=trigger, org_id=org_id)
    if connector.connector_type_id != provider:
        raise ObservabilityAlertConfigError(
            f"connector type {connector.connector_type_id!r} does not match alert provider {provider!r}",
        )
    from farna.core.trigger_engine.polling import enforce_polling_read_acl, enforce_polling_team_scope

    try:
        enforce_polling_read_acl(connector)
        await enforce_polling_team_scope(session, connector, org_id, trigger.pipeline_id)
    except ConnectorPermissionError as exc:
        raise ObservabilityAlertConfigError(str(exc)) from None
    credentials = await _load_connector_credentials(session, connector, settings)
    return _build_alert_connector(provider, credentials, connector.config_json or {})


async def authenticate_observability_alert(
    session: AsyncSession,
    *,
    trigger: Trigger,
    org_id: uuid.UUID,
    provider: str,
    raw_body: bytes,
    headers: Mapping[str, str],
    settings: Settings | None = None,
) -> None:
    if trigger.trigger_type != OBSERVABILITY_ALERT_TRIGGER_TYPE:
        raise ObservabilityAlertConfigError("trigger is not an observability alert trigger")
    if trigger.alert_provider != provider:
        raise ObservabilityAlertConfigError(
            f"trigger is configured for alert provider {trigger.alert_provider!r}, delivery arrived for {provider!r}",
        )
    connector = await resolve_observability_connector(
        session,
        trigger=trigger,
        org_id=org_id,
        settings=settings or get_settings(),
    )
    if not connector.verify_webhook_signature(raw_body, headers):
        raise ObservabilityAlertSignatureError("observability alert payload signature is missing or invalid")


async def record_observability_refusal(
    session: AsyncSession,
    *,
    trigger: Trigger,
    org_id: uuid.UUID,
    raw_body: bytes,
    error: ObservabilityAlertError,
) -> TriggerEvent:
    engine = TriggerEngine()
    common: dict[str, Any] = {
        "trigger": trigger,
        "org_id": org_id,
        "payload_hash": sha256_hex(raw_body),
        "error_detail": error.reason[:200],
        "trigger_type": OBSERVABILITY_ALERT_TRIGGER_TYPE,
    }
    if isinstance(error, ObservabilityAlertSignatureError):
        return await engine._log_event(session, result="hmac_failed", **common)
    if isinstance(error, ObservabilityAlertPayloadError):
        return await engine._log_event(session, result="parse_failed", **common)
    return await engine._log_event(session, result="validation_failed", **common)


async def _map_or_record_payload(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    provider: str,
    payload_hash: str,
    raw_payload: dict[str, Any],
) -> dict[str, Any]:
    try:
        return parse_alert_payload(provider, raw_payload)
    except ObservabilityAlertPayloadError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=payload_hash,
            result="parse_failed",
            error_detail=str(exc)[:200],
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        raise


async def _create_accept_run(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    trigger_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    input_payload: dict[str, Any],
    cfg: dict[str, Any],
    dedup_hash: str,
    rate_limit_state: Any,
) -> Run:
    refs = _extract_work_item_refs(input_payload, cfg.get("work_item_ref_paths"))
    try:
        return await create_run(
            session,
            org_id=org_id,
            pipeline_id=trigger.pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
            alert_provider=trigger.alert_provider,
            input_payload=input_payload,
            trigger_id=trigger_id,
            rate_limit_key=rate_limit_state.key,
            work_item_refs=refs,
        )
    except RateLimitConflictError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="rate_limited",
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        raise PipelineRateLimitError(
            trigger.pipeline_id,
            exc.rate_limit_key,
            rate_limit_state.max_triggers,
            rate_limit_state.window_seconds,
        ) from exc
    except WorkItemRefsRequiredError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="required_refs_missing",
            error_detail=str(exc),
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        raise WorkItemRefsRequiredHTTPError(trigger.pipeline_id) from exc
    except BudgetReservationExceededError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result=BUDGET_RESERVATION_EVENT_RESULT,
            error_detail=exc.event_detail(),
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        raise BudgetReservationHTTPError(dict(exc.detail)) from exc


async def handle_observability_alert(
    session: AsyncSession,
    *,
    trigger_id: uuid.UUID,
    org_id: uuid.UUID,
    provider: str,
    raw_body: bytes,
    raw_payload: dict[str, Any],
    headers: Mapping[str, str],
    create_snapshot: Callable[[], Awaitable[Any]],
    pre_authenticated: bool = False,
) -> tuple[Run, TriggerEvent, dict[str, Any]]:
    engine = TriggerEngine()
    await engine._acquire_trigger_lock(session, trigger_id)
    try:
        trigger = await engine._load_trigger(session, trigger_id, org_id)
        cfg = trigger.config_json or {}
        _warn_unrecognised_config_keys(trigger_id, cfg)
        if not pre_authenticated:
            try:
                await authenticate_observability_alert(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    provider=provider,
                    raw_body=raw_body,
                    headers=headers,
                )
            except ObservabilityAlertError as exc:
                await record_observability_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    raw_body=raw_body,
                    error=exc,
                )
                raise
        await ensure_triggers_resumable(
            session,
            org_id,
            trigger_id=trigger_id,
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        raw_payload_hash = sha256_hex(raw_body)
        delivery = _WebhookDelivery(
            org_id=org_id,
            trigger=trigger,
            raw_body=raw_body,
            raw_payload=raw_payload,
            snapshot_id=uuid.uuid4(),
        )
        await engine._enforce_event_acceptance(
            session,
            delivery,
            payload_hash=raw_payload_hash,
            log_prefix="Observability alert",
            payload_subject="observability alert",
            use_dot_notation=False,
        )
        post_guardrail_payload, dedup_hash, guardrail_results = await engine._run_pre_trigger_guardrail(
            session,
            org_id=org_id,
            trigger=trigger,
            raw_payload=raw_payload,
            raw_body=raw_body,
            payload_hash=raw_payload_hash,
            is_replay=False,
        )
        mapping = cfg.get("payload_mapping") or {}
        if not isinstance(mapping, dict):
            raise_error = ObservabilityAlertConfigError("payload_mapping must be an object")
            await engine._log_event(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=dedup_hash,
                result="validation_failed",
                error_detail=str(raise_error)[:200],
                trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
            )
            raise raise_error
        alert_fields = await _map_or_record_payload(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            provider=provider,
            payload_hash=dedup_hash,
            raw_payload=post_guardrail_payload,
        )
        if not await engine._try_insert_dedup(session, trigger_id, org_id, dedup_hash):
            await engine._reject_duplicate_webhook(
                session,
                trigger=trigger,
                org_id=org_id,
                dedup_hash=dedup_hash,
                trigger_id=trigger_id,
            )
        await engine._enforce_concurrency_limit(
            session,
            trigger=trigger,
            org_id=org_id,
            dedup_hash=dedup_hash,
            trigger_id=trigger_id,
        )
        input_payload = _apply_payload_mapping(alert_fields, mapping)
        rate_limit_state = await engine._resolve_rate_limit_state(
            session,
            delivery,
            input_payload=input_payload,
            payload_hash=dedup_hash,
        )
        backpressured, reason = await evaluate_backpressure(session, pipeline_id=trigger.pipeline_id)
        if backpressured:
            await engine._log_event(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=dedup_hash,
                result="backpressure_skipped",
                error_detail=reason,
                trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
            )
            raise PipelineBackpressureError(trigger.pipeline_id, reason)
        snapshot = await create_snapshot()
        run = await _create_accept_run(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            trigger_id=trigger_id,
            snapshot_id=snapshot.id,
            input_payload=input_payload,
            cfg=cfg,
            dedup_hash=dedup_hash,
            rate_limit_state=rate_limit_state,
        )
        trigger_event = await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="accepted",
            run_id=run.id,
            trigger_type=OBSERVABILITY_ALERT_TRIGGER_TYPE,
        )
        engine._persist_pre_trigger_guardrail_evidence(
            session,
            org_id=org_id,
            trigger_event_id=trigger_event.id,
            guardrail_results=guardrail_results,
        )
        await engine._store_raw_payload(
            session,
            trigger_event_id=trigger_event.id,
            raw_body=raw_body,
            raw_payload=raw_payload,
            org_id=org_id,
        )
        trigger.last_fired_at = datetime.now(UTC)
        return run, trigger_event, input_payload
    finally:
        await engine._release_trigger_lock(session, trigger_id)
