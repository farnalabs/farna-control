"""Tracker-event intake adapter (FAR-2960).

Maps a Linear, Jira or GitHub Issues webhook event to a canonical ticket id and
work-item reference, authenticates the delivery against the trigger's shared
secret, and refuses events that do not represent a work item the pipeline should
act on. The companion ``TriggerEngine.handle_tracker_event`` records the outcome
on the trigger event log, deduplicates on the provider delivery id, and starts
the run with the ticket id as its input contract.

Dependency note: the work-selector / field-mapping module delivered by FAR-2931
is not on ``main`` yet, so the per-provider field mapping lives here inside the
intake adapter and is deliberately self-contained. When the selector lands, this
module can delegate to its mapping shape — nothing else in the intake path
depends on it.

Authentication schemes accepted per provider (all HMAC-SHA256 over the exact raw
request body, keyed by the trigger's ``hmac_secret``):

* GitHub Issues — ``X-Hub-Signature-256: sha256=<hex>``; delivery id header
  ``X-GitHub-Delivery``; event-type header ``X-GitHub-Event`` (must be
  ``issues``).
* Linear — ``Linear-Signature: <hex>`` (no prefix); delivery id header
  ``Linear-Delivery``; event type from the payload ``type`` (must be ``Issue``).
* Jira — ``X-Hub-Signature: sha256=<hex>`` (or a bare hex digest); delivery id
  header ``X-Atlassian-Webhook-Identifier``; event type from the payload
  ``webhookEvent`` (must be a ``jira:issue_*`` event).

Any provider may instead authenticate with the Farna Control shared-secret
scheme (``X-Farna-Control-Webhook-Secret`` + ``X-Farna-Control-Timestamp``,
HMAC over ``<timestamp>.<body>``) when its own signature header is absent. A
present provider signature is always verified strictly and never silently
downgraded to the shared-secret scheme.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from farna.db.lifecycle_refs import canonicalise_ref

_log = logging.getLogger(__name__)

#: The tracker providers this intake adapter accepts.
TRACKER_PROVIDERS: tuple[str, ...] = ("linear", "jira", "github")

#: Dedup TTL for a provider delivery id. Provider webhooks can retry for hours,
#: so the delivery-id dedup window is a day rather than the generic 5-minute
#: payload-hash window.
TRACKER_DEDUP_TTL_SECONDS = 60 * 60 * 24

#: The Farna Control shared-secret scheme's replay window (±300s), matching the
#: generic webhook route's ``X-Farna-Control-Timestamp`` contract.
_SHARED_SECRET_WINDOW_SECONDS = 300

_SHA256_PREFIX = "sha256="

#: Default actionable actions per provider. Configurable through the trigger's
#: ``config_json.tracker_actions`` allowlist (see ``_allowed_actions``).
_DEFAULT_ACTIONS: dict[str, frozenset[str]] = {
    # GitHub Issues fires an ``issues`` event with one of these actions.
    "github": frozenset({"opened", "reopened"}),
    # Linear sends ``create`` / ``update`` / ``remove``; ``remove`` is never
    # actionable for a run intake.
    "linear": frozenset({"create", "update"}),
    # Jira sends the full ``webhookEvent`` string as the action.
    "jira": frozenset({"jira:issue_created", "jira:issue_updated"}),
}

#: The work-item ref kind stamped on a run for each provider.
_REF_KIND: dict[str, str] = {
    "github": "github_issue",
    "linear": "linear",
    "jira": "jira",
}

#: Default dotted-path field mapping per provider. The ticket id maps directly;
#: the ``event_type`` path is payload-based (GitHub uses a header instead) and
#: ``state`` is the provider's issue-state name used by the optional
#: ``tracker_states`` allowlist.
_FIELD_PATHS: dict[str, dict[str, str]] = {
    "github": {
        "ticket_id": "issue.number",
        "action": "action",
        "event_type": "action",
        "state": "issue.state",
        "title": "issue.title",
        "url": "issue.html_url",
    },
    "linear": {
        "ticket_id": "data.identifier",
        "action": "action",
        "event_type": "type",
        "state": "data.state.name",
        "title": "data.title",
        "url": "data.url",
    },
    "jira": {
        "ticket_id": "issue.key",
        "action": "webhookEvent",
        "event_type": "webhookEvent",
        "state": "issue.fields.status.name",
        "title": "issue.fields.summary",
        "url": "",
    },
}

#: Delivery-id headers per provider, in preference order.
_DELIVERY_HEADERS: dict[str, tuple[str, ...]] = {
    "github": ("x-github-delivery",),
    "linear": ("linear-delivery", "x-linear-delivery"),
    "jira": ("x-atlassian-webhook-identifier", "x-request-id"),
}

_OVERRIDABLE_MAPPING_KEYS: tuple[str, ...] = ("ticket_id", "action", "event_type", "state", "title", "url")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TrackerIntakeError(Exception):
    """A tracker delivery was refused; the reason is recorded on the event log.

    ``status_code`` is the HTTP status the intake route answers with and
    ``validation_result`` is the ``TriggerEvent.validation_result`` vocabulary
    value the refusal is persisted under (the vocabulary is CHECK-constrained,
    so refusals reuse existing values rather than adding a migration).
    """

    status_code: int = 400
    validation_result: str = "parse_failed"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TrackerAuthError(TrackerIntakeError):
    """The provider signature / shared secret did not authenticate the delivery."""

    status_code = 401
    validation_result = "hmac_failed"


class TrackerPayloadError(TrackerIntakeError):
    """The event body is unparseable or cannot yield a ticket id."""

    status_code = 400
    validation_result = "parse_failed"


class TrackerEventNotActionableError(TrackerIntakeError):
    """The event does not represent a work item this pipeline should act on."""

    status_code = 400
    validation_result = "event_type_not_accepted"


# ---------------------------------------------------------------------------
# Resolved event
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrackerEvent:
    """A validated, mapped tracker delivery ready to start a run."""

    provider: str
    provider_event_type: str
    delivery_id: str | None
    action: str
    ticket_id: str
    ref_kind: str
    work_item_ref: str
    state: str | None
    raw_payload_hash: str
    dedup_key: str
    input_payload: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# HMAC helpers
# ---------------------------------------------------------------------------


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_hex(secret: str, data: bytes) -> str:
    return hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()


def _compare(header: str | None, expected: str) -> bool:
    if header is None:
        return False
    return hmac.compare_digest(expected.encode(), header.encode())


def _verify_prefixed_signature(raw_body: bytes, secret: str, header: str | None) -> bool:
    """Verify a ``sha256=<hex>`` HMAC over ``raw_body`` (GitHub / Jira scheme)."""
    if header is None or not header.startswith(_SHA256_PREFIX):
        return False
    return _compare(header, _SHA256_PREFIX + _hmac_hex(secret, raw_body))


def _verify_bare_signature(raw_body: bytes, secret: str, header: str | None) -> bool:
    """Verify a bare hex HMAC over ``raw_body`` (Linear scheme)."""
    return _compare(header, _hmac_hex(secret, raw_body))


def _verify_prefixed_or_bare_signature(raw_body: bytes, secret: str, header: str | None) -> bool:
    """Accept either ``sha256=<hex>`` or a bare hex digest (Jira variants)."""
    if header is not None and header.startswith(_SHA256_PREFIX):
        return _verify_prefixed_signature(raw_body, secret, header)
    return _verify_bare_signature(raw_body, secret, header)


def _verify_shared_secret(lower_headers: Mapping[str, str], secret: str, raw_body: bytes) -> bool:
    """Verify the Farna Control shared-secret scheme over ``<timestamp>.<body>``."""
    timestamp_header = lower_headers.get("x-farna-control-timestamp")
    signature = lower_headers.get("x-farna-control-webhook-secret")
    if timestamp_header is None or signature is None:
        return False
    try:
        timestamp = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - timestamp) > _SHARED_SECRET_WINDOW_SECONDS:
        return False
    signed = f"{timestamp}.".encode() + raw_body
    return _compare(signature, _SHA256_PREFIX + _hmac_hex(secret, signed))


@dataclass(frozen=True)
class _ProviderAuth:
    """How one tracker provider's deliveries are authenticated.

    ``verify`` is the provider-specific signature verifier; ``missing`` and
    ``failed`` are the refusal reasons used when the signature header is absent
    (and the shared-secret fallback does not authenticate) or present but wrong.
    """

    header: str
    verify: Callable[[bytes, str, str | None], bool]
    missing: str
    failed: str


#: Per-provider authentication spec: the signature header to read, the verifier
#: for that scheme, and the refusal reasons.
_PROVIDER_AUTH: dict[str, _ProviderAuth] = {
    "github": _ProviderAuth(
        header="x-hub-signature-256",
        verify=_verify_prefixed_signature,
        missing="missing X-Hub-Signature-256 header",
        failed="GitHub signature verification failed",
    ),
    "linear": _ProviderAuth(
        header="linear-signature",
        verify=_verify_bare_signature,
        missing="missing Linear-Signature header",
        failed="Linear signature verification failed",
    ),
    "jira": _ProviderAuth(
        header="x-hub-signature",
        verify=_verify_prefixed_or_bare_signature,
        missing="missing X-Hub-Signature header",
        failed="Jira signature verification failed",
    ),
}


def _authenticate_provider_signature(
    spec: _ProviderAuth,
    *,
    lower_headers: Mapping[str, str],
    secret: str,
    raw_body: bytes,
) -> None:
    """Verify the provider signature, or the shared-secret scheme when absent."""
    signature = lower_headers.get(spec.header)
    if signature is not None:
        if spec.verify(raw_body, secret, signature):
            return
        raise TrackerAuthError(spec.failed)
    if _verify_shared_secret(lower_headers, secret, raw_body):
        return
    raise TrackerAuthError(spec.missing)


def authenticate_tracker_delivery(
    *,
    provider: str,
    secret: str | None,
    headers: Mapping[str, str],
    raw_body: bytes,
) -> None:
    """Authenticate a tracker delivery, raising :class:`TrackerAuthError` on failure.

    A tracker delivery must be authenticated: a trigger with no secret configured
    is refused (unlike the generic webhook route, which accepts HMAC-less
    triggers by design). The provider-specific signature header is verified
    strictly when present; the Farna Control shared-secret scheme is accepted
    only when that header is absent.
    """
    if not secret:
        raise TrackerAuthError("trigger has no shared secret configured; tracker deliveries must be authenticated")
    spec = _PROVIDER_AUTH.get(provider)
    if spec is None:
        raise TrackerPayloadError(f"unsupported tracker provider {provider!r}")
    lower = {str(key).lower(): value for key, value in headers.items()}
    _authenticate_provider_signature(spec, lower_headers=lower, secret=secret, raw_body=raw_body)


# ---------------------------------------------------------------------------
# Payload mapping
# ---------------------------------------------------------------------------


def _extract(payload: Mapping[str, Any], path: str) -> Any:
    """Extract a nested value using dot notation, returning None when absent."""
    if not path:
        return None
    value: Any = payload
    for part in path.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _field_paths(provider: str, config: Mapping[str, Any]) -> dict[str, str]:
    """Return the provider's field mapping, with ``tracker_mapping`` overrides."""
    paths = dict(_FIELD_PATHS[provider])
    overrides = config.get("tracker_mapping")
    if isinstance(overrides, Mapping):
        for key in _OVERRIDABLE_MAPPING_KEYS:
            override = overrides.get(key)
            if isinstance(override, str) and override.strip():
                paths[key] = override.strip()
    return paths


def _allowed_actions(provider: str, config: Mapping[str, Any]) -> frozenset[str]:
    """Resolve the actionable-action allowlist for a provider."""
    configured = config.get("tracker_actions")
    if isinstance(configured, (list, tuple, set, frozenset)):
        actions = frozenset(str(item) for item in configured if str(item).strip())
        if actions:
            return actions
    return _DEFAULT_ACTIONS[provider]


def _delivery_id(provider: str, lower_headers: Mapping[str, str]) -> str | None:
    for header in _DELIVERY_HEADERS[provider]:
        value = lower_headers.get(header)
        if value:
            return value
    return None


def _dedup_key(provider: str, delivery_id: str | None, raw_body: bytes) -> str:
    """Dedup key: the provider delivery id when present, else the body hash.

    A provider replay carries the same delivery id, so keying on it deduplicates
    retries even when the redelivered body differs in volatile fields. Without a
    delivery id the raw body hash is the honest fallback.
    """
    if delivery_id:
        return _sha256_hex(f"tracker:{provider}:{delivery_id}".encode())
    return _sha256_hex(raw_body)


def _issue_identity(provider: str, payload: Mapping[str, Any], paths: Mapping[str, str]) -> str:
    """Extract and canonicalise the provider's ticket reference.

    GitHub issues are ``owner/repo#123`` (the repo qualifies the number); Linear
    and Jira use the provider's issue identifier/key.
    """
    raw_ticket = _extract(payload, paths["ticket_id"])
    if provider == "github":
        if raw_ticket is None or not str(raw_ticket).strip():
            raise TrackerPayloadError("GitHub event carries no issue number")
        repo = _extract(payload, "repository.full_name")
        raw_ref = f"{repo}#{raw_ticket}" if isinstance(repo, str) and repo.strip() else str(raw_ticket)
    else:
        if raw_ticket is None or not str(raw_ticket).strip():
            raise TrackerPayloadError(f"{provider.capitalize()} event carries no issue identifier")
        raw_ref = str(raw_ticket)
    try:
        return canonicalise_ref(_REF_KIND[provider], raw_ref)
    except ValueError as exc:
        raise TrackerPayloadError(f"{provider} issue reference is invalid: {exc}") from exc


def _resolve_event_type_and_action(
    provider: str,
    payload: Mapping[str, Any],
    paths: Mapping[str, str],
    lower_headers: Mapping[str, str],
) -> tuple[str, str]:
    """Return ``(provider_event_type, action)`` or raise when not an issue event."""
    if provider == "github":
        event_type = lower_headers.get("x-github-event")
        if event_type != "issues":
            raise TrackerEventNotActionableError(f"GitHub event type {event_type!r} is not an issues event")
        action = _extract(payload, paths["action"])
        if not isinstance(action, str) or not action.strip():
            raise TrackerPayloadError("GitHub issues event carries no action")
        return event_type, action

    if provider == "linear":
        event_type = _extract(payload, paths["event_type"])
        if event_type != "Issue":
            raise TrackerEventNotActionableError(f"Linear event type {event_type!r} is not an Issue event")
        action = _extract(payload, paths["action"])
        if not isinstance(action, str) or not action.strip():
            raise TrackerPayloadError("Linear issue event carries no action")
        return str(event_type), action

    # Jira
    event_type = _extract(payload, paths["event_type"])
    if not isinstance(event_type, str) or not event_type.startswith("jira:issue_"):
        raise TrackerEventNotActionableError(f"Jira event {event_type!r} is not an issue event")
    return event_type, event_type


def map_tracker_event(
    *,
    provider: str,
    config: Mapping[str, Any],
    headers: Mapping[str, str],
    raw_body: bytes,
    raw_payload: Mapping[str, Any],
) -> TrackerEvent:
    """Map a validated tracker delivery to a :class:`TrackerEvent`.

    Raises :class:`TrackerPayloadError` for an unparseable / ticket-less event
    and :class:`TrackerEventNotActionableError` for an event that is not a
    work-item event (wrong event type, non-actionable action, or an issue state
    outside a configured ``tracker_states`` allowlist).
    """
    if provider not in TRACKER_PROVIDERS:
        raise TrackerPayloadError(f"unsupported tracker provider {provider!r}")

    lower_headers = {str(key).lower(): value for key, value in headers.items()}
    paths = _field_paths(provider, config)
    provider_event_type, action = _resolve_event_type_and_action(provider, raw_payload, paths, lower_headers)

    allowed = _allowed_actions(provider, config)
    if action not in allowed:
        raise TrackerEventNotActionableError(f"{provider} action {action!r} is not actionable (allowed: {sorted(allowed)})")

    state = _extract(raw_payload, paths["state"])
    state_value = str(state) if isinstance(state, str) and state.strip() else None
    configured_states = config.get("tracker_states")
    if isinstance(configured_states, (list, tuple, set, frozenset)):
        states = {str(item) for item in configured_states if str(item).strip()}
        if states and state_value not in states:
            raise TrackerEventNotActionableError(f"{provider} issue state {state_value!r} is outside tracker_states {sorted(states)}")

    ticket_id = _issue_identity(provider, raw_payload, paths)
    delivery_id = _delivery_id(provider, lower_headers)

    tracker_event_payload: dict[str, Any] = {
        "provider": provider,
        "event_type": provider_event_type,
        "action": action,
        "delivery_id": delivery_id,
    }
    if state_value is not None:
        tracker_event_payload["state"] = state_value
    title = _extract(raw_payload, paths["title"])
    if isinstance(title, str) and title.strip():
        tracker_event_payload["title"] = title
    url = _extract(raw_payload, paths["url"])
    if isinstance(url, str) and url.strip():
        tracker_event_payload["url"] = url

    input_payload: dict[str, Any] = {
        "ticket_id": ticket_id,
        "work_item": {"kind": _REF_KIND[provider], "ref": ticket_id},
        "tracker_event": tracker_event_payload,
    }

    return TrackerEvent(
        provider=provider,
        provider_event_type=provider_event_type,
        delivery_id=delivery_id,
        action=action,
        ticket_id=ticket_id,
        ref_kind=_REF_KIND[provider],
        work_item_ref=ticket_id,
        state=state_value,
        raw_payload_hash=_sha256_hex(raw_body),
        dedup_key=_dedup_key(provider, delivery_id, raw_body),
        input_payload=input_payload,
    )
