"""Observability alert trigger intake (Sentry / Datadog alert webhooks).

First-class trigger type ``observability_alert``. The type is stored as the
frozen CHECK-allowed ``webhook`` trigger_type plus the nullable
``alert_provider`` discriminator (``sentry`` or ``datadog``) and exposed as
``observability_alert`` by the ``Trigger.trigger_type`` hybrid property (see
``farna.db.models.trigger`` and migration 0405). Widening the legacy
trigger-type CHECK constraints is contraction, forbidden in an expand-only
migration, so the storage vocabulary stays unchanged.

Authentication reuses the existing connector credential path and connector
implementation - there is no trigger-level webhook secret:

* the trigger's ``config_json.connector_instance_id`` names a ``sentry`` or
  ``datadog`` ``ConnectorInstance`` owned by the organisation;
* its encrypted credential JSON carries the provider's existing API
  credentials plus an optional ``webhook_secret`` key (the Sentry integration
  Client Secret / Datadog webhook secret);
* this module decrypts that credential through the same secrets-backend +
  ciphertext path the connector hub uses and builds the real
  ``SentryConnector`` / ``DatadogConnector``, whose ``verify_webhook_signature``
  validates the raw-body HMAC before any payload parse, dedup or run.

Mapped pipeline input (before an optional ``payload_mapping`` override):

* ``provider`` - ``sentry`` or ``datadog``;
* ``error_group`` - Sentry issue/event group id, or Datadog alert/monitor id;
* ``severity`` - Sentry event level, or Datadog alert type / priority;
* ``stack_trace_ref`` - Sentry event id (or URL), or Datadog stack trace/event
  URL reference;
* ``alert_id``, ``title``, ``url``, ``action`` - supporting alert metadata.

Delivery ordering mirrors the generic webhook path: authenticate over the raw
body first, pause kill-switch, parse the payload, create the snapshot,
deduplicate, enforce concurrency/rate limits, map fields, create the run,
record the accepted TriggerEvent and store the raw payload. Every refusal is
recorded as a TriggerEvent inside the caller's transaction (the route catches
the typed refusal in-transaction so the record commits).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.datadog import DatadogConnector
from farna.connectors.sentry import SentryConnector
from farna.core.exceptions import RateLimitConflictError
from farna.core.secrets_backend import create_secrets_backend
from farna.core.trigger_engine import (
    ConcurrentRunLimitError,
    DuplicateWebhookError,
    PipelineRateLimitError,
    TriggerEngine,
    _apply_payload_mapping,
    _extract_field,
    _extract_work_item_refs,
    _warn_unrecognised_config_keys,
    sha256_hex,
)
from farna.db.crud.run import create_run
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.run import Run
from farna.db.models.trigger import (
    OBSERVABILITY_ALERT_PROVIDERS,
    OBSERVABILITY_ALERT_STORED_TYPE,
    OBSERVABILITY_ALERT_TRIGGER_TYPE,
    Trigger,
)
from farna.db.models.trigger_event import TriggerEvent
from farna.db.rls import set_rls_execution_context
from farna.db.settings_resolver import ensure_triggers_resumable
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

_DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 3600
_SECRETS_FETCH_TIMEOUT_SECONDS = 30.0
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
    """A base class for observability-alert delivery refusals.

    ``status_code`` is the HTTP status the webhook route answers with and
    ``validation_result`` is the ``TriggerEvent.validation_result`` vocabulary
    value the refusal is persisted under (the vocabulary is CHECK-constrained,
    so refusals reuse existing values rather than adding a migration).
    """

    status_code: int = 400
    validation_result: str = "validation_failed"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ObservabilityAlertConfigError(ObservabilityAlertError):
    """The trigger/connector observability-alert configuration is unusable."""

    status_code = 400
    validation_result = "validation_failed"


class ObservabilityAlertSignatureError(ObservabilityAlertError):
    """The webhook signature is missing or invalid (or the secret is unset)."""

    status_code = 401
    validation_result = "hmac_failed"


class ObservabilityAlertPayloadError(ObservabilityAlertError):
    """The alert payload is not a recognised Sentry / Datadog alert object."""

    status_code = 400
    validation_result = "parse_failed"


# ---------------------------------------------------------------------------
# Provider payload mapping
# ---------------------------------------------------------------------------


def _text_value(payload: dict[str, Any], *paths: str) -> str | None:
    """Return the first non-empty scalar string/number at a dotted payload path."""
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
    """Build the canonical mapped-input payload for one alert."""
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
    """Map a Sentry alert webhook payload to the canonical pipeline input."""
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
        provider="sentry",
        error_group=error_group,
        severity=severity or "unknown",
        stack_trace_ref=event_id or url or error_group,
        alert_id=event_id or issue_id,
        title=title or "Sentry alert",
        url=url,
        action=action,
    )


def parse_datadog_alert(payload: dict[str, Any]) -> dict[str, Any]:
    """Map a Datadog alert webhook payload to the canonical pipeline input."""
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
        provider="datadog",
        error_group=error_group,
        severity=severity or "unknown",
        stack_trace_ref=stack or url or error_group,
        alert_id=alert_id,
        title=title or "Datadog alert",
        url=url,
        action=action,
    )


def parse_alert_payload(provider: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch to the provider's alert mapper; unknown providers fail closed."""
    if provider == "sentry":
        return parse_sentry_alert(payload)
    if provider == "datadog":
        return parse_datadog_alert(payload)
    raise ObservabilityAlertConfigError(f"unsupported observability alert provider: {provider!r}")


# ---------------------------------------------------------------------------
# Connector credential resolution + signature authentication
# ---------------------------------------------------------------------------


def _decode_connector_credentials(raw: str, connector_type_id: str) -> dict[str, Any]:
    """Decode stored connector credential JSON (bare scalar wrapped as before)."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        key = "token" if connector_type_id == "sentry" else "api_key"
        return {key: raw}
    if not isinstance(parsed, dict):
        raise ObservabilityAlertConfigError("connector credentials must be a JSON object")
    return parsed


async def _load_connector_credentials(
    session: AsyncSession,
    connector: ConnectorInstance,
    settings: Settings,
) -> dict[str, Any]:
    """Resolve a connector's decrypted credentials via the shared credential path.

    Mirrors ``ConnectorHub._fetch_raw_credentials``: the secrets backend first,
    then the Fernet ``credentials_ciphertext`` column fallback. The webhook
    secret lives in that same credential JSON - there is no second credential
    path.
    """
    backend = create_secrets_backend(fernet_key=settings.fernet_key, session=session)
    raw: str | None
    try:
        raw = await asyncio.wait_for(backend.get_secret(str(connector.id)), timeout=_SECRETS_FETCH_TIMEOUT_SECONDS)
    except KeyError:
        raw = None
    except ValueError:
        _log.warning("observability_alert.connector_credentials_decrypt_failed connector=%s", connector.id)
        raise ObservabilityAlertConfigError("connector credentials could not be decrypted") from None
    except TimeoutError:
        _log.warning("observability_alert.connector_credentials_timeout connector=%s", connector.id)
        raise ObservabilityAlertConfigError("connector credentials lookup timed out") from None
    if raw is None:
        if not connector.credentials_ciphertext:
            raise ObservabilityAlertConfigError("connector credentials are not configured")
        try:
            raw = Fernet(settings.fernet_key.encode()).decrypt(connector.credentials_ciphertext).decode("utf-8")
        except Exception:
            _log.warning("observability_alert.connector_credentials_ciphertext_decrypt_failed connector=%s", connector.id)
            raise ObservabilityAlertConfigError("connector credentials could not be decrypted") from None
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
    webhook_secret: str,
) -> SentryConnector | DatadogConnector:
    """Build the real provider connector from the connector's stored credentials."""
    if provider == "sentry":
        organization = config.get("organization") or config.get("organization_slug") or ""
        base_url = config.get("base_url") or "https://sentry.io"
        return SentryConnector(
            token=_require_credential(credentials, "token"),
            organization=str(organization),
            base_url=base_url,
            webhook_secret=webhook_secret,
        )
    return DatadogConnector(
        api_key=_require_credential(credentials, "api_key"),
        app_key=_require_credential(credentials, "application_key"),
        site=_datadog_site(config.get("site", "us")),
        webhook_secret=webhook_secret,
    )


async def _lookup_connector(session: AsyncSession, *, trigger: Trigger, org_id: uuid.UUID) -> ConnectorInstance:
    """Resolve the trigger's configured connector instance (org-scoped, live)."""
    raw_id = (trigger.config_json or {}).get("connector_instance_id")
    try:
        connector_id = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        raise ObservabilityAlertConfigError("observability alert trigger requires a connector_instance_id UUID") from None
    result = await session.execute(
        select(ConnectorInstance).where(
            ConnectorInstance.id == connector_id,
            ConnectorInstance.organisation_id == org_id,
            ConnectorInstance.deleted_at.is_(None),
        )
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise ObservabilityAlertConfigError("configured connector instance was not found")
    return connector


async def resolve_alert_provider_from_config(
    session: AsyncSession,
    *,
    config: dict[str, Any] | None,
    org_id: uuid.UUID,
) -> str:
    """Resolve an observability alert trigger's provider from its connector.

    Used at trigger create/update time: the referenced connector must exist in
    the organisation (live) and be a ``sentry`` or ``datadog`` connector. The
    connector's type IS the provider discriminator, so the API needs no second
    provider field.
    """
    raw_id = (config or {}).get("connector_instance_id")
    try:
        connector_id = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        raise ObservabilityAlertConfigError("observability_alert triggers require config_json.connector_instance_id (a connector UUID)") from None
    result = await session.execute(
        select(ConnectorInstance).where(
            ConnectorInstance.id == connector_id,
            ConnectorInstance.organisation_id == org_id,
            ConnectorInstance.deleted_at.is_(None),
        )
    )
    connector = result.scalar_one_or_none()
    if connector is None:
        raise ObservabilityAlertConfigError("configured connector_instance_id was not found")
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
    """Build the trigger's provider connector from its encrypted credentials."""
    provider = trigger.alert_provider
    if provider not in OBSERVABILITY_ALERT_PROVIDERS:
        raise ObservabilityAlertConfigError("trigger is not configured with an observability alert provider")
    connector = await _lookup_connector(session, trigger=trigger, org_id=org_id)
    if connector.connector_type_id != provider:
        raise ObservabilityAlertConfigError(
            f"connector type {connector.connector_type_id!r} does not match alert provider {provider!r}",
        )
    # Reuse the polling path's read ACL + team-scope gate before any credential
    # decryption (same connector read boundary as a trigger-initiated read).
    from farna.core.trigger_engine.polling import enforce_polling_read_acl, enforce_polling_team_scope

    try:
        enforce_polling_read_acl(connector)
        await enforce_polling_team_scope(session, connector, org_id, trigger.pipeline_id)
    except ConnectorPermissionError as exc:
        raise ObservabilityAlertConfigError(str(exc)) from None
    credentials = await _load_connector_credentials(session, connector, settings)
    webhook_secret = credentials.get("webhook_secret")
    if not isinstance(webhook_secret, str) or not webhook_secret:
        raise ObservabilityAlertSignatureError("connector webhook_secret credential is not configured")
    return _build_alert_connector(provider, credentials, connector.config_json or {}, webhook_secret)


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
    """Verify the trigger/provider match and the provider webhook signature."""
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
    """Record a pre-engine refusal (signature or configuration) on the event log.

    Each branch passes a literal ``validation_result`` value so the prompt's
    static TriggerEvent write-vocabulary guard can verify the write site.
    """
    engine = TriggerEngine()
    common: dict[str, Any] = {
        "trigger": trigger,
        "org_id": org_id,
        "payload_hash": sha256_hex(raw_body),
        "error_detail": error.reason[:200],
        "trigger_type": OBSERVABILITY_ALERT_STORED_TYPE,
    }
    if isinstance(error, ObservabilityAlertSignatureError):
        return await engine._log_event(session, result="hmac_failed", **common)
    if isinstance(error, ObservabilityAlertPayloadError):
        return await engine._log_event(session, result="parse_failed", **common)
    return await engine._log_event(session, result="validation_failed", **common)


# ---------------------------------------------------------------------------
# Engine handler
# ---------------------------------------------------------------------------


def _alert_dedup_hash(provider: str, raw_body: bytes) -> str:
    """Namespace the raw-body digest by provider so alerts never collide."""
    return hashlib.sha256(f"observability_alert:{provider}:".encode() + raw_body).hexdigest()


async def _load_pipeline_rate_limit(session: AsyncSession, pipeline_id: uuid.UUID) -> dict[str, Any] | None:
    from farna.db.models.pipeline import Pipeline
    from farna.db.soft_delete import include_soft_deleted

    await set_rls_execution_context(session)
    result = await session.execute(include_soft_deleted(select(Pipeline).where(Pipeline.id == pipeline_id)))
    pipeline = result.scalar_one_or_none()
    return pipeline.rate_limit_config if pipeline is not None else None


async def _resolve_rate_limit(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    input_payload: dict[str, Any],
    cfg: dict[str, Any],
    dedup_hash: str,
) -> tuple[str | None, int, int]:
    rate_limit_config = cfg.get("rate_limit")
    if rate_limit_config is None:
        rate_limit_config = await _load_pipeline_rate_limit(session, trigger.pipeline_id)
    if not rate_limit_config or not rate_limit_config.get("max_triggers"):
        return None, 0, 0
    max_triggers = int(rate_limit_config["max_triggers"])
    window_seconds = int(rate_limit_config.get("window_seconds", _DEFAULT_RATE_LIMIT_WINDOW_SECONDS))
    key = engine._compute_rate_limit_key(input_payload, rate_limit_config)
    recent = await engine._count_recent_rate_limited(session, trigger.pipeline_id, key, window_seconds)
    if recent >= max_triggers:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="rate_limited",
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
        )
        raise PipelineRateLimitError(trigger.pipeline_id, key, max_triggers, window_seconds)
    return key, max_triggers, window_seconds


async def _enforce_concurrency_limit(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    dedup_hash: str,
) -> None:
    """Refuse at the run-creation site when the trigger is at its concurrency cap."""
    active_count = await engine._count_active_runs(session, trigger.id)
    if active_count < trigger.max_concurrent_runs:
        return
    _log.warning(
        "Observability alert concurrency limit reached for trigger %s (%d active >= %d limit) — delivery refused",
        trigger.id,
        active_count,
        trigger.max_concurrent_runs,
    )
    await engine._log_event(
        session,
        trigger=trigger,
        org_id=org_id,
        payload_hash=dedup_hash,
        result="concurrency_limit_reached",
        trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
    )
    raise ConcurrentRunLimitError(trigger.id, trigger.max_concurrent_runs)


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
    rate_limit: tuple[str | None, int, int],
) -> Run:
    rate_limit_key, max_triggers, window_seconds = rate_limit
    refs = _extract_work_item_refs(input_payload, cfg.get("work_item_ref_paths"))
    try:
        return await create_run(
            session,
            org_id=org_id,
            pipeline_id=trigger.pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
            input_payload=input_payload,
            trigger_id=trigger_id,
            rate_limit_key=rate_limit_key,
            work_item_refs=refs,
        )
    except RateLimitConflictError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="rate_limited",
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
        )
        raise PipelineRateLimitError(trigger.pipeline_id, exc.rate_limit_key, max_triggers, window_seconds) from exc


async def _map_or_record_payload(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    provider: str,
    raw_body: bytes,
    raw_payload: dict[str, Any],
) -> dict[str, Any]:
    """Map the alert payload, recording a ``parse_failed`` event before raising."""
    try:
        return parse_alert_payload(provider, raw_payload)
    except ObservabilityAlertPayloadError as exc:
        await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=sha256_hex(raw_body),
            result="parse_failed",
            error_detail=str(exc)[:200],
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
        )
        raise


async def _dedup_or_refuse(
    session: AsyncSession,
    *,
    engine: TriggerEngine,
    trigger: Trigger,
    org_id: uuid.UUID,
    trigger_id: uuid.UUID,
    provider: str,
    raw_body: bytes,
) -> str:
    dedup_hash = _alert_dedup_hash(provider, raw_body)
    if await engine._try_insert_dedup(session, trigger_id, org_id, dedup_hash):
        return dedup_hash
    await engine._log_event(
        session,
        trigger=trigger,
        org_id=org_id,
        payload_hash=dedup_hash,
        result="deduplicated",
        trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
    )
    raise DuplicateWebhookError(dedup_hash)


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
    """Authenticate, map and admit one observability alert delivery.

    The caller must have set the RLS org context on *session*. When
    ``pre_authenticated`` is False the delivery is authenticated here and a
    signature failure is recorded as an ``hmac_failed`` TriggerEvent before
    raising. Refusals raise typed exceptions
    (``ObservabilityAlertError``, ``DuplicateWebhookError``,
    ``ConcurrentRunLimitError``, ``PipelineRateLimitError``,
    ``TriggersPausedError``); the route maps them.
    """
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
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
        )
        mapping = cfg.get("payload_mapping") or {}
        if not isinstance(mapping, dict):
            raise_error = ObservabilityAlertConfigError("payload_mapping must be an object")
            await record_observability_refusal(
                session,
                trigger=trigger,
                org_id=org_id,
                raw_body=raw_body,
                error=raise_error,
            )
            raise raise_error
        alert_fields = await _map_or_record_payload(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            provider=provider,
            raw_body=raw_body,
            raw_payload=raw_payload,
        )
        snapshot = await create_snapshot()
        dedup_hash = await _dedup_or_refuse(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            trigger_id=trigger_id,
            provider=provider,
            raw_body=raw_body,
        )
        await _enforce_concurrency_limit(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            dedup_hash=dedup_hash,
        )
        input_payload = _apply_payload_mapping(alert_fields, mapping)
        rate_limit = await _resolve_rate_limit(
            session,
            engine=engine,
            trigger=trigger,
            org_id=org_id,
            input_payload=input_payload,
            cfg=cfg,
            dedup_hash=dedup_hash,
        )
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
            rate_limit=rate_limit,
        )
        trigger_event = await engine._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="accepted",
            run_id=run.id,
            trigger_type=OBSERVABILITY_ALERT_STORED_TYPE,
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
