"""TriggerEngine - webhook validation, deduplication, flood protection, and run creation.

Webhook processing pipeline:
  1. Load trigger config from DB (with FOR UPDATE lock)
  2. X-Farna-Control-Timestamp replay window check (±300s)
  3. HMAC-SHA256 validation over timestamp.body (if hmac_secret configured)
  4. Event filtering — accepted_events presence check + optional event_filters
     value check (dotted payload path → allowed values) + optional
     event_exclude_filters check (dotted payload path with list projection →
     excluded values); a non-matching payload is logged, records an
     ``event_type_not_accepted`` / ``event_value_filter_not_accepted``
     TriggerEvent, and raises without creating a run
  5. Pre-trigger guardrail pass (FAR-214) — at the trigger boundary, BEFORE the
     dedup insert. A ``block``-action guardrail reject-and-retries: a
     ``guardrail_blocked`` TriggerEvent is recorded, the raw payload is stored
     for replay, and ``GuardrailBlockedAtIntakeError`` is raised (maps to a 4xx
     at the route boundary) — no run, no dedup slot consumed. A ``redact``-action
     guardrail applies its masks at intake so the payload that proceeds is
     post-redaction. ``warn``/``observe`` are advisory (logged, delivery
     proceeds). Replays re-run the pass detection-only.
  6. Deduplication (WebhookDedupHash - canonical POST-guardrail payload hash,
     5-min TTL)
  6b. CI-failure coalescing (FAR-1034) - a repeat CI-failure (Branch Fixer)
      event for the same PR + head SHA within a configurable window (default
      1h) is suppressed via the same WebhookDedupHash table keyed on a
      SHA-256 digest of the stable ``(prNumber, headSha)`` subset instead of
      the volatile runUrl-bearing payload hash. Subject to the same
      ``coalesce_pending`` kill switch as the D2 coalesce. The suppression
      logs a ``coalesced`` TriggerEvent and raises ``CiFailureCoalescedError``
      (the route COMMITS the audit event inside its transaction and acks the
      sender with a handled 202).
  7. Flood protection (concurrent run count vs. trigger.max_concurrent_runs) —
     REFUSED at the run-creation site (``ConcurrentRunLimitError`` → 429)
     rather than queued, so the declared cap actually bounds run creation (no
     run is created when the trigger is at its limit)
  8. Payload mapping (dot-notation path → input_payload key)
  9. Create Run + TriggerEvent in one transaction
 10. Dedup hash committed with run (single atomic unit)

All outcomes (pass and fail) are recorded as a TriggerEvent row, with three
exceptions documented here for accuracy:
  * Paused deliveries (org-wide kill-switch) do NOT write a TriggerEvent in the
    engine — the route's in-transaction catch is the single writer and commits
    a ``validation_result='paused'`` row.
  * Other failure events (hmac_failed, timestamp_expired, ...) ARE written by
    the engine, but the caller's transaction may roll them back when it maps
    the typed exception to an HTTP response (a documented pre-existing
    limitation, out of scope for the pause feature).
  * Guardrail-blocked deliveries (``guardrail_blocked``) are written by the
    engine and COMMIT: the route catches ``GuardrailBlockedAtIntakeError``
    inside its transaction (mirroring the paused pattern), so the event and the
    stored raw payload survive the 4xx response.
The caller is responsible for background execution of the created run.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.connectors.base import ConnectorQuery
from farna.core.connector_hub.locking import _uuid_to_lock_keys
from farna.core.exceptions import RateLimitConflictError
from farna.core.library.branch_fixer import PUSH_MODE_KEY, extract_push_mode
from farna.core.release_channels import (
    is_routable_channel,
    resolve_channel_binding,
)
from farna.core.run_admission import (
    coalesce_enabled,
    count_trigger_slot_occupancy,
    derive_ci_failure_coalesce_key,
    derive_webhook_coalesce_key,
    evaluate_backpressure,
    has_in_flight_ci_failure_run,
)
from farna.core.trigger_engine.tracker_intake import (
    TRACKER_DEDUP_TTL_SECONDS,
    TRACKER_PROVIDERS,
    TrackerAuthError,
    TrackerEvent,
    TrackerEventNotActionableError,
    TrackerPayloadError,
    authenticate_tracker_delivery,
    map_tracker_event,
)
from farna.db.crud.daily_run_count import BUDGET_RESERVATION_EVENT_RESULT, BudgetReservationExceededError
from farna.db.crud.pipeline_snapshot_versioning import (
    resolve_snapshot_for_channel,
)
from farna.db.crud.run import WorkItemRefsRequiredError, coalesce_pending_run, create_run
from farna.db.lifecycle_refs import _RESERVED_INPUT_PAYLOAD_KEYS, canonical_work_item_id
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.run import Run
from farna.db.models.trigger import (
    OBSERVABILITY_ALERT_STORED_TYPE,
    OBSERVABILITY_ALERT_TRIGGER_TYPE,
    Trigger,
)
from farna.db.models.trigger_event import TriggerEvent
from farna.db.models.webhook import WebhookDedupHash, WebhookPayload
from farna.db.rls import set_rls_execution_context
from farna.db.settings_resolver import ensure_triggers_resumable
from farna.db.unique_violation import is_unique_violation
from farna.util import sanitise_log_value

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TriggerNotFoundError(KeyError):
    def __init__(self, trigger_id: uuid.UUID) -> None:
        super().__init__(str(trigger_id))
        self.trigger_id = trigger_id


class TriggerInactiveError(RuntimeError):
    def __init__(self, trigger_id: uuid.UUID) -> None:
        super().__init__(f"Trigger {trigger_id} is not active")
        self.trigger_id = trigger_id


class TriggerConfigInvalidError(RuntimeError):
    """The trigger's ``config_json`` is not a JSON object (schema drift / manual edit).

    Raised by the shared bootstrap helper so EVERY delivery path (webhook
    receive, unauthenticated AND authenticated replay, Slack) 400s uniformly
    instead of ``AttributeError``-ing on the ``.get`` reads downstream.
    """

    def __init__(self, trigger_id: uuid.UUID) -> None:
        super().__init__(f"Trigger {trigger_id} has an invalid config_json (expected a JSON object)")
        self.trigger_id = trigger_id


class HmacValidationError(PermissionError):
    def __init__(self) -> None:
        super().__init__("HMAC-SHA256 signature is missing or invalid")


class TimestampExpiredError(PermissionError):
    def __init__(self, detail: str = "X-Farna-Control-Timestamp is outside the ±300s replay window") -> None:
        super().__init__(detail)


class DuplicateWebhookError(RuntimeError):
    def __init__(self, payload_hash: str) -> None:
        super().__init__(f"Duplicate webhook payload: {payload_hash}")
        self.payload_hash = payload_hash


# FAR-1034: the CI-failure coalesce gate reuses the dedup seam (same insert),
# but the delivery was HANDLED (suppressed as a no-op), not rejected-as-retry.
# A distinct subtype lets the webhook route COMMIT the auditable
# ``coalesced`` TriggerEvent inside its transaction instead of rolling back
# with the exception (matching the GuardrailBlockedAtIntakeError pattern),
# then ack the sender with an honest handled-202 — it must never loop on a
# retry of the very duplicates the gate exists to quiet.
class CiFailureCoalescedError(DuplicateWebhookError):
    def __init__(self, ci_key: str) -> None:
        super().__init__(ci_key)
        self.ci_key = ci_key


class ConcurrentRunLimitError(RuntimeError):
    def __init__(self, trigger_id: uuid.UUID, limit: int) -> None:
        super().__init__(f"Trigger {trigger_id} already has {limit} concurrent run(s); limit reached")
        self.trigger_id = trigger_id
        self.limit = limit


class PipelineRateLimitError(RuntimeError):
    def __init__(self, pipeline_id: uuid.UUID, key: str | None, max_triggers: int, window_seconds: int) -> None:
        super().__init__(f"Pipeline {pipeline_id} rate limit exceeded: {max_triggers} triggers per {window_seconds}s for key {key}")
        self.pipeline_id = pipeline_id
        self.key = key
        self.max_triggers = max_triggers
        self.window_seconds = window_seconds


class PipelineBackpressureError(RuntimeError):
    """Trigger dispatch refused run creation — pipeline queue over limits (FAR-604).

    Raised by the webhook path when :func:`farna.core.run_admission.evaluate_backpressure`
    decides the pipeline's pending queue is over depth or age limits. The
    delivery is NOT accepted (the sender retries); a ``backpressure_skipped``
    TriggerEvent is recorded first so the skip is auditable, never silent.
    """

    def __init__(self, pipeline_id: uuid.UUID, reason: str) -> None:
        super().__init__(f"Pipeline {pipeline_id} is backpressured; run not created ({reason})")
        self.pipeline_id = pipeline_id
        self.reason = reason


class ReplayNotFoundError(KeyError):
    def __init__(self, event_id: uuid.UUID) -> None:
        super().__init__(str(event_id))
        self.event_id = event_id


class TriggerBusyError(RuntimeError):
    """Raised when a concurrent dispatch for the same trigger is already in progress."""

    def __init__(self, trigger_id: uuid.UUID) -> None:
        super().__init__(f"Trigger {trigger_id} is busy - another dispatch is in progress")
        self.trigger_id = trigger_id


class EventNotAcceptedError(RuntimeError):
    """Raised when the delivery payload does not satisfy the trigger's event acceptance config.

    Covers the ``accepted_events`` presence check (none of the configured
    event-type keys found in the payload), the ``event_filters`` value check
    (a dotted-path value outside the allowlist) and the
    ``event_exclude_filters`` value check (a dotted-path value, or any value
    inside a projected list, inside the exclude list). The audit ``TriggerEvent`` is
    written inside the same session and committed via the in-transaction catch
    at the route boundary (mirroring ``GuardrailBlockedAtIntakeError``), so the
    rejection is always visible in the event log.

    Maps to **HTTP 400 Bad Request** at the webhook and replay route boundaries:
    the sender's payload does not match what the trigger accepts — a client/shape
    problem, not a server fault.
    """

    def __init__(self, trigger_id: uuid.UUID, *, reason: str) -> None:
        super().__init__(f"Trigger {trigger_id}: {reason}")
        self.trigger_id = trigger_id
        self.reason = reason


class WorkItemRefsRequiredHTTPError(HTTPException):
    """422 for a ``work_item_refs_required`` pipeline that received no refs.

    FAR-794 slice 2b: a pipeline whose ``run_context_defaults`` declares
    ``work_item_refs_required: true`` refuses a webhook/replay delivery that
    supplied no work-item refs. The refusal is REJECT-and-retry, not
    acked-as-accepted, so the delivery must answer a typed 422.

    Subclasses ``HTTPException`` (status 422, detail
    ``{"error": "work_item_refs_required", "pipeline_id": ...}``) so every
    existing caller's ``except HTTPException`` passthrough still surfaces the
    refusal verbatim, while the webhook receive + replay routes can distinguish
    it from any other 422 and re-record the ``required_refs_missing``
    TriggerEvent AFTER the main transaction unwinds (FAR-1916). The engine's
    own in-transaction write rolls back with the unwinding 422, so without the
    post-unwind re-record the refusal would be silent.
    """

    def __init__(self, pipeline_id: uuid.UUID) -> None:
        super().__init__(
            status_code=422,
            detail={"error": "work_item_refs_required", "pipeline_id": str(pipeline_id)},
        )
        self.pipeline_id = pipeline_id


class BudgetReservationHTTPError(HTTPException):
    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(status_code=409, detail=detail)
        self.detail_payload = detail


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEDUP_TTL_SECONDS = 300  # 5 minutes
# FAR-1034: window during which repeat CI-failure events for the SAME PR + head
# SHA are coalesced into one Branch Fixer run instead of minting a fresh full
# run per event. 1 hour comfortably covers the observed duplicate cluster
# (~3 runs in ~33 min, run ids cd5fe39e/6af1e40b/cf236743) while never
# suppressing a genuinely-needed fix: the coalesce key includes the head SHA,
# so a NEW commit always launches a fresh run. The observed events were
# identical-work repeats; events more than an hour after the first landing are
# overwhelmingly a genuinely different state. Overridable per trigger via
# ``config_json.ci_failure_coalesce_window_seconds``.
_CI_FAILURE_COALESCE_WINDOW_SECONDS = 3600  # 1 hour
# Upper bound for the per-trigger override: sanity only — a mis-set absurd
# value would otherwise ``datetime + timedelta`` OverflowError into a 500 on
# every matching delivery (a ``DataError``-class crash, not an IntegrityError),
# and would mute same-head re-failures for far too long.
_CI_FAILURE_COALESCE_WINDOW_MAX_SECONDS = 7 * 24 * 60 * 60  # 7 days
_REPLAY_WINDOW_SECONDS = 300  # ±300s for X-Farna-Control-Timestamp
# HMAC signature scheme prefix shared by the Modulo and GitHub header formats.
_SIGNATURE_PREFIX = "sha256="


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def sha256_hex(data: bytes | None) -> str:
    if not isinstance(data, bytes):
        return ""
    return hashlib.sha256(data).hexdigest()


# Backward-compatible private aliases — legacy callers and tests import the
# underscore names. New code should use the public names.
_sha256_hex = sha256_hex


# Unique-violation detection lives in the neutral low-level module
# (farna.db.unique_violation) so this dedup path and create_run's admission
# path share identical semantics. Legacy underscore name kept for
# backward-compatible imports.
def _is_unique_violation(exc: IntegrityError) -> bool:
    """Return True if *exc* is a unique-constraint violation (not FK, NOT NULL, etc.)."""
    return is_unique_violation(exc)


def verify_timestamp(modulo_timestamp: str | None) -> int:
    """Validate and return the Unix timestamp from the X-Farna-Control-Timestamp header.

    Raises TimestampExpiredError if the header is missing, malformed, or outside
    the ±300s replay window, with a distinct message per failure mode.
    """
    if modulo_timestamp is None:
        raise TimestampExpiredError("X-Farna-Control-Timestamp header is missing")
    try:
        ts = int(modulo_timestamp)
    except (ValueError, TypeError):
        raise TimestampExpiredError(f"X-Farna-Control-Timestamp is not a valid integer: {modulo_timestamp!r}") from None
    now = time.time()
    if abs(now - ts) > _REPLAY_WINDOW_SECONDS:
        raise TimestampExpiredError("X-Farna-Control-Timestamp is outside the ±300s replay window")
    return ts


def verify_hmac(raw_body: bytes, secret: str, signature_header: str | None, timestamp: int | None = None) -> bool:
    """Return True if the HMAC-SHA256 signature matches ``timestamp.body``.

    When *timestamp* is provided, the HMAC is computed over
    ``f"{timestamp}.{raw_body}"`` (as UTF-8). If *timestamp* is None,
    falls back to body-only signing for backward compatibility.
    """
    if signature_header is None:
        return False
    payload = f"{timestamp}.".encode() + raw_body if timestamp is not None else raw_body
    expected = _SIGNATURE_PREFIX + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    # Compare as UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on str
    # operands containing non-ASCII characters. ``signature_header`` is
    # attacker-controlled and Starlette decodes header bytes as latin-1, so a
    # single high byte would otherwise escape as an uncaught 500 instead of a
    # clean rejection. Bytes comparison is behaviour-identical for ASCII input.
    return hmac.compare_digest(expected.encode("utf-8"), signature_header.encode("utf-8"))


def verify_github_signature(raw_body: bytes, secret: str, signature_header: str | None) -> bool:
    """Return True if *signature_header* is a valid GitHub ``X-Hub-Signature-256``.

    GitHub signs the exact raw request body: ``sha256=<hex hmac-sha256(secret, body)>``.
    There is no timestamp component, so unlike :func:`verify_hmac` this scheme has
    no replay window (replays are bounded only by payload dedup). Fails closed on
    a missing header, a missing ``sha256=`` prefix or a non-matching digest.
    """
    if signature_header is None or not signature_header.startswith(_SIGNATURE_PREFIX):
        return False
    expected = _SIGNATURE_PREFIX + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    # Bytes comparison: attacker-controlled non-ASCII header text must not raise.
    return hmac.compare_digest(expected.encode("utf-8"), signature_header.encode("utf-8"))


# Backward-compatible private aliases — legacy callers and tests import the
# underscore names. New code should use the public names.
_verify_timestamp = verify_timestamp
_verify_hmac = verify_hmac


def _extract_field(payload: dict[str, Any], path: str) -> Any:
    """Extract a value from a nested dict using dot notation (e.g. 'pull_request.head.sha')."""
    parts = path.split(".")
    value: Any = payload
    for part in parts:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _matches_event_filters(raw_payload: dict[str, Any], event_filters: Any) -> bool:
    """Return True when every configured dotted-path value filter matches.

    ``event_filters`` maps a dotted payload path (e.g. ``"review.state"``) to a
    list of allowed values. A missing key, a non-dict intermediate node, a
    resolved value absent from the allowlist, or a malformed (non-dict or
    non-list) filter config rejects the event (returns False) — value filters
    fail closed. Comparison uses the existing ``_extract_field`` dot-notation
    walk so filtering shares the payload-mapping path semantics.
    """
    if not isinstance(event_filters, dict):
        return False
    for path, allowed_values in event_filters.items():
        if not isinstance(allowed_values, (list, tuple, set)):
            return False
        value = _extract_field(raw_payload, path)
        if value not in allowed_values:
            return False
    return True


def _project_field_values(payload: Any, parts: list[str]) -> list[Any]:
    """Resolve dotted path segments, projecting the remaining walk over lists.

    A dict segment descends by key; a list (intermediate or final) projects
    the remaining segments over each element and collects every resolved value
    (so ``pull_request.labels.name`` over
    ``labels: [{"name": "bug"}, {"name": "manual-delivery"}]`` resolves to
    ``["bug", "manual-delivery"]``, and a final list resolves to its elements).
    A missing key, a scalar intermediate or an empty list resolves to no
    values. A scalar path resolves to a single-element list, matching
    ``_extract_field``'s walk.
    """
    if isinstance(payload, list):
        values: list[Any] = []
        for item in payload:
            values.extend(_project_field_values(item, parts))
        return values
    if not parts:
        return [payload]
    if isinstance(payload, dict):
        if parts[0] not in payload:
            return []
        return _project_field_values(payload[parts[0]], parts[1:])
    return []


def _extract_field_values(payload: dict[str, Any], path: str) -> list[Any]:
    """Resolve a dotted payload *path* to every value it reaches, projecting over lists."""
    return _project_field_values(payload, path.split("."))


def _is_valid_exclude_rule(path: Any, excluded_values: Any) -> bool:
    """Return True when one exclusion rule has a valid path and scalar exclude list."""
    if not isinstance(path, str) or not all(path.split(".")):
        return False
    if not isinstance(excluded_values, (list, tuple, set)):
        return False
    return not any(isinstance(excluded, (dict, list, tuple, set)) for excluded in excluded_values)


def _value_equals_any(value: Any, excluded_values: Any) -> bool:
    """Return True when *value* equals any entry in *excluded_values* (hashability-safe)."""
    return any(value == excluded for excluded in excluded_values)


def _path_hits_exclude_values(raw_payload: dict[str, Any], path: str, excluded_values: Any) -> bool:
    """Return True when any value resolved at *path* equals an excluded value."""
    return any(_value_equals_any(value, excluded_values) for value in _extract_field_values(raw_payload, path))


def _is_valid_event_exclude_filters(event_exclude_filters: Any) -> bool:
    """Return True when an exclusion-filter config has the expected shape."""
    if not isinstance(event_exclude_filters, dict):
        return False
    rules = event_exclude_filters.items()
    if not rules:
        return True
    return all(_is_valid_exclude_rule(path, excluded_values) for path, excluded_values in rules)


def _passes_event_exclude_filters(raw_payload: dict[str, Any], event_exclude_filters: Any) -> bool:
    """Return True when no configured excluded value appears in the payload.

    ``event_exclude_filters`` maps a dotted payload path (e.g.
    ``"pull_request.labels.name"``) to a list of excluded values. The path is
    resolved with list projection (a list intermediate projects the remaining
    walk over each element), and the event is rejected when ANY resolved value
    is in the excluded list. A path that resolves to nothing (missing key,
    empty list) never excludes. Malformed config (non-dict config, non-string
    path or empty path segment, a non-list/tuple/set exclude list, or a
    non-scalar excluded value) rejects the event — exclusions fail closed,
    consistent with ``_matches_event_filters``.
    """
    if not _is_valid_event_exclude_filters(event_exclude_filters):
        return False
    rules = event_exclude_filters.items()
    if not rules:
        return True
    return all(not _path_hits_exclude_values(raw_payload, path, excluded_values) for path, excluded_values in rules)


def _apply_payload_mapping(raw_payload: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    """Map raw webhook payload fields to input_payload using dot-notation paths.

    If mapping is empty, the raw payload is used as-is.

    Reserved input-payload keys (see ``_RESERVED_INPUT_PAYLOAD_KEYS``) can never
    be a mapping TARGET — a mapping that tries to write to a reserved key is a
    misconfiguration and is rejected with ``ValueError`` so a trigger cannot
    forge ``_work_item_id`` / ``_modulo.work_item`` / ``_feedback_correction``.
    """
    if not mapping:
        return dict(raw_payload)
    reserved = [k for k in mapping if k in _RESERVED_INPUT_PAYLOAD_KEYS]
    if reserved:
        raise ValueError(f"payload_mapping target key(s) {reserved} are reserved and cannot be mapped")
    return {target_key: _extract_field(raw_payload, src_path) for target_key, src_path in mapping.items()}


def _carry_push_mode(source: dict[str, Any], mapped: dict[str, Any]) -> dict[str, Any]:
    """Carry the validated ``push_mode`` privilege switch across payload mapping.

    ``push_mode`` is an engine-managed request to the Branch Fixer router, not a
    user payload field: the router reads it from ``run_context.input`` (seeded
    from the run's input payload). A non-empty ``payload_mapping`` replaces the
    payload wholesale, which would silently drop the validated switch and let the
    router fall back to ``same_branch`` while the audit line records the
    requested ``new_branch``. Stamp the validated value onto the mapped payload
    after mapping, overriding any mapped value so a mapping cannot forge it.
    When the source carries no validated top-level ``push_mode``, any mapped
    ``push_mode`` is stripped so a ``payload_mapping`` cannot forge the switch
    from an untrusted field.
    """
    requested = extract_push_mode(source)
    if requested is not None:
        mapped[PUSH_MODE_KEY] = requested.value
    else:
        mapped.pop(PUSH_MODE_KEY, None)
    return mapped


def _extract_work_item_refs(payload: dict[str, Any], ref_paths: Any) -> list[dict[str, Any]] | None:
    """Extract raw work-item refs from the (mapped) payload via dot-notation.

    ``ref_paths`` is a trigger-config list of ``{"kind": ..., "path": ...}``
    entries (mirrors ``payload_mapping``'s dot-notation via ``_extract_field``).
    Returns a list of raw ``{kind, ref, source: "derived"}`` entries
    (canonicalised + validated inside ``create_run``), or ``None`` when nothing
    is configured / found.
    """
    if not isinstance(ref_paths, list):
        return None
    entries: list[dict[str, Any]] = []
    for item in ref_paths:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        path = item.get("path")
        if not kind or not path:
            continue
        value = _extract_field(payload, path)
        if value is None or not str(value).strip():
            continue
        entries.append({"kind": str(kind), "ref": str(value), "source": "derived"})
    return entries or None


# ---------------------------------------------------------------------------
# Delivery context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _WebhookDelivery:
    """Immutable identity + payload state of a webhook delivery.

    Carries the delivery's identity and payload across the webhook / replay
    pipeline steps so step helpers take the context instead of long positional
    argument lists. ``trigger`` is the row loaded under the advisory lock.
    """

    org_id: uuid.UUID
    trigger: Trigger
    raw_body: bytes
    raw_payload: dict[str, Any]
    snapshot_id: uuid.UUID


@dataclass(frozen=True)
class _RateLimitState:
    """Resolved rate-limit state for a delivery.

    ``key`` is ``None`` when the pipeline has no rate-limit budget configured;
    ``max_triggers`` / ``window_seconds`` are populated only when one is set.
    """

    key: str | None
    max_triggers: int = 0
    window_seconds: int = 0


# ---------------------------------------------------------------------------
# Config-key guard (load-time warning for unrecognised keys)
# ---------------------------------------------------------------------------

# Keys the engine actually reads from a trigger's config_json.  Keep in sync
# with ``_RECOGNISED_TRIGGER_CONFIG_KEYS`` in
# ``farna.api.routes.triggers`` (the write-time gate) — the sets MUST
# match; a key added to one and not the other is a bug.
#
# The set is the union of every ``config.get(...)`` read site across the
# trigger engine and its fire paths (``cron_helpers``, ``agent_signal``,
# ``slack_app_mention``, ``trigger_streak``); see the mirrored definition in
# ``farna.api.routes.triggers`` for the per-surface grouping.
_RECOGNISED_TRIGGER_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        # Webhook / HMAC / event filtering
        "hmac_secret",
        "signing_secret",
        "ci_failure_coalesce_window_seconds",
        "payload_mapping",
        "accepted_events",
        "event_filters",
        "event_exclude_filters",
        "rate_limit",
        "work_item_ref_paths",
        # Tracker event intake (FAR-2960 — tracker_intake adapter)
        "tracker_provider",
        "tracker_actions",
        "tracker_states",
        "tracker_mapping",
        "ticket_to_pr",
        # Rate-limit keying (TriggerEngine._compute_rate_limit_key)
        "key_fields",
        "match_mode",
        # Cron / ongoing schedule + run input
        "input_template",
        "snapshot_id",
        "scan_interval_seconds",
        # Polling configuration
        "poll_interval_seconds",
        "poll_query",
        "condition_expression",
        "connector_instance_id",
        # Cron work-item selector (core/trigger_engine/work_selector.py — FAR-2931)
        "work_selector",
        # Agent-signal source matching
        "source_pipeline_id",
        "source_node_id",
        # Suite-run execution context
        "dataset_id",
        "model_backend_id",
        "scenario_inputs",
        "cost_per_llm_case",
        "suite_ceiling",
        "entity_thresholds",
        "check_definition_version",
        # No-delivery streak config (core/trigger_streak.py — FAR-190/FAR-1387)
        # threshold + legacy fallback + per-trigger min window + cron opt-in
        "max_no_delivery_streak",
        "max_consecutive_failures",
        "no_delivery_min_window_hours",
        "no_delivery_auto_deactivate",
    }
)


def _warn_unrecognised_config_keys(trigger_id: uuid.UUID, cfg: dict[str, Any]) -> None:
    """Emit a loud warning when a trigger's config contains keys the engine does not read.

    Existing broken configs (e.g. ``events`` instead of ``accepted_events``)
    keep working — the warning makes them visible without breaking the
    delivery path.  This is a *load-time* warning, not a write-time
    rejection; the write-time gate lives in ``triggers.py``.
    """
    unrecognised = sorted(set(cfg) - _RECOGNISED_TRIGGER_CONFIG_KEYS)
    if unrecognised:
        _log.warning(
            "Trigger %s config_json contains key(s) the engine does not read: %s. Recognised keys: %s. The declared key(s) are silently ignored at delivery time.",
            trigger_id,
            unrecognised,
            sorted(_RECOGNISED_TRIGGER_CONFIG_KEYS),
        )


def _resolve_ci_coalesce_window(cfg: dict[str, Any]) -> int:
    """The CI-failure coalesce window, clamped to the supported bounds."""
    ci_raw = cfg.get("ci_failure_coalesce_window_seconds", _CI_FAILURE_COALESCE_WINDOW_SECONDS)
    try:
        ci_window = int(ci_raw)
    except (TypeError, ValueError):
        ci_window = _CI_FAILURE_COALESCE_WINDOW_SECONDS
    return max(1, min(ci_window, _CI_FAILURE_COALESCE_WINDOW_MAX_SECONDS))


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TriggerEngine:
    """Stateless service - pass a session per call."""

    async def _verify_webhook_timestamp(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        trigger_id: uuid.UUID,
        modulo_timestamp: str | None,
        payload_hash: str,
    ) -> int:
        """X-Farna-Control-Timestamp replay window check (logs the failed event first)."""
        try:
            return verify_timestamp(modulo_timestamp)
        except TimestampExpiredError as exc:
            _log.warning("Webhook timestamp validation failed for trigger %s: %s", trigger_id, exc, exc_info=True)
            await self._log_event(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=payload_hash,
                result="timestamp_expired",
            )
            raise

    async def _resolve_webhook_hmac_secret(
        self,
        session: AsyncSession,
        *,
        trigger_id: uuid.UUID,
        org_id: uuid.UUID,
        cfg: dict[str, Any],
    ) -> str | None:
        """Resolve the trigger's HMAC secret, failing CLOSED on a decrypt error."""
        hmac_secret_raw: str | None = cfg.get("hmac_secret")
        if hmac_secret_raw is None:
            return None
        from farna.core.trigger_secrets import resolve_trigger_secret_scoped
        from farna.settings import get_settings as _get_settings

        try:
            return await resolve_trigger_secret_scoped(
                session,
                stored_raw=hmac_secret_raw,
                fernet_key=_get_settings().fernet_key,
                org_id=org_id,
                trigger_id=trigger_id,
                config_key="hmac_secret",
                context="webhook_engine",
            )
        except Exception:
            # FAR-1735 fail closed: an undecryptable ciphertext secret must
            # never be used as the HMAC key (the shared resolver only raises
            # for decryptable values and structurally complete tokens —
            # anything else is legacy plaintext, returned by the warn-only
            # dated shim with a warning).
            _log.exception("trigger_engine.hmac_secret_decrypt_failed trigger=%s", trigger_id)
            raise

    async def _verify_hmac_or_reject(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        trigger_id: uuid.UUID,
        payload_hash: str,
        raw_body: bytes,
        hmac_secret: str | None,
        hmac_signature: str | None,
        ts: int,
    ) -> None:
        """Verify the HMAC when a secret is configured; log + raise on failure."""
        if hmac_secret is None:
            return
        if verify_hmac(raw_body, hmac_secret, hmac_signature, timestamp=ts):
            return
        _log.warning("Webhook HMAC validation failed for trigger %s", trigger_id)
        await self._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=payload_hash,
            result="hmac_failed",
        )
        raise HmacValidationError

    async def _reject_duplicate_webhook(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        dedup_hash: str,
        trigger_id: uuid.UUID,
    ) -> None:
        """Log the deduplicated delivery event and raise the duplicate error."""
        _log.warning("Webhook deduplicated for trigger %s (hash=%s)", trigger_id, dedup_hash[:16])
        await self._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="deduplicated",
        )
        raise DuplicateWebhookError(dedup_hash)

    async def _coalesce_ci_failure(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        cfg: dict[str, Any],
        post_guardrail_payload: dict[str, Any],
        dedup_hash: str,
        trigger_id: uuid.UUID,
    ) -> None:
        """FAR-1034: suppress a repeat CI-failure event for the same PR + SHA.

        The canonical dedup cannot catch these: each event carries the volatile
        ``runUrl`` of the CI run that failed, so the payload hashes always
        differ. Key the window on the stable (prNumber, headSha) subset
        instead — the same ``config_json.coalesce_pending=false`` kill switch
        that turns off the D2 pending-fold coalesce also disables this gate,
        and the window length is configurable via
        ``config_json.ci_failure_coalesce_window_seconds`` (default 1h).

        Accepted trade-offs (documented FAR-1034):

        * If the first fixer run for (pr, headSha) terminates WITHOUT pushing a
          fix commit (crash/exhausted/no-fix), a same-head re-fire within the
          window is deliberately suppressed. A NEW commit always launches a
          fresh run. branch-fixer.yml now resolves and sends the PR's head SHA
          too, so its repeat dispatches coalesce; a human bypasses that with
          the ``force: true`` input, which omits headSha deliberately.
        * ci.yml's notify-main-failure sends headSha=github.sha, so a manually
          re-dispatched main CI run failing at the SAME sha within the window
          is suppressed — same broken commit, same work unit.

        The window alone only covers the period after the PREVIOUS DELIVERY, not
        the lifetime of the run that delivery created. A Branch Fixer run can
        live far longer than the window (a 3300s sandbox node budget with one
        watchdog re-dispatch is ~110 minutes vs a 1-hour default window), so a
        same-key delivery arriving after the window elapsed used to mint a
        second full run while the first was still executing — doubling the
        pipeline's sandbox concurrency consumption for one work unit. The
        in-flight leg (:func:`farna.core.run_admission.has_in_flight_ci_failure_run`)
        closes that gap: suppression holds while ANY same-key run is still
        non-terminal, at any age, with the window kept as the primary fast path
        and an absolute age backstop so a permanently stuck run cannot suppress
        forever.
        """
        ci_key = derive_ci_failure_coalesce_key(post_guardrail_payload)
        if ci_key is None or not coalesce_enabled(cfg):
            return
        ci_window = _resolve_ci_coalesce_window(cfg)
        # webhook_dedup_hashes.payload_hash is VARCHAR(64) and the canonical
        # dedup fills it with 64-hex digests. Hash the readable key so a long
        # head SHA / 6-digit+ PR number can never overflow it — a DataError
        # (22001) is NOT an IntegrityError, so it would 503 EVERY delivery for
        # that PR.
        ci_dedup_hash = hashlib.sha256(ci_key.encode("utf-8")).hexdigest()
        try:
            ci_is_new = await self._try_insert_dedup(
                session,
                trigger_id,
                org_id,
                ci_dedup_hash,
                ttl_seconds=ci_window,
            )
        except SQLAlchemyError:
            # Best-effort suppression gate: if the coalesce marker cannot be
            # recorded, FAIL OPEN (log + launch) — never refuse a fixer run
            # because of gate bookkeeping. The savepoint inside
            # _try_insert_dedup confines the failure, so the outer transaction
            # can still create the run.
            _log.exception(
                "Webhook CI-failure coalesce write failed for trigger %s — failing open",
                trigger_id,
            )
            ci_is_new = True
        if not ci_is_new:
            await self._suppress_ci_failure(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=dedup_hash,
                ci_key=ci_key,
                reason=f"inside the {ci_window}s coalesce window",
            )
        # The marker was absent/expired — but the run it was protecting may
        # still be executing. Hold the suppression for the run's whole lifetime,
        # not just the window (fail-open: the helper logs and answers False when
        # it cannot read run state, so an unavailable read never blocks a
        # dispatch).
        if await has_in_flight_ci_failure_run(
            session,
            pipeline_id=trigger.pipeline_id,
            coalesce_key=ci_key,
        ):
            await self._suppress_ci_failure(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=dedup_hash,
                ci_key=ci_key,
                reason="a run for the same PR + head SHA is still in flight",
            )

    async def _suppress_ci_failure(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        payload_hash: str,
        ci_key: str,
        reason: str,
    ) -> NoReturn:
        """Record + raise the FAR-1034 CI-failure no-op (single write site).

        The ``coalesced`` TriggerEvent and the ``CiFailureCoalescedError`` are
        the audited contract the webhook route commits and acks; both suppression
        legs (age window, in-flight run) go through here so the event shape can
        never drift between them. The distinguishing reason is logged, never
        folded into ``error_detail`` — that field is the stable
        ``ci_failure_coalesced:<key>`` marker consumers match on.
        """
        _log.info(
            "Webhook CI-failure coalesced for trigger %s (%s) — %s",
            trigger.id,
            ci_key,
            reason,
        )
        await self._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=payload_hash,
            result="coalesced",
            error_detail=f"ci_failure_coalesced:{ci_key}",
        )
        raise CiFailureCoalescedError(ci_key)

    async def _enforce_concurrency_limit(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        dedup_hash: str,
        trigger_id: uuid.UUID,
    ) -> None:
        """FAR-1863: REFUSE at the run-creation site instead of queueing.

        The declared ``max_concurrent_runs`` must bound execution; the refusal
        raises ``ConcurrentRunLimitError`` exactly as ``replay_event`` and the
        other trigger types do, recording the ``concurrency_limit_reached``
        event before raising (the route re-records + maps it to 429 after the
        unwound transaction, so the refusal is auditable and replayable).
        """
        active_count = await self._count_active_runs(session, trigger.id)
        if active_count < trigger.max_concurrent_runs:
            return
        _log.warning(
            "Webhook concurrency limit reached for trigger %s (%d active >= %d limit) — delivery refused",
            trigger_id,
            active_count,
            trigger.max_concurrent_runs,
        )
        await self._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=dedup_hash,
            result="concurrency_limit_reached",
        )
        raise ConcurrentRunLimitError(trigger.id, trigger.max_concurrent_runs)

    async def _acquire_trigger_lock(self, session: AsyncSession, trigger_id: uuid.UUID) -> None:
        """Acquire advisory lock for trigger. Raises TriggerBusyError if lock not acquired."""
        key1, key2 = _uuid_to_lock_keys(trigger_id)
        lock_result = await session.execute(
            text("SELECT pg_try_advisory_lock(:key1, :key2)"),
            {"key1": key1, "key2": key2},
        )
        if not lock_result.scalar_one():
            raise TriggerBusyError(trigger_id)

    async def _release_trigger_lock(self, session: AsyncSession, trigger_id: uuid.UUID) -> None:
        """Release advisory lock for trigger."""
        key1, key2 = _uuid_to_lock_keys(trigger_id)
        await session.execute(
            text("SELECT pg_advisory_unlock(:key1, :key2)"),
            {"key1": key1, "key2": key2},
        )

    async def _validate_webhook_delivery(
        self,
        session: AsyncSession,
        delivery: _WebhookDelivery,
        *,
        modulo_timestamp: str | None,
        hmac_signature: str | None,
        github_signature_verified: bool = False,
    ) -> tuple[int, str, dict[str, Any], str, list[Any]]:
        """Run pre-dedup validation steps for webhook delivery.

        Returns (ts, payload_hash, post_guardrail_payload, dedup_hash, guardrail_results).

        ``github_signature_verified``: the route already authenticated this
        delivery via ``X-Hub-Signature-256`` (FAR-2241), which has no Modulo
        timestamp/HMAC form, so the Modulo-scheme checks are skipped here.
        """
        payload_hash = sha256_hex(delivery.raw_body)

        cfg = delivery.trigger.config_json or {}
        _warn_unrecognised_config_keys(delivery.trigger.id, cfg)
        if github_signature_verified:
            ts = int(time.time())
        else:
            # X-Farna-Control-Timestamp replay window check
            ts = await self._verify_webhook_timestamp(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                trigger_id=delivery.trigger.id,
                modulo_timestamp=modulo_timestamp,
                payload_hash=payload_hash,
            )

            # HMAC validation (only if secret is configured)
            hmac_secret = await self._resolve_webhook_hmac_secret(
                session,
                trigger_id=delivery.trigger.id,
                org_id=delivery.org_id,
                cfg=cfg,
            )
            await self._verify_hmac_or_reject(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                trigger_id=delivery.trigger.id,
                payload_hash=payload_hash,
                raw_body=delivery.raw_body,
                hmac_secret=hmac_secret,
                hmac_signature=hmac_signature,
                ts=ts,
            )

        # Org-wide pause kill-switch. Checked AFTER timestamp+HMAC
        # validation (an unauthenticated delivery still gets its typed
        # error) but BEFORE the dedup insert — a paused delivery must not
        # consume a dedup slot. The engine writes NO TriggerEvent here; the
        # route's in-transaction catch is the single writer of the
        # ``paused`` event. Read failures propagate (never fabricate).
        await ensure_triggers_resumable(session, delivery.org_id, trigger_id=delivery.trigger.id, trigger_type="webhook")

        # Event type + value filtering — skip the delivery unless it
        # satisfies the trigger's accepted-events presence check and any
        # configured dotted-path value filters.
        await self._enforce_event_acceptance(
            session,
            delivery,
            payload_hash=payload_hash,
            log_prefix="Webhook",
            payload_subject="webhook",
            use_dot_notation=False,
        )

        # Pre-trigger guardrail pass (FAR-214) — at the trigger boundary,
        # BEFORE the dedup insert so a guardrail-blocked delivery never
        # consumes a dedup slot. Reuses the T1 run-creation seam's engine
        # and row-loading semantics; detection is never reimplemented.
        post_guardrail_payload, dedup_hash, guardrail_results = await self._run_pre_trigger_guardrail(
            session,
            org_id=delivery.org_id,
            trigger=delivery.trigger,
            raw_payload=delivery.raw_payload,
            raw_body=delivery.raw_body,
            payload_hash=payload_hash,
            is_replay=False,
        )

        return ts, payload_hash, post_guardrail_payload, dedup_hash, guardrail_results

    async def _process_webhook_after_dedup(
        self,
        session: AsyncSession,
        delivery: _WebhookDelivery,
        *,
        cfg: dict[str, Any],
        post_guardrail_payload: dict[str, Any],
        dedup_hash: str,
        guardrail_results: list[Any],
    ) -> tuple[Run, TriggerEvent, dict[str, Any]]:
        """Process webhook after dedup validation passes.

        Returns (run, trigger_event, input_payload).
        """
        # Deduplication
        is_new = await self._try_insert_dedup(session, delivery.trigger.id, delivery.org_id, dedup_hash)
        if not is_new:
            await self._reject_duplicate_webhook(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                dedup_hash=dedup_hash,
                trigger_id=delivery.trigger.id,
            )

        # FAR-1034 CI-failure coalescing — a repeat CI-failure event for the
        # SAME PR + head SHA within the window is a no-op (no new run)
        # instead of launching another full Branch Fixer run.
        await self._coalesce_ci_failure(
            session,
            trigger=delivery.trigger,
            org_id=delivery.org_id,
            cfg=cfg,
            post_guardrail_payload=post_guardrail_payload,
            dedup_hash=dedup_hash,
            trigger_id=delivery.trigger.id,
        )

        # Flood / concurrency protection (FAR-1863) — REFUSE at the run-
        # creation site instead of queuing an unbounded run: the declared
        # ``max_concurrent_runs`` bounds execution, and the refusal is
        # recorded + raised exactly as ``replay_event`` does.
        await self._enforce_concurrency_limit(
            session,
            trigger=delivery.trigger,
            org_id=delivery.org_id,
            dedup_hash=dedup_hash,
            trigger_id=delivery.trigger.id,
        )

        # Payload mapping — derived from the POST-guardrail payload so a
        # redact-action guardrail's masks are reflected in the mapped input.
        mapping: dict[str, str] = cfg.get("payload_mapping", {})
        input_payload = _carry_push_mode(
            post_guardrail_payload,
            _apply_payload_mapping(post_guardrail_payload, mapping),
        )
        # FAR-1034: derive the CI-failure key from the PRE-mapping payload and
        # stamp it on the run, so the in-flight suppression leg can still match
        # after a non-empty ``payload_mapping`` has replaced the stored payload
        # wholesale (dropping/renaming ``prNumber`` / ``headSha``).
        ci_failure_coalesce_key = derive_ci_failure_coalesce_key(post_guardrail_payload)

        # Rate limit check
        rate_limit = await self._resolve_rate_limit_state(
            session,
            delivery,
            input_payload=input_payload,
            payload_hash=dedup_hash,
        )

        # Create run + audit + store payload for replay
        run, trigger_event = await self._create_webhook_run(
            session,
            delivery,
            input_payload=input_payload,
            payload_hash=dedup_hash,
            rate_limit=rate_limit,
            ci_failure_coalesce_key=ci_failure_coalesce_key,
        )
        self._persist_pre_trigger_guardrail_evidence(
            session,
            org_id=delivery.org_id,
            trigger_event_id=trigger_event.id,
            guardrail_results=guardrail_results,
        )
        _log.info("Webhook accepted for trigger %s → run %s", delivery.trigger.id, run.id)

        return run, trigger_event, input_payload

    async def handle_webhook(
        self,
        session: AsyncSession,
        *,
        trigger_id: uuid.UUID,
        org_id: uuid.UUID,
        raw_body: bytes,
        raw_payload: dict[str, Any],
        hmac_signature: str | None,
        modulo_timestamp: str | None = None,
        snapshot_id: uuid.UUID,
        github_signature_verified: bool = False,
    ) -> tuple[Run, TriggerEvent, dict[str, Any]]:
        """Process an incoming webhook. Returns (Run, TriggerEvent, input_payload) on success.

        ``github_signature_verified`` is set by the route after it authenticated
        the delivery with ``X-Hub-Signature-256`` (FAR-2241); the engine then
        skips its Modulo-scheme timestamp + HMAC checks. Dedup still applies.

        All validation failures are raised as typed exceptions. A TriggerEvent is
        always written (pass or fail) so every delivery attempt is audited.
        A block-action guardrail rejection raises ``GuardrailBlockedAtIntakeError``
        (a ``guardrail_blocked`` TriggerEvent + stored raw payload are written
        first — the caller must keep the transaction so they survive the 4xx).
        The caller must have already set RLS context on the session.
        """
        await self._acquire_trigger_lock(session, trigger_id)
        try:
            trigger = await self._load_trigger(session, trigger_id, org_id)
            delivery = _WebhookDelivery(
                org_id=org_id,
                trigger=trigger,
                raw_body=raw_body,
                raw_payload=raw_payload,
                snapshot_id=snapshot_id,
            )

            # Run pre-dedup validation steps
            (
                _ts,
                _payload_hash,
                post_guardrail_payload,
                dedup_hash,
                guardrail_results,
            ) = await self._validate_webhook_delivery(
                session,
                delivery,
                modulo_timestamp=modulo_timestamp,
                hmac_signature=hmac_signature,
                github_signature_verified=github_signature_verified,
            )

            cfg = trigger.config_json or {}

            # Process after dedup validation
            return await self._process_webhook_after_dedup(
                session,
                delivery,
                cfg=cfg,
                post_guardrail_payload=post_guardrail_payload,
                dedup_hash=dedup_hash,
                guardrail_results=guardrail_results,
            )
        finally:
            await self._release_trigger_lock(session, trigger_id)

    async def authenticate_tracker_event(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        provider: str,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> None:
        """Authenticate a tracker delivery BEFORE parsing and the pause check.

        The tracker route calls this over the raw body first (mirroring
        ``_receive_webhook_intake``, FAR-2960 review) so that an unauthenticated
        malformed body is never recorded as a ``parse_failed`` event, and a
        paused-org delivery is never acked without signature verification. The
        refusal event is recorded in the caller's transaction; the typed
        ``TrackerIntakeError`` (auth / provider mismatch) is re-raised for the
        route to answer after the commit.
        """
        await self._authenticate_tracker_or_refuse(
            session,
            trigger=trigger,
            org_id=org_id,
            provider=provider,
            headers=headers,
            raw_body=raw_body,
        )

    async def _authenticate_tracker_or_refuse(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        provider: str,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> str:
        """Provider-match + signature auth, recording a refusal and raising on failure.

        Shared by :meth:`authenticate_tracker_event` (the route's pre-parse step)
        and :meth:`handle_tracker_event` so a provider mismatch or a bad signature
        is recorded exactly once with the same vocabulary. Returns the configured
        (verified) provider when the delivery authenticates.
        """
        cfg: dict[str, Any] = trigger.config_json or {}
        raw_payload_hash = sha256_hex(raw_body)
        configured_provider = str(cfg.get("tracker_provider") or "").strip().lower()
        if configured_provider not in TRACKER_PROVIDERS:
            reason = "trigger is not configured with a supported tracker_provider"
            await self._log_tracker_refusal(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=raw_payload_hash,
                result="event_type_not_accepted",
                reason=reason,
            )
            raise TrackerEventNotActionableError(reason)
        if configured_provider != provider.strip().lower():
            reason = f"trigger is configured for tracker provider {configured_provider!r}, delivery arrived for {provider!r}"
            await self._log_tracker_refusal(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=raw_payload_hash,
                result="event_type_not_accepted",
                reason=reason,
            )
            raise TrackerEventNotActionableError(reason)

        secret = await self._resolve_webhook_hmac_secret(
            session,
            trigger_id=trigger.id,
            org_id=org_id,
            cfg=cfg,
        )
        try:
            authenticate_tracker_delivery(
                provider=configured_provider,
                secret=secret,
                headers=headers,
                raw_body=raw_body,
            )
        except TrackerAuthError as exc:
            # A signature / shared-secret failure is the hmac_failed refusal.
            # The literal (not exc.validation_result) keeps the write statically
            # auditable against TriggerEvent.VALIDATION_RESULT_VALUES; an
            # unmapped refusal family is left to propagate rather than have a
            # vocabulary value invented for it.
            await self._log_tracker_refusal(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=raw_payload_hash,
                result="hmac_failed",
                reason=exc.reason,
            )
            raise
        except TrackerPayloadError as exc:
            # An unsupported-provider refusal from authenticate_tracker_delivery
            # is a parse_failed refusal.
            await self._log_tracker_refusal(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=raw_payload_hash,
                result="parse_failed",
                reason=exc.reason,
            )
            raise
        return configured_provider

    @staticmethod
    def ticket_to_pr_config(trigger: Any) -> Any:
        """Return the trigger's governed ticket-to-PR opt-in block, or ``None``."""
        cfg = getattr(trigger, "config_json", None) or {}
        return cfg.get("ticket_to_pr")

    async def handle_tracker_event(
        self,
        session: AsyncSession,
        *,
        trigger_id: uuid.UUID,
        org_id: uuid.UUID,
        provider: str,
        headers: Mapping[str, str],
        raw_body: bytes,
        raw_payload: dict[str, Any],
        create_snapshot: Callable[[], Awaitable[Any]],
        pre_authenticated: bool = False,
    ) -> tuple[Run, TriggerEvent, dict[str, Any]]:
        """Validate a tracker delivery and start a run with its ticket id (FAR-2960).

        The delivery is authenticated against the trigger's shared secret, mapped
        to a canonical ticket id + work-item ref by the tracker intake adapter
        (``tracker_intake``), and deduplicated on the provider delivery id before
        a run is created. Every refusal — authentication, mapping, a
        non-actionable event, or a replayed delivery — is recorded as a
        ``webhook`` TriggerEvent (the trigger's own type, so the event-log
        CHECK vocabulary is unchanged) carrying the reason, then raised as a
        typed error so the route can answer and commit the record.

        When ``pre_authenticated`` is True the caller has already authenticated
        the raw body via :meth:`authenticate_tracker_event` before parsing and the
        pause check (FAR-2960 review); the provider/gate/secret verification is
        then skipped here so it is not repeated.

        The created run carries ``trigger_type="webhook"`` and the trigger id
        (the trigger's ``config_json.tracker_provider`` names the provider), its
        ``work_item_refs`` is the canonical ticket, and its ``input_payload``
        says which provider event supplied it (``tracker_event``). The
        ``work_item_id`` anchor is the ticket's canonical journey id, so every
        run for the same ticket chains together.

        Raises ``TrackerIntakeError`` (auth / payload / non-actionable),
        ``DuplicateWebhookError`` (replayed delivery) and the run-admission
        errors ``create_run`` raises. The caller must have set the RLS context and
        catch the typed errors inside its transaction so the recorded events
        commit with the refusal.
        """
        await self._acquire_trigger_lock(session, trigger_id)
        try:
            trigger = await self._load_trigger(session, trigger_id, org_id)
            cfg: dict[str, Any] = trigger.config_json or {}
            raw_payload_hash = sha256_hex(raw_body)

            if pre_authenticated:
                # The route already authenticated and provider-gated the raw
                # body before parsing and the pause check, so provider and
                # signature are known-good here; do not repeat the work.
                configured_provider = provider.strip().lower()
            else:
                configured_provider = await self._authenticate_tracker_or_refuse(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    provider=provider,
                    headers=headers,
                    raw_body=raw_body,
                )
            try:
                # Pre-trigger guardrail pass (FAR-214) BEFORE mapping + dedup:
                # a block-action guardrail rejects the delivery (recorded event,
                # raw payload stored for replay, no dedup slot consumed) and a
                # redact-action guardrail masks the payload before it is mapped,
                # so tracker deliveries get the same intake-edge safety as the
                # generic webhook path (FAR-2960 review).
                post_guardrail_payload, _, guardrail_results = await self._run_pre_trigger_guardrail(
                    session,
                    org_id=org_id,
                    trigger=trigger,
                    raw_payload=raw_payload,
                    raw_body=raw_body,
                    payload_hash=raw_payload_hash,
                    is_replay=False,
                )
                tracker_event: TrackerEvent = map_tracker_event(
                    provider=configured_provider,
                    config=cfg,
                    headers=headers,
                    raw_body=raw_body,
                    raw_payload=post_guardrail_payload,
                )
            except TrackerPayloadError as exc:
                # The adapter refused an unparseable / ticket-less delivery ->
                # parse_failed. The literal (not exc.validation_result) keeps the
                # write statically auditable against VALIDATION_RESULT_VALUES;
                # then re-raise for the route to answer after the commit.
                await self._log_tracker_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=raw_payload_hash,
                    result="parse_failed",
                    reason=exc.reason,
                )
                raise
            except TrackerEventNotActionableError as exc:
                # The adapter refused a non-work-item event -> event_type_not_accepted.
                await self._log_tracker_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=raw_payload_hash,
                    result="event_type_not_accepted",
                    reason=exc.reason,
                )
                raise

            is_new = await self._try_insert_dedup(
                session,
                trigger_id,
                org_id,
                tracker_event.dedup_key,
                ttl_seconds=TRACKER_DEDUP_TTL_SECONDS,
            )
            if not is_new:
                reason = f"tracker delivery {tracker_event.delivery_id!r} was already processed"
                await self._log_tracker_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=tracker_event.raw_payload_hash,
                    result="deduplicated",
                    reason=reason,
                )
                raise DuplicateWebhookError(tracker_event.dedup_key)

            await self._enforce_concurrency_limit(
                session,
                trigger=trigger,
                org_id=org_id,
                dedup_hash=tracker_event.raw_payload_hash,
                trigger_id=trigger_id,
            )

            refs = [{"kind": tracker_event.ref_kind, "ref": tracker_event.work_item_ref, "source": "derived"}]
            work_item_id = canonical_work_item_id(org_id, tracker_event.ref_kind, tracker_event.work_item_ref)
            # Create the snapshot only NOW — after the delivery authenticated,
            # passed the guardrail, was not deduplicated, and cleared the
            # concurrency cap. A refused, replayed or paused delivery never
            # performs durable snapshot work (FAR-2960 review: the snapshot used
            # to be created before authentication, and the refusal/duplicate
            # transaction committed it).
            snapshot = await create_snapshot()
            try:
                run = await create_run(
                    session,
                    org_id=org_id,
                    pipeline_id=trigger.pipeline_id,
                    snapshot_id=snapshot.id,
                    trigger_type="webhook",
                    input_payload=tracker_event.input_payload,
                    trigger_id=trigger.id,
                    work_item_refs=refs,
                    work_item_id=work_item_id,
                )
            except WorkItemRefsRequiredError as exc:
                # Tracker intake always supplies the ticket ref, so this is a
                # defensive mapping rather than an expected path.
                await self._log_tracker_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=tracker_event.raw_payload_hash,
                    result="required_refs_missing",
                    reason=str(exc),
                )
                raise WorkItemRefsRequiredHTTPError(trigger.pipeline_id) from exc
            except BudgetReservationExceededError as exc:
                await self._log_tracker_refusal(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=tracker_event.raw_payload_hash,
                    result=BUDGET_RESERVATION_EVENT_RESULT,
                    reason=exc.event_detail(),
                )
                raise BudgetReservationHTTPError(dict(exc.detail)) from exc

            trigger_event = await self._log_event(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=tracker_event.raw_payload_hash,
                result="accepted",
                run_id=run.id,
                trigger_type="webhook",
            )
            # Persist the pre-trigger guardrail evidence against the accepted
            # event, mirroring the generic webhook path (FAR-214).
            self._persist_pre_trigger_guardrail_evidence(
                session,
                org_id=org_id,
                trigger_event_id=trigger_event.id,
                guardrail_results=guardrail_results,
            )
            trigger.last_fired_at = datetime.now(UTC)
            _log.info(
                "Tracker event accepted for trigger %s (%s %s) → run %s",
                trigger.id,
                sanitise_log_value(configured_provider),
                sanitise_log_value(tracker_event.provider_event_type),
                run.id,
            )
            return run, trigger_event, tracker_event.input_payload
        finally:
            await self._release_trigger_lock(session, trigger_id)

    async def replay_event(
        self,
        session: AsyncSession,
        *,
        trigger_id: uuid.UUID,
        event_id: uuid.UUID,
        org_id: uuid.UUID,
        snapshot_id: uuid.UUID,
    ) -> tuple[Run, TriggerEvent, dict[str, Any]]:
        """Re-fire a webhook run from a previous TriggerEvent log entry.

        Loads the original raw payload and re-runs the webhook pipeline.

        ``trigger_id`` is the trigger named by the replay route
        (``POST /triggers/{trigger_id}/webhook/replay/{event_id}``) and is the
        authority the caller was authenticated against — its HMAC secret for an
        unauthenticated replay, its pipeline's run-start team gate for an
        authenticated one. The event MUST belong to that trigger: the run is
        created on the event's trigger pipeline while ``snapshot_id`` is the
        PATH trigger's snapshot, so replaying another trigger's event would
        execute mismatched work (a run on pipeline B from pipeline A's
        snapshot) and bypass B's team gate. A mismatched event is refused with
        the SAME ``ReplayNotFoundError`` as a missing one.
        """
        result = await session.execute(
            select(TriggerEvent).where(
                TriggerEvent.id == event_id,
                TriggerEvent.organisation_id == org_id,
                TriggerEvent.trigger_id == trigger_id,
                TriggerEvent.trigger_type == "webhook",
                # Replayable outcomes: the original accepted delivery, plus a
                # delivery that was refused as BUSY (recorded post-unwind by
                # the route with its raw payload — replay is the recovery
                # path for those). Genuine validation failures stay
                # non-replayable.
                TriggerEvent.validation_result.in_(["accepted", "concurrency_limit_reached"]),
            )
        )
        event = result.scalar_one_or_none()
        if event is None:
            raise ReplayNotFoundError(event_id)
        # Belt-and-braces against a session/driver that ignores the predicate:
        # never proceed with an event bound to a different trigger.
        if event.trigger_id != trigger_id:
            raise ReplayNotFoundError(event_id)

        # Load trigger with advisory lock
        key1, key2 = _uuid_to_lock_keys(event.trigger_id)
        lock_result = await session.execute(
            text("SELECT pg_try_advisory_lock(:key1, :key2)"),
            {"key1": key1, "key2": key2},
        )
        if not lock_result.scalar_one():
            raise TriggerBusyError(event.trigger_id)
        try:
            trigger_result = await session.execute(
                select(Trigger).where(
                    Trigger.id == event.trigger_id,
                    Trigger.organisation_id == org_id,
                    Trigger.deleted_at.is_(None),
                )
            )
            trigger = trigger_result.scalar_one_or_none()
            if trigger is None:
                raise TriggerNotFoundError(event.trigger_id)
            if not trigger.active:
                raise TriggerInactiveError(event.trigger_id)

            # Org-wide pause kill-switch — a replay is a trigger-initiated run
            # and must honour the pause. No event write here; the route's
            # in-transaction catch writes the ``paused`` event.
            await ensure_triggers_resumable(session, org_id, trigger_id=event.trigger_id, trigger_type="webhook")

            # Load raw payload from WebhookPayload
            payload_result = await session.execute(
                select(WebhookPayload).where(
                    WebhookPayload.trigger_event_id == event_id,
                    WebhookPayload.organisation_id == org_id,
                )
            )
            stored = payload_result.scalar_one_or_none()
            if stored is None:
                raise ReplayNotFoundError(event_id)

            raw_payload = stored.raw_payload
            raw_body = stored.raw_body

            # Run the rest of the pipeline (skip HMAC + timestamp validation).
            # Pre-guardrail failure events below record the raw-body hash; the
            # canonical POST-guardrail hash is computed after the detection-only
            # guardrail pass for the downstream (post-guardrail) events.
            raw_body_hash = sha256_hex(raw_body)

            delivery = _WebhookDelivery(
                org_id=org_id,
                trigger=trigger,
                raw_body=raw_body,
                raw_payload=raw_payload,
                snapshot_id=snapshot_id,
            )
            cfg = trigger.config_json or {}
            _warn_unrecognised_config_keys(trigger.id, cfg)

            # No dedup check for replays - this is an intentional re-fire.
            # The original event already went through dedup validation.

            # Event type + value filtering — mirror the handle_webhook gate so a
            # re-fired event is held to the same filters as the original delivery.
            await self._enforce_event_acceptance(
                session,
                delivery,
                payload_hash=raw_body_hash,
                log_prefix="Replay",
                payload_subject="replayed webhook",
                use_dot_notation=True,
            )

            # Pre-trigger guardrail pass on replay — re-runs the pass
            # DETECTION-ONLY (consistent with the run-creation seam's
            # ``is_replay=True`` handling): no block decision, no redaction act.
            # A replay bypasses dedup but must still be guardrail-checked (the
            # payload may have been fixed since the original delivery). The
            # canonical POST-guardrail hash feeds the post-guardrail events.
            post_guardrail_payload, payload_hash, guardrail_results = await self._run_pre_trigger_guardrail(
                session,
                org_id=org_id,
                trigger=trigger,
                raw_payload=raw_payload,
                raw_body=raw_body,
                payload_hash=raw_body_hash,
                is_replay=True,
            )

            # Flood protection
            active_count = await self._count_active_runs(session, trigger.id)
            if active_count >= trigger.max_concurrent_runs:
                await self._log_event(
                    session,
                    trigger=trigger,
                    org_id=org_id,
                    payload_hash=payload_hash,
                    result="concurrency_limit_reached",
                )
                raise ConcurrentRunLimitError(trigger.id, trigger.max_concurrent_runs)

            # Payload mapping — derived from the POST-guardrail payload (a
            # detection-only replay leaves the payload unchanged, but the
            # mapping source is kept consistent with handle_webhook).
            mapping: dict[str, str] = cfg.get("payload_mapping", {})
            input_payload = _carry_push_mode(
                post_guardrail_payload,
                _apply_payload_mapping(post_guardrail_payload, mapping),
            )
            # FAR-1034: stamp the CI-failure identity PRE-mapping (same reason as
            # handle_webhook); a replayed run is the same work unit and must count
            # as in flight for a later delivery.
            ci_failure_coalesce_key = derive_ci_failure_coalesce_key(post_guardrail_payload)

            # Rate limit check
            rate_limit = await self._resolve_rate_limit_state(
                session,
                delivery,
                input_payload=input_payload,
                payload_hash=payload_hash,
            )

            # Create run (a replay is flagged via is_replay so downstream
            # consumers can distinguish re-fires from original deliveries).
            run, trigger_event = await self._create_webhook_run(
                session,
                delivery,
                input_payload=input_payload,
                payload_hash=payload_hash,
                rate_limit=rate_limit,
                is_replay=True,
                ci_failure_coalesce_key=ci_failure_coalesce_key,
            )
            self._persist_pre_trigger_guardrail_evidence(
                session,
                org_id=org_id,
                trigger_event_id=trigger_event.id,
                guardrail_results=guardrail_results,
            )

            return run, trigger_event, input_payload
        finally:
            await session.execute(
                text("SELECT pg_advisory_unlock(:key1, :key2)"),
                {"key1": key1, "key2": key2},
            )

    # ------------------------------------------------------------------
    # Polling trigger
    # ------------------------------------------------------------------

    async def schedule_polling_trigger(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        _org_id: uuid.UUID,
    ) -> None:
        """Register/update a polling trigger's scheduled next fire.

        Computes ``next_fire_at`` from ``poll_interval_seconds`` and persists it
        on the trigger row. ``fire_due_triggers`` (system cron) picks it up on
        the next tick.
        """
        config = trigger.config_json or {}
        raw_interval = config.get("poll_interval_seconds")
        if raw_interval is None:
            raw_interval = 60
        elif not isinstance(raw_interval, (int, float)) or raw_interval < 1:
            raise ValueError(f"poll_interval_seconds must be >= 1, got {raw_interval!r}")
        interval = max(int(raw_interval), 1)
        now = datetime.now(UTC)
        trigger.next_fire_at = now + timedelta(seconds=interval)
        await session.flush()

    @staticmethod
    async def evaluate_condition(
        session: AsyncSession,
        *,
        _trigger: Trigger,
        org_id: uuid.UUID,
        connector_instance_id: uuid.UUID,
        poll_query: str,
        condition_expression: str | None = None,
    ) -> dict[str, Any]:
        """Run *poll_query* via the connector and evaluate *condition_expression*.

        Returns a dict with keys:
          - ``status``: ``"condition_met"`` | ``"no_match"`` | ``"error"``
          - ``records``: query result records (only on success)
          - ``error``: error detail (only on error)
          - ``fail_closed``: ``True`` only on a shared-rate-budget outage (FAR-442)

        This is a sync-friendly evaluation meant for testing or manual one-off
        checks. For automatic scheduled evaluation use the SAQ fire job path.
        """
        from farna.connectors._rate_bucket import SharedBudgetUnavailableError
        from farna.connectors.base import ConnectorPermissionError
        from farna.core.trigger_engine.polling import (
            _build_polling_connector_from_instance,
            _close_polling_resources,
        )
        from farna.core.trigger_engine.polling import (
            evaluate_condition as _evaluate_condition,
        )

        conn_result = await session.execute(
            select(ConnectorInstance).where(
                ConnectorInstance.id == connector_instance_id,
                ConnectorInstance.organisation_id == org_id,
            )
        )
        instance = conn_result.scalar_one_or_none()
        if instance is None:
            return {
                "status": "error",
                "error": f"Connector instance {connector_instance_id} not found",
            }

        connector = None
        redis_client = None
        try:
            try:
                # FAR-1595: pass the owning trigger's pipeline so
                # ``enforce_polling_team_scope`` has the team context to judge
                # against. Without it a TEAM-PRIVATE instance is denied
                # outright (no context = no verified team scope), so the
                # forwarding is what makes a legitimate cross-check possible —
                # this was the one place a real Trigger row was in hand but
                # the context was not forwarded, leaving the cross-team read
                # refused for the wrong reason (or, before the gate went
                # fail-closed, unchecked).
                connector, redis_client = await _build_polling_connector_from_instance(
                    session,
                    instance,
                    org_id,
                    pipeline_id=getattr(_trigger, "pipeline_id", None),
                )
            except asyncio.CancelledError:
                raise
            except ConnectorPermissionError as exc:
                # FAR-1583 fail-closed: the instance's allowlist excludes
                # ``read`` (or its allowed_operations is malformed), or
                # FAR-1595: its TEAM scope does not cover the trigger's
                # pipeline. No credential was decrypted and no query ran.
                # Named explicitly rather than folded into the generic
                # "Connector init failed" arm so an ACL decision is never
                # reported as a build error.
                return {
                    "status": "error",
                    "error": f"Connector ACL denied read: {str(exc)[:200]}",
                    "acl_denied": True,
                }
            except SharedBudgetUnavailableError as exc:
                # Fail-closed (FAR-442): a configured-but-unresolvable shared rate
                # budget must not be downgraded to the per-process local bucket.
                # Return the error contract dict rather than raising — this is a
                # diagnostics path, and a raised failure would surface as a generic
                # 500 instead of an explicit, actionable budget error. The connector
                # is closed in the finally below.
                return {
                    "status": "error",
                    "error": f"shared rate-limit budget unavailable: {exc}",
                    "fail_closed": True,
                }
            except Exception as exc:
                return {"status": "error", "error": f"Connector init failed: {str(exc)[:200]}"}

            try:
                query = ConnectorQuery(resource=poll_query)
                query_result = await connector.query(query)
            except asyncio.CancelledError:
                raise
            except SharedBudgetUnavailableError as exc:
                # Fail-closed (FAR-442): the shared Redis rate budget is configured
                # but could not be charged during the query. Return the error dict
                # (the request was never sent on an unaccountable budget).
                return {
                    "status": "error",
                    "error": f"shared rate-limit budget unavailable: {exc}",
                    "fail_closed": True,
                }
            except Exception as exc:
                return {"status": "error", "error": f"Query failed: {str(exc)[:200]}"}

            try:
                matched = _evaluate_condition(query_result, condition_expression)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {"status": "error", "error": f"Condition evaluation failed: {str(exc)[:200]}"}

            return {
                "status": "condition_met" if matched else "no_match",
                "records": query_result.records,
                "total": query_result.total,
            }
        finally:
            # The connector + shared Redis client are fresh builds (FAR-442) — the
            # caller owns both and must release them regardless of outcome.
            await _close_polling_resources(connector, redis_client)

    # ------------------------------------------------------------------
    # Dedup cleanup
    # ------------------------------------------------------------------

    @staticmethod
    async def cleanup_expired_dedup_hashes(session: AsyncSession, limit: int | None = None) -> int:
        """Delete expired webhook_dedup_hashes rows.

        Acquires a Postgres advisory lock (key=20250601) on PostgreSQL to prevent
        concurrent cleanup across workers. On other backends the lock is skipped.
        Returns the number of deleted rows.

        Args:
            session: Active database session.
            limit: Optional cap on the rows deleted per call (SAQ cron batching
                — FAR-661); ``None`` (the default) deletes every expired row in
                one pass, preserving the manual ``POST /triggers/cleanup-expired``
                behaviour.
        """
        if limit is not None and limit < 1:
            raise ValueError(f"limit must be >= 1 or None, got {limit}")
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            lock_acquired = await session.execute(text("SELECT pg_try_advisory_xact_lock(20250601)"))
            if not lock_acquired.scalar_one():
                return 0

        now = datetime.now(UTC)
        expired_query = select(WebhookDedupHash.id).where(WebhookDedupHash.expires_at <= now)
        if limit is not None:
            expired_query = expired_query.limit(limit)
        result = await session.execute(expired_query)
        expired_ids = result.scalars().all()
        if not expired_ids:
            return 0

        await session.execute(delete(WebhookDedupHash).where(WebhookDedupHash.id.in_(expired_ids)))
        return len(expired_ids)

    @staticmethod
    async def cleanup_expired_payloads(session: AsyncSession) -> int:
        """Delete expired webhook_payloads rows. Returns the number of deleted rows."""
        now = datetime.now(UTC)
        result = await session.execute(select(WebhookPayload.id).where(WebhookPayload.expires_at <= now))
        expired_ids = result.scalars().all()
        if not expired_ids:
            return 0

        await session.execute(delete(WebhookPayload).where(WebhookPayload.id.in_(expired_ids)))
        return len(expired_ids)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_rate_limit_key(input_payload: dict[str, Any], config: dict[str, Any]) -> str:
        """Extract key_fields from input_payload and serialize as sorted JSON.

        With match_mode="exact", the values of each field become part of the key.
        With match_mode="presence", only the presence (non-null) of each field matters.
        """
        key_fields: list[str] = config.get("key_fields", [])
        match_mode: str = config.get("match_mode", "exact")
        extracted: dict[str, Any] = {}
        for field_path in key_fields:
            value = _extract_field(input_payload, field_path)
            if match_mode == "presence":
                extracted[field_path] = "__present__" if value is not None else None
            else:
                extracted[field_path] = value
        return json.dumps(extracted, sort_keys=True)

    @staticmethod
    async def _count_recent_rate_limited(
        session: AsyncSession,
        pipeline_id: uuid.UUID,
        key: str,
        window_seconds: int,
    ) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=window_seconds)
        result = await session.execute(
            select(func.count()).where(
                Run.pipeline_id == pipeline_id,
                Run.rate_limit_key == key,
                Run.created_at > cutoff,
            )
        )
        return int(result.scalar_one() or 0)

    async def _load_trigger(
        self,
        session: AsyncSession,
        trigger_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> Trigger:
        """Load trigger row (no FOR UPDATE - caller holds advisory lock if needed).

        Soft-deleted triggers are excluded: every caller of this helper is a
        delivery path (webhook receive / Slack app_mention), and a deleted
        trigger must not accept new deliveries — a missing row raises
        TriggerNotFoundError exactly like the shared bootstrap helper does.
        """
        result = await session.execute(
            select(Trigger).where(
                Trigger.id == trigger_id,
                Trigger.organisation_id == org_id,
                Trigger.deleted_at.is_(None),
            )
        )
        trigger = result.scalar_one_or_none()
        if trigger is None:
            raise TriggerNotFoundError(trigger_id)
        if not trigger.active:
            raise TriggerInactiveError(trigger_id)
        return trigger

    async def _count_active_runs(self, session: AsyncSession, trigger_id: uuid.UUID) -> int:
        """Count the runs occupying this trigger's concurrency slots.

        FAR-1999: a ``pending`` run counts only while it is inside the
        create→dispatch grace window. A run that has been accepted but is
        still queued (or capacity-deferred) is not executing and must not
        hold a slot for the whole time it waits — the observed failure mode
        was a single pending run occupying one of eight slots for ~50 minutes
        with no live dispatch. Delegates to the shared
        :func:`farna.core.run_admission.count_trigger_slot_occupancy`, so
        every trigger lane shares one implementation of the grace semantics.
        """
        return await count_trigger_slot_occupancy(session, trigger_id)

    def _persist_pre_trigger_guardrail_evidence(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        trigger_event_id: uuid.UUID,
        guardrail_results: list[Any],
    ) -> None:
        """Persist muted pre-trigger results without creating a Run.

        The normal guardrail evidence sink is attached to ``create_run`` and
        therefore cannot observe an intake block.  Only the result DTOs are
        persisted here; the payload never enters the result detail or evidence
        value.  The event id is the durable subject for this runless delivery.
        """
        if not guardrail_results:
            return
        from farna.core.check_engine.evidence_layer import append_evidence
        from farna.db.models.trigger_event_finding import TriggerEventFinding

        # ``CheckResult`` is intentionally run- or suite-run-scoped. Intake
        # blocks create neither, so writing one here would violate
        # ``ck_check_results_run_xor_suite`` and roll back the committed
        # TriggerEvent. The generic evidence store supports this runless
        # subject directly; the TriggerEvent remains the durable intake finding
        # and the evidence row records the guardrail decision against it.
        for result in guardrail_results:
            session.add(
                TriggerEventFinding(
                    organisation_id=org_id,
                    trigger_event_id=trigger_event_id,
                    check_id=result.check_id,
                    passed=result.passed,
                    outcome=str(result.outcome),
                    score=result.score,
                    detail=result.detail[:2000],
                )
            )
            append_evidence(
                session,
                organisation_id=org_id,
                key=f"check_guardrail_{result.check_id}",
                subject_type="trigger_event",
                subject_id=str(trigger_event_id),
                value=result.passed,
                producer_type="check",
                producer_id=result.check_id,
            )

    async def _store_raw_payload(
        self,
        session: AsyncSession,
        *,
        trigger_event_id: uuid.UUID | None,
        raw_body: bytes,
        raw_payload: dict[str, Any],
        org_id: uuid.UUID,
    ) -> WebhookPayload:
        """Store raw payload for replay. Expires after the dedup TTL + 1 hour."""
        stored = WebhookPayload(
            organisation_id=org_id,
            trigger_event_id=trigger_event_id,
            raw_body=raw_body,
            raw_payload=raw_payload,
            expires_at=datetime.now(UTC) + timedelta(seconds=_DEDUP_TTL_SECONDS + 3600),
        )
        session.add(stored)
        await session.flush()
        return stored

    async def _try_insert_dedup(
        self,
        session: AsyncSession,
        trigger_id: uuid.UUID,
        org_id: uuid.UUID,
        payload_hash: str,
        ttl_seconds: int | None = None,
    ) -> bool:
        """Try to insert a dedup hash row. Return True if new, False if duplicate.

        *ttl_seconds* overrides the default 5-minute TTL (used by the
        FAR-1034 CI-failure coalesce gate, which needs a longer window than a
        byte-identical replay dedup).

        Uses a savepoint so IntegrityError from a concurrent insert does not
        roll back the outer transaction.
        """
        now = datetime.now(UTC)
        ttl = _DEDUP_TTL_SECONDS if ttl_seconds is None else ttl_seconds

        existing = await session.execute(
            select(WebhookDedupHash).where(
                WebhookDedupHash.trigger_id == trigger_id,
                WebhookDedupHash.payload_hash == payload_hash,
                WebhookDedupHash.expires_at > now,
            )
        )
        if existing.scalar_one_or_none() is not None:
            return False

        await session.execute(
            delete(WebhookDedupHash).where(
                WebhookDedupHash.trigger_id == trigger_id,
                WebhookDedupHash.payload_hash == payload_hash,
                WebhookDedupHash.expires_at <= now,
            )
        )

        dedup = WebhookDedupHash(
            organisation_id=org_id,
            trigger_id=trigger_id,
            payload_hash=payload_hash,
            expires_at=now + timedelta(seconds=ttl),
        )
        try:
            async with session.begin_nested():
                session.add(dedup)
                await session.flush()
        except IntegrityError as exc:
            if _is_unique_violation(exc):
                return False
            raise
        return True

    async def _log_event(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        payload_hash: str,
        result: str,
        run_id: uuid.UUID | None = None,
        error_detail: str | None = None,
        trigger_type: str | None = None,
    ) -> TriggerEvent:
        resolved_type = trigger_type if trigger_type is not None else trigger.trigger_type
        if resolved_type == OBSERVABILITY_ALERT_TRIGGER_TYPE:
            stored_type = OBSERVABILITY_ALERT_STORED_TYPE
            alert_provider = getattr(trigger, "alert_provider", None)
        else:
            stored_type = resolved_type
            alert_provider = None
        event = TriggerEvent(
            organisation_id=org_id,
            trigger_id=trigger.id,
            stored_trigger_type=stored_type,
            alert_provider=alert_provider,
            raw_payload_hash=payload_hash,
            validation_result=result,
            run_id=run_id,
            error_detail=error_detail,
        )
        session.add(event)
        await session.flush()
        return event

    async def record_tracker_refusal(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        raw_body: bytes,
        result: str,
        reason: str,
    ) -> TriggerEvent:
        """Record a tracker refusal discovered at the route boundary.

        The engine writes every refusal it detects in-transaction through
        :meth:`_log_tracker_refusal`; a body that cannot even be parsed as a
        JSON object is detected before the engine is reached, so the route
        calls this with the raw body to persist the same ``webhook``
        TriggerEvent (result ``parse_failed``) the engine would have written
        (FAR-2960 review: an unparseable delivery must not be silently dropped
        by returning the 400 before any event row is committed).
        """
        return await self._log_tracker_refusal(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=sha256_hex(raw_body),
            result=result,
            reason=reason,
        )

    async def _log_tracker_refusal(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
        org_id: uuid.UUID,
        payload_hash: str,
        result: str,
        reason: str,
    ) -> TriggerEvent:
        """Record a refused tracker delivery as a ``webhook`` TriggerEvent.

        Every tracker refusal — authentication, unparseable payload,
        non-actionable event, or a replayed delivery — is persisted with its
        reason so it is visible in the event log rather than dropped. The
        ``trigger_type`` is the trigger's own channel (``webhook``), which the
        ``ck_trigger_events_trigger_type`` CHECK vocabulary admits; provider
        provenance is recorded on the run's ``tracker_event`` input block. The
        ``error_detail`` column is bounded to 2000 characters by the model.
        """
        return await self._log_event(
            session,
            trigger=trigger,
            org_id=org_id,
            payload_hash=payload_hash,
            result=result,
            error_detail=reason[:2000],
            trigger_type="webhook",
        )

    async def _enforce_event_acceptance(
        self,
        session: AsyncSession,
        delivery: _WebhookDelivery,
        *,
        payload_hash: str,
        log_prefix: str,
        payload_subject: str,
        use_dot_notation: bool,
    ) -> None:
        """Enforce the accepted-events and value-filter/exclusion gates; reject on mismatch.

        Records an ``event_type_not_accepted`` or
        ``event_value_filter_not_accepted`` TriggerEvent and raises
        ``EventNotAcceptedError`` when the payload does not satisfy the trigger's
        event acceptance config. The TriggerEvent is written inside the caller's
        transaction; the in-transaction catch at the route boundary commits it
        before the HTTP 400 is surfaced. *log_prefix* / *payload_subject* adapt
        the log and error wording between webhook and replay delivery;
        *use_dot_notation* preserves the historical accepted-events lookup
        (top-level ``.get`` for webhooks vs dotted-path ``_extract_field`` for
        replays).
        """
        cfg = delivery.trigger.config_json or {}
        accepted_events: list[str] | None = cfg.get("accepted_events")
        if accepted_events:
            has_accepted_event = any(isinstance(_extract_field(delivery.raw_payload, event), dict) for event in accepted_events) if use_dot_notation else any(isinstance(delivery.raw_payload.get(event), dict) for event in accepted_events)
            if not has_accepted_event:
                _log.info(
                    "%s event type not accepted for trigger %s (accepted=%s, payload_keys=%s)",
                    log_prefix,
                    delivery.trigger.id,
                    accepted_events,
                    list(delivery.raw_payload.keys()),
                )
                await self._log_event(
                    session,
                    trigger=delivery.trigger,
                    org_id=delivery.org_id,
                    payload_hash=payload_hash,
                    result="event_type_not_accepted",
                )
                raise EventNotAcceptedError(
                    delivery.trigger.id,
                    reason=(f"none of the accepted event types {accepted_events} found in {payload_subject} payload (keys: {list(delivery.raw_payload.keys())})"),
                )

        event_filters = cfg.get("event_filters")
        if event_filters is not None and not _matches_event_filters(delivery.raw_payload, event_filters):
            _log.info(
                "%s event value filter not accepted for trigger %s (event_filters=%s, payload_keys=%s)",
                log_prefix,
                delivery.trigger.id,
                event_filters,
                list(delivery.raw_payload.keys()),
            )
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result="event_value_filter_not_accepted",
            )
            raise EventNotAcceptedError(
                delivery.trigger.id,
                reason=(f"event value filters {event_filters} not satisfied by {payload_subject} payload (keys: {list(delivery.raw_payload.keys())})"),
            )

        event_exclude_filters = cfg.get("event_exclude_filters")
        if event_exclude_filters is not None and not _passes_event_exclude_filters(delivery.raw_payload, event_exclude_filters):
            exclusion_reason = f"event_exclude_filters {event_exclude_filters} excluded the {payload_subject} payload (keys: {list(delivery.raw_payload.keys())})"
            _log.info(
                "%s event value exclusion not accepted for trigger %s (event_exclude_filters=%s, payload_keys=%s)",
                log_prefix,
                delivery.trigger.id,
                event_exclude_filters,
                list(delivery.raw_payload.keys()),
            )
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result="event_value_filter_not_accepted",
                error_detail=exclusion_reason[:2000],
            )
            raise EventNotAcceptedError(delivery.trigger.id, reason=exclusion_reason)

    async def _run_pre_trigger_guardrail(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        trigger: Trigger,
        raw_payload: dict[str, Any],
        raw_body: bytes,
        payload_hash: str,
        is_replay: bool,
    ) -> tuple[dict[str, Any], str, list[Any]]:
        """Run the pre-trigger guardrail pass; return (post-guardrail payload, canonical hash).

        A block outcome (webhook path only — replays are detection-only and
        never block) records a ``guardrail_blocked`` TriggerEvent, stores the
        raw payload for replay, and raises ``GuardrailBlockedAtIntakeError``.
        The canonical POST-guardrail payload hash is the dedup key (FAR-214).

        Takes the delivery primitives (not a ``_WebhookDelivery``) so the
        tracker intake can reuse the SAME seam before mapping its event — the
        guardrail boundary applies to every intake path, not just the generic
        webhook (FAR-2960 review).
        """
        from farna.core.trigger_engine.pre_guardrail import (
            GuardrailBlockedAtIntakeError,
            canonical_payload_hash,
            run_pre_trigger_guardrail_pass,
        )

        outcome = await run_pre_trigger_guardrail_pass(
            session,
            org_id=org_id,
            pipeline_id=trigger.pipeline_id,
            raw_payload=raw_payload,
            detection_only=is_replay,
        )
        if outcome.blocked:
            block_event = await self._log_event(
                session,
                trigger=trigger,
                org_id=org_id,
                payload_hash=payload_hash,
                result="guardrail_blocked",
                error_detail=outcome.block_message[:2000],
            )
            self._persist_pre_trigger_guardrail_evidence(
                session,
                org_id=org_id,
                trigger_event_id=block_event.id,
                guardrail_results=outcome.results,
            )
            # Store the raw payload for replay so the sender/provider can
            # retry after fixing — the delivery is reject-and-retry, NOT
            # acked-as-accepted.
            await self._store_raw_payload(
                session,
                trigger_event_id=block_event.id,
                raw_body=raw_body,
                raw_payload=raw_payload,
                org_id=org_id,
            )
            raise GuardrailBlockedAtIntakeError(
                outcome.block_message,
                guardrail_name=outcome.blocking_check_name,
            )
        if is_replay:
            _log.info(
                "guardrails.pre_trigger replay detection evaluated=%d for trigger %s pipeline %s",
                outcome.evaluated_count,
                trigger.id,
                trigger.pipeline_id,
            )
        else:
            _log.info(
                "guardrails.pre_trigger evaluated=%d redactions=%d for trigger %s pipeline %s",
                outcome.evaluated_count,
                len(outcome.redactions),
                trigger.id,
                trigger.pipeline_id,
            )
        return outcome.payload, canonical_payload_hash(outcome.payload), outcome.results

    async def _resolve_rate_limit_state(
        self,
        session: AsyncSession,
        delivery: _WebhookDelivery,
        *,
        input_payload: dict[str, Any],
        payload_hash: str,
    ) -> _RateLimitState:
        """Resolve the pipeline rate limit and raise when the budget is exhausted.

        The rate-limit config comes from the trigger's own ``rate_limit`` config
        (falling back to the pipeline's ``rate_limit_config`` when unset). When
        no budget is configured the returned state carries ``key=None``.
        """
        cfg = delivery.trigger.config_json or {}
        pipeline_rate_limit = cfg.get("rate_limit")
        if pipeline_rate_limit is None:
            from farna.db.models.pipeline import Pipeline

            # Org-only context (webhook automation has no user principal) — the
            # execution hatch lets the rate-limit fallback read a team-private
            # pipeline's config.
            await set_rls_execution_context(session)
            from farna.db.soft_delete import include_soft_deleted

            pipe_result = await session.execute(include_soft_deleted(select(Pipeline).where(Pipeline.id == delivery.trigger.pipeline_id)))
            pipeline = pipe_result.scalar_one_or_none()
            if pipeline is not None:
                pipeline_rate_limit = pipeline.rate_limit_config

        if not (pipeline_rate_limit and pipeline_rate_limit.get("max_triggers")):
            return _RateLimitState(key=None)

        max_triggers = int(pipeline_rate_limit["max_triggers"])
        window_seconds = int(pipeline_rate_limit.get("window_seconds", 3600))
        rate_limit_key = self._compute_rate_limit_key(input_payload, pipeline_rate_limit)
        recent_count = await self._count_recent_rate_limited(session, delivery.trigger.pipeline_id, rate_limit_key, window_seconds)
        if recent_count >= max_triggers:
            _log.warning(
                "Rate limit exceeded for pipeline %s: %d >= %d for key %s",
                delivery.trigger.pipeline_id,
                recent_count,
                max_triggers,
                rate_limit_key,
            )
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result="rate_limited",
            )
            raise PipelineRateLimitError(delivery.trigger.pipeline_id, rate_limit_key, max_triggers, window_seconds)
        return _RateLimitState(key=rate_limit_key, max_triggers=max_triggers, window_seconds=window_seconds)

    async def resolve_snapshot_id_for_trigger(
        self,
        session: AsyncSession,
        *,
        trigger: Trigger,
    ) -> uuid.UUID | None:
        """Resolve a trigger's channel binding to a concrete snapshot id.

        FAR-402 P6 release-channel hook: a trigger whose ``config_json`` binds a
        ``release_channel`` (``stable``/``canary``) resolves to the LATEST
        snapshot created under that channel so it executes the newest channel
        version rather than the live graph. An unbound trigger (``none``) or a
        channel with no snapshot returns ``None`` — the caller then pins the live
        graph, preserving current behaviour. The hook is deliberately minimal
        (a resolver, not a promotion/rollback controller).
        """
        if trigger is None:
            return None
        channel = resolve_channel_binding(trigger.config_json)
        if not is_routable_channel(channel):
            return None
        snapshot = await resolve_snapshot_for_channel(
            session,
            pipeline_id=trigger.pipeline_id,
            channel=channel,
            organisation_id=trigger.organisation_id,
        )
        return snapshot.id if snapshot is not None else None

    async def _create_webhook_run(
        self,
        session: AsyncSession,
        delivery: _WebhookDelivery,
        *,
        input_payload: dict[str, Any],
        payload_hash: str,
        rate_limit: _RateLimitState,
        is_replay: bool | None = None,
        ci_failure_coalesce_key: str | None = None,
    ) -> tuple[Run, TriggerEvent]:
        """Create the run for a webhook/replay delivery and audit + store payload.

        Maps a ``RateLimitConflictError`` from ``create_run`` onto
        ``PipelineRateLimitError`` (recording a ``rate_limited`` event first),
        then records the ``accepted`` event and stores the raw payload for
        replay. ``is_replay`` is forwarded verbatim so downstream consumers can
        distinguish re-fires from original deliveries.

        FAR-604 admission healing, applied before the insert:

        * D2 queue coalescing (original deliveries only) — when the trigger's
          payload carries a stable coalesce key (GitHub repo + PR/issue
          number) and ``config_json.coalesce_pending`` is not ``false``
          (default ON), a NEW delivery is folded into the pipeline's
          UNSTARTED pending run for the same key: ``coalesced`` event, the
          existing run returned, no new row.
        * D3 dispatcher backpressure — when no coalesce target exists and the
          pipeline's pending queue is over depth/age limits, run creation is
          refused: ``backpressure_skipped`` event + ``PipelineBackpressureError``
          (the route maps it to 429; the sender retries). Replays bypass both
          (an intentional re-fire must never be refused or folded).
        """
        cfg = delivery.trigger.config_json or {}
        refs = _extract_work_item_refs(input_payload, cfg.get("work_item_ref_paths"))

        coalesce_key: str | None = None
        if not is_replay and coalesce_enabled(cfg):
            coalesce_key = derive_webhook_coalesce_key(delivery.raw_payload)
            if coalesce_key is not None:
                coalesced = await coalesce_pending_run(
                    session,
                    org_id=delivery.org_id,
                    pipeline_id=delivery.trigger.pipeline_id,
                    coalesce_key=coalesce_key,
                    input_payload=input_payload,
                )
                if coalesced is not None:
                    _log.info(
                        "Webhook coalesced for trigger %s into pending run %s (key=%s)",
                        delivery.trigger.id,
                        coalesced.id,
                        coalesce_key,
                    )
                    trigger_event = await self._log_event(
                        session,
                        trigger=delivery.trigger,
                        org_id=delivery.org_id,
                        payload_hash=payload_hash,
                        result="coalesced",
                        run_id=coalesced.id,
                    )
                    await self._store_raw_payload(
                        session,
                        trigger_event_id=trigger_event.id,
                        raw_body=delivery.raw_body,
                        raw_payload=delivery.raw_payload,
                        org_id=delivery.org_id,
                    )
                    return coalesced, trigger_event

        if not is_replay:
            backpressured, reason = await evaluate_backpressure(session, pipeline_id=delivery.trigger.pipeline_id)
            if backpressured:
                await self._log_event(
                    session,
                    trigger=delivery.trigger,
                    org_id=delivery.org_id,
                    payload_hash=payload_hash,
                    result="backpressure_skipped",
                    error_detail=reason,
                )
                raise PipelineBackpressureError(delivery.trigger.pipeline_id, reason)

        try:
            run = await create_run(
                session,
                org_id=delivery.org_id,
                pipeline_id=delivery.trigger.pipeline_id,
                snapshot_id=delivery.snapshot_id,
                trigger_type="webhook",
                input_payload=input_payload,
                trigger_id=delivery.trigger.id,
                rate_limit_key=rate_limit.key,
                work_item_refs=refs,
                is_replay=is_replay,
                coalesce_key=coalesce_key,
                ci_failure_coalesce_key=ci_failure_coalesce_key,
            )
        except RateLimitConflictError as exc:
            _log.warning(
                "Rate limit conflict for pipeline %s: %s",
                delivery.trigger.pipeline_id,
                exc.rate_limit_key,
            )
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result="rate_limited",
            )
            raise PipelineRateLimitError(
                delivery.trigger.pipeline_id,
                exc.rate_limit_key,
                rate_limit.max_triggers,
                rate_limit.window_seconds,
            ) from exc
        except BudgetReservationExceededError as exc:
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result=BUDGET_RESERVATION_EVENT_RESULT,
                error_detail=exc.event_detail(),
            )
            raise BudgetReservationHTTPError(dict(exc.detail)) from exc
        except WorkItemRefsRequiredError as exc:
            # FAR-794 slice 2b: a required-refs pipeline refused a delivery that
            # supplied no work-item refs. The delivery is REJECT-and-retry, not
            # acked-as-accepted: raise a typed 422 — the webhook route's
            # passthrough ``except HTTPException: raise`` (the same contract
            # core.trigger_validation already relies on) surfaces it verbatim as
            # ``422 work_item_refs_required`` so the SENDER can react; it must
            # never become a 500.
            #
            # FAR-1916: the class is ``WorkItemRefsRequiredHTTPError`` — an
            # ``HTTPException`` SUBCLASS — so the webhook receive + replay routes
            # can distinguish this 422 from any other and re-record the
            # ``required_refs_missing`` refusal AFTER the main transaction
            # unwinds. The in-transaction ``_log_event`` below is the engine's own
            # refusal record (mirroring the backpressure pattern); it rolls back
            # with the unwinding 422, so the route re-records it in a fresh
            # transaction — without that the refusal was silent (FAR-1916).
            _log.warning(
                "Required work-item refs missing for pipeline %s",
                delivery.trigger.pipeline_id,
            )
            await self._log_event(
                session,
                trigger=delivery.trigger,
                org_id=delivery.org_id,
                payload_hash=payload_hash,
                result="required_refs_missing",
                error_detail=str(exc),
            )
            raise WorkItemRefsRequiredHTTPError(delivery.trigger.pipeline_id) from exc

        # Audit log + store raw payload for replay (re-replay support)
        trigger_event = await self._log_event(
            session,
            trigger=delivery.trigger,
            org_id=delivery.org_id,
            payload_hash=payload_hash,
            result="accepted",
            run_id=run.id,
        )
        await self._store_raw_payload(
            session,
            trigger_event_id=trigger_event.id,
            raw_body=delivery.raw_body,
            raw_payload=delivery.raw_payload,
            org_id=delivery.org_id,
        )
        # A delivery that reached run creation counts as this trigger having
        # fired — stamp ``last_fired_at`` so the trigger list/UI (and the
        # staging webhook e2e journey) reflects the real delivery time, the
        # same way cron/polling stamp it on run creation. Coalesced,
        # backpressured and refused deliveries return/raise earlier and
        # correctly leave the stamp alone.
        delivery.trigger.last_fired_at = datetime.now(UTC)
        return run, trigger_event


# ---------------------------------------------------------------------------
# Dependent-trigger suppression for guardrail-blocked runs (FAR-213)
# ---------------------------------------------------------------------------


async def is_guardrail_blocked_run(session: AsyncSession, run_id: uuid.UUID) -> bool:
    """True when *run_id* is a guardrail-blocked terminal run.

    A guardrail block is terminal ``check_failed`` with ``error_code``
    ``check_blocked``. Dependent triggers (e.g. agent_signal children fired on a
    source node's completion) must never fire as a consequence of such a run —
    its side effects are compensated, not published. Read-only; org-scoped via
    the caller's RLS context.
    """
    # Imported lazily: importing ``farna.core.pipeline_engine.error_codes``
    # executes the pipeline_engine package __init__, which imports executor.py
    # and then agent_signal.py, which imports this package while it is still
    # initialising. A module-level import here would create that cycle.
    from farna.core.pipeline_engine.error_codes import CHECK_BLOCKED_RAW_CODES

    result = await session.execute(
        select(func.count()).where(
            Run.id == run_id,
            Run.status == "check_failed",
            Run.error_code.in_(sorted(CHECK_BLOCKED_RAW_CODES)),
        )
    )
    return int(result.scalar_one() or 0) > 0


async def record_dependent_suppressed(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    trigger_count: int,
) -> None:
    """Audit a dependent-trigger suppression (best-effort, guard-the-guard).

    Summary-only payload — never raw run/trigger content.
    """
    try:
        from farna.core.audit_logger import append_audit_event

        await append_audit_event(
            session,
            org_id=org_id,
            event_type="guardrail.dependent_suppressed",
            resource_type="run",
            resource_id=run_id,
            payload_json={"trigger_count": trigger_count, "reason": "source_run_guardrail_blocked"},
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("trigger_engine.dependent_suppressed_audit_failed run=%s", run_id)
