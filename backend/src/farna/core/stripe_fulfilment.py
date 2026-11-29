"""Stripe purchase fulfilment — idempotent license generation + email delivery.

Flow (FAR-178/180): Stripe webhook -> verify signature (in the route) ->
take the event's in-flight lease -> generate an Ed25519-signed team license ->
email it to the customer -> claim the Stripe event id as delivered. The route
waits for the outcome and answers 2xx ONLY for a delivered key (FAR-2864): a
2xx ends Stripe's retries, so it is never sent ahead of the delivery.

Only ``invoice.paid`` triggers fulfilment — the authoritative "money received"
signal. ``checkout.session.completed`` is deliberately a no-op in the route:
Stripe sends both events for a card-paid subscription, and fulfilling on both
would generate two licence keys for one purchase.

Idempotency: event ids are claimed in Redis (SETNX, 90-day TTL) so Stripe's
automatic retries and any manual replay never double-fulfil. The claim happens
ONLY AFTER a successful email send: a failed generation or send raises
:class:`LicenceNotDeliveredError` and leaves the event unclaimed, the route
answers non-2xx, and Stripe's automatic retries (up to three days in live
mode) re-attempt it. Retries are finite, so the route also alerts the operator
that the buyer has no key.

Concurrent deliveries of one event are serialised by a short-lived lease
(:data:`_LEASE_TTL_SECONDS`); the loser raises
:class:`FulfilmentInProgressError` and is retried later. The lease is released
when the attempt ends and expires by itself if the process dies mid-way.
Delivery is therefore AT LEAST ONCE: a process that dies after the SMTP server
accepted the message but before the claim re-sends on the next retry. The
``licence_id`` is derived from the event id, so such a repeat is recognisably
the same licence.

When Redis is unavailable process-local state is used — single-instance only.
This process keeps honouring what it recorded locally after Redis recovers
(FAR-2878); another process, or a restart, has no record of it.

Renewals (FAR-2863)
-------------------
A renewal is minted for the billed period the route reads from the invoice
(:class:`BillingPeriod`). The subscription metadata still carries the
``starts_at`` chosen at the first purchase; it is not applied to a renewal.

Chosen licence start (FAR-2146)
-------------------------------
A first purchase may state when the licence should begin, in the
checkout/subscription metadata as ``starts_at`` (ISO date, e.g.
``2027-03-12``). The date is validated at this boundary — a past start and one
more than ``STARTS_AT_MAX_AHEAD_DAYS`` ahead (counted on the seller's calendar,
see :func:`resolve_starts_at`) are rejected with distinct reasons, never
clamped — and the minted key carries the signed claim. A key
whose start is still in the future is VALID but not yet ACTIVE; the instance
parks it and activates it when the date arrives (``core.license``).

The chosen start moves the same ``term``-month window to a later date; it does
not extend the window past a previous expiry.
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from farna.core.email_service import EmailSendingError, send_email
from farna.core.event_dedup import LocalClaimRecord, acquire_lease, claim_event_id, is_event_claimed, release_lease
from farna.core.license import DEFAULT_RENEWAL_MODE, parse_and_verify
from farna.core.license_signing import generate_team_license
from farna.settings import Settings

_log = logging.getLogger(__name__)

# Idempotency key TTL — far beyond Stripe's retry window (hours-to-days) so
# duplicate deliveries and manual replays never double-fulfil.
_IDEMPOTENCY_TTL_SECONDS = 90 * 24 * 3600

#: How long an in-flight lease survives a holder that never releases it. It must
#: outlast a slow live attempt (SMTP retries, each bounded by ``smtp_timeout``)
#: and be far shorter than Stripe's three-day retry window.
_LEASE_TTL_SECONDS = 15 * 60

#: Mean calendar month, used only to express a billed period as a ``term``.
_DAYS_PER_MONTH = 30.44

#: Machine-readable reasons a paid purchase has no delivered key.
REASON_LICENCE_GENERATION_FAILED = "licence_generation_failed"
REASON_LICENCE_EMAIL_FAILED = "licence_email_failed"

_RENEWAL_NOTE = "Your Farna Control Team License renews annually at list price."

# ---------------------------------------------------------------------------
# Chosen licence start (FAR-2146)
#
# A customer may choose WHEN their licence starts, future-only. The metadata
# value is an ISO 8601 date (e.g. ``2027-03-12``). Two rules are enforced at
# the boundary — a past start and one too far ahead are REJECTED, never
# clamped, because a silent clamp hides the customer's mistake: a backdated
# start would grant free time, and an over-eager future start would leave the
# customer paying for a licence that does not begin when they think it does.
# ---------------------------------------------------------------------------

#: The furthest ahead a chosen start may be, in days. A start more than this
#: is rejected — a licence bought today cannot reasonably begin that far out.
STARTS_AT_MAX_AHEAD_DAYS = 90

#: The seller's calendar. The checkout counts the days ahead from "today" here,
#: so a chosen date's limit must too (FAR-2876); keep the two in step.
_SELLER_TIME_ZONE = "Pacific/Auckland"
#: The seller zone's largest UTC offset (daylight time), used only when no time
#: zone database is available: it can never refuse a date the checkout offered.
_SELLER_MAX_UTC_OFFSET = timedelta(hours=13)

#: The chosen start is earlier than today.
REASON_STARTS_AT_IN_PAST = "starts_at_in_past"
#: The chosen start is more than ``STARTS_AT_MAX_AHEAD_DAYS`` ahead.
REASON_STARTS_AT_TOO_FAR_AHEAD = "starts_at_too_far_ahead"
#: The metadata value is not a parseable ISO 8601 date/datetime.
REASON_STARTS_AT_MALFORMED = "starts_at_malformed"


class StartsAtRejectedError(ValueError):
    """A chosen licence start the fulfiller refuses to mint on.

    ``reason`` is machine-readable (one of the ``REASON_STARTS_AT_*``
    constants) so the route can report WHICH rule failed; ``detail`` is the
    operator-facing explanation.
    """

    def __init__(self, reason: str, detail: str, *, value: str | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.value = value


class LicenceNotDeliveredError(RuntimeError):
    """A paid purchase whose key was not generated or not emailed.

    The event is left unclaimed, so a redelivery attempts it again.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FulfilmentInProgressError(RuntimeError):
    """Another delivery of this event holds the lease; the outcome is unknown."""


@dataclass(frozen=True)
class BillingPeriod:
    """The service period a renewal invoice charged for (both timezone-aware)."""

    start: datetime
    end: datetime

    @property
    def months(self) -> int:
        return max(1, round((self.end - self.start).days / _DAYS_PER_MONTH))


# Process-local fallback for event-id idempotency when Redis is unavailable
# (single process only; production uses Redis).
_processed_event_ids = LocalClaimRecord()
_leases: dict[str, tuple[str, float]] = {}


def _as_aware(instant: datetime) -> datetime:
    """Read a naive datetime as UTC — metadata carries no local-time meaning."""
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)


def _parse_starts_at_value(value: str) -> datetime:
    """Parse a starts_at value, raising StartsAtRejectedError on failure."""
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise StartsAtRejectedError(
            REASON_STARTS_AT_MALFORMED,
            f"The chosen licence start {value!r} is not a valid ISO 8601 date (expected e.g. 2027-03-12), so no licence was issued.",
            value=value,
        ) from exc


def _is_date_only(value: str) -> bool:
    """Check if the value is a date-only (no time component)."""
    return "T" not in value and " " not in value


def _check_past_start(
    start: datetime,
    reference: datetime,
    value: str,
    date_only: bool,
) -> None:
    """Raise StartsAtRejectedError if start is in the past."""
    if date_only:
        if start.date() < reference.date():
            raise StartsAtRejectedError(
                REASON_STARTS_AT_IN_PAST,
                f"The chosen licence start {value} has already passed (today is {reference.date().isoformat()}); a licence cannot start in the past, so no licence was issued.",
                value=value,
            )
    elif start < reference:
        raise StartsAtRejectedError(
            REASON_STARTS_AT_IN_PAST,
            f"The chosen licence start {value} has already passed (now is {reference.isoformat()}); a licence cannot start in the past, so no licence was issued.",
            value=value,
        )


def _seller_date(instant: datetime) -> date:
    """The calendar date of *instant* in the seller's time zone."""
    zone: tzinfo
    try:
        zone = ZoneInfo(_SELLER_TIME_ZONE)
    except ZoneInfoNotFoundError:
        _log.exception("stripe.fulfilment.time_zone_data_missing zone=%s — using its largest UTC offset", _SELLER_TIME_ZONE)
        zone = timezone(_SELLER_MAX_UTC_OFFSET)
    return instant.astimezone(zone).date()


def _check_future_horizon(
    start: datetime,
    reference: datetime,
    value: str,
    date_only: bool,
) -> None:
    """Raise StartsAtRejectedError if start exceeds the allowed horizon."""
    horizon = reference + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS)
    if date_only:
        latest = _seller_date(reference) + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS)
        if start.date() > latest:
            raise StartsAtRejectedError(
                REASON_STARTS_AT_TOO_FAR_AHEAD,
                f"The chosen licence start {value} is more than {STARTS_AT_MAX_AHEAD_DAYS} days ahead; the latest allowed start is {latest.isoformat()}, so no licence was issued.",
                value=value,
            )
    elif start > horizon:
        raise StartsAtRejectedError(
            REASON_STARTS_AT_TOO_FAR_AHEAD,
            f"The chosen licence start {value} is more than {STARTS_AT_MAX_AHEAD_DAYS} days ahead; the latest allowed start is {horizon.isoformat()}, so no licence was issued.",
            value=value,
        )


def resolve_starts_at(raw: str | None, *, now: datetime | None = None) -> datetime | None:
    """Validate a customer-chosen licence start and return it as an aware instant.

    ``raw`` is the ``starts_at`` value from the checkout/subscription metadata:
    an ISO 8601 date (the expected form, e.g. ``2027-03-12``) or a full ISO
    8601 datetime with an offset. A bare date is interpreted at midnight UTC.
    An absent/blank value means "start now" and returns ``None`` — the
    behaviour of every purchase before FAR-2146.

    Raises :class:`StartsAtRejectedError` with a DISTINGUISHABLE
    ``reason`` rather than clamping:

    - :data:`REASON_STARTS_AT_IN_PAST` — the chosen start has already passed.
      A *date-only* value is compared by UTC calendar date, so choosing
      "today" is accepted for the whole day rather than being rejected once
      UTC midnight has passed.
    - :data:`REASON_STARTS_AT_TOO_FAR_AHEAD` — more than
      ``STARTS_AT_MAX_AHEAD_DAYS`` ahead (exactly 90 days is allowed). For a
      date-only value the days are counted from the date in the seller's time
      zone (:data:`_SELLER_TIME_ZONE`), as the checkout counts them. That date
      is never behind the UTC one and only moves forward between checkout and
      payment.
    - :data:`REASON_STARTS_AT_MALFORMED` — not a parseable ISO 8601 value.

    ``now`` is injectable so the boundary can be pinned in tests; it must be
    timezone-aware (a naive value is read as UTC).
    """
    value = (raw or "").strip()
    if not value:
        return None

    parsed = _parse_starts_at_value(value)
    start = _as_aware(parsed)
    reference = _as_aware(now) if now is not None else datetime.now(UTC)
    date_only = _is_date_only(value)

    _check_past_start(start, reference, value, date_only)
    _check_future_horizon(start, reference, value, date_only)

    return start


def _starts_at_sentence(starts_at: str | None) -> str:
    """The email sentence stating when the licence begins.

    A key whose window starts later is VALID but not yet ACTIVE, so the email
    must say so: otherwise the customer installs it and sees Community with no
    explanation of why.
    """
    if not starts_at:
        return ""
    return f" It becomes active on <strong>{html.escape(starts_at)}</strong>."


def _licence_email_html(license_key: str, expires_at: str, starts_at: str | None = None) -> str:
    key_html = html.escape(license_key)
    expiry_html = html.escape(expires_at or "N/A")
    start_sentence = _starts_at_sentence(starts_at)
    return f"""\
<html>
<body style="font-family: Arial, sans-serif; line-height: 1.5; color: #1f2937;">
  <p>Thank you for purchasing <strong>Farna Control Team License</strong>. Your license key is:</p>
  <pre style="background:#f3f4f6;padding:12px;border-radius:6px;overflow-x:auto;">FARNA_CONTROL_LICENSE_KEY={key_html}</pre>
  <p>This license is valid until <strong>{expiry_html}</strong>.{start_sentence}</p>
  <p>To activate it:</p>
  <ol>
    <li>Set <code>FARNA_CONTROL_LICENSE_KEY</code> to the value above in your Farna Control instance's environment.</li>
    <li>Restart the service, then confirm the <strong>Team</strong> badge in the sidebar.</li>
  </ol>
  <p>See the installation guide at https://farna.dev/control/docs for configuration instructions.</p>
  <p>{html.escape(_RENEWAL_NOTE)}</p>
</body>
</html>
"""


def _licence_email_text(license_key: str, expires_at: str, starts_at: str | None = None) -> str:
    start_sentence = f" It becomes active on {starts_at}." if starts_at else ""
    return (
        "Thank you for purchasing Farna Control Team License.\n\n"
        f"Your license key is:\n\n  FARNA_CONTROL_LICENSE_KEY={license_key}\n\n"
        f"This license is valid until {expires_at or 'N/A'}.{start_sentence}\n\n"
        "To activate it, set FARNA_CONTROL_LICENSE_KEY to the value above in your "
        "Farna Control instance's environment and restart the service. See "
        "https://farna.dev/control/docs for full instructions.\n\n"
        f"{_RENEWAL_NOTE}"
    )


#: Redis key namespace for fulfilment idempotency, and the log namespace the
#: shared dedup helper reports failures under.
_FULFILMENT_KEY_PREFIX = "stripe:fulfilled:"
_LEASE_KEY_PREFIX = "stripe:fulfilling:"
_DEDUP_LOG_NAMESPACE = "stripe.fulfilment"


async def _claim_event_id(settings: Settings, event_id: str) -> bool:
    """Atomically claim *event_id*. Returns True if newly claimed, False if already seen."""
    return await claim_event_id(
        settings,
        event_id,
        key_prefix=_FULFILMENT_KEY_PREFIX,
        ttl_seconds=_IDEMPOTENCY_TTL_SECONDS,
        fallback=_processed_event_ids,
        log_namespace=_DEDUP_LOG_NAMESPACE,
    )


async def _is_event_claimed(settings: Settings, event_id: str) -> bool:
    """Read-only check for whether *event_id* has already been fulfilled.

    Unlike :func:`_claim_event_id` this does NOT claim — it is the pre-email
    duplicate guard. The claim itself happens only AFTER the email send, so a
    transient SMTP failure leaves the event unclaimed and Stripe's retries can
    re-attempt. A duplicate delivery is skipped BEFORE emailing.
    """
    return await is_event_claimed(
        settings,
        event_id,
        key_prefix=_FULFILMENT_KEY_PREFIX,
        fallback=_processed_event_ids,
        log_namespace=_DEDUP_LOG_NAMESPACE,
    )


async def email_team_license(
    settings: Settings,
    to: str,
    license_key: str,
    expires_at: str,
    starts_at: str | None = None,
) -> bool:
    """Send the team license key to *to*.

    ``starts_at`` is the signed start of the licence window when it is later
    than now (FAR-2146); the email then states that the key becomes active
    then, so a customer does not install a valid-but-parked key and wonder why
    the instance still reports Community.

    Returns True on success, False on failure — never raises. The caller
    (``fulfil_team_purchase``) relies on the bool to decide whether the
    event may be claimed: a False result leaves the event unclaimed so Stripe's
    retries re-attempt the email.
    """
    try:
        return await asyncio.to_thread(
            send_email,
            settings,
            [to],
            "Your Farna Control Team License",
            _licence_email_html(license_key, expires_at, starts_at),
            _licence_email_text(license_key, expires_at, starts_at),
        )
    except EmailSendingError:
        _log.exception("stripe.fulfilment.email_failed to=%s", to)
        return False
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("stripe.fulfilment.email_unexpected_error to=%s", to)
        return False


async def _check_duplicate_event(settings: Settings, event_id: str) -> bool:
    """Check if event was already claimed. Returns True if duplicate."""
    if await _is_event_claimed(settings, event_id):
        _log.info("stripe.fulfilment.duplicate_event event_id=%s", event_id)
        return True
    return False


def _generate_and_verify_license(
    settings: Settings,
    org_name: str,
    term_months: int,
    event_id: str,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
    starts_at: datetime | None = None,
    period_end: datetime | None = None,
) -> tuple[str, str] | None:
    """Generate license key and verify it. Returns (license_key, expires_at) or None on failure."""
    try:
        license_key = generate_team_license(
            org_name,
            term_months=term_months,
            private_key_hex=settings.license_private_key or None,
            renewal_mode=renewal_mode,
            starts_at=starts_at,
            period_end=period_end,
            licence_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"stripe:{event_id}")),
        )
    except ValueError:
        _log.exception("stripe.fulfilment.license_generation_failed event_id=%s", event_id)
        return None

    validation = parse_and_verify(license_key)
    if not validation.valid or validation.license_data is None:
        _log.exception(
            "stripe.fulfilment.generated_license_failed_verification event_id=%s error=%s "
            "reason=%s hint=%s — unverifiable key not emailed; event left unclaimed so Stripe's "
            "retries re-attempt. The signing key (FARNA_CONTROL_LICENSE_PRIVATE_KEY) and the trust "
            "anchor (FARNA_CONTROL_LICENSE_PUBLIC_KEY) must be the two halves of one Ed25519 keypair.",
            event_id,
            validation.error,
            validation.reason,
            validation.hint,
        )
        return None
    return license_key, validation.license_data.expires_at


async def _send_license_email(
    settings: Settings,
    customer_email: str,
    license_key: str,
    expires_at: str,
    event_id: str,
    starts_at: str | None = None,
) -> bool:
    """Send license email. Returns True on success, False on failure."""
    if not await email_team_license(settings, customer_email, license_key, expires_at, starts_at):
        _log.error(
            "stripe.fulfilment.email_failed_event_not_claimed event_id=%s — event left unclaimed so Stripe's retries will re-attempt",
            event_id,
        )
        return False
    return True


async def _claim_event(settings: Settings, event_id: str) -> bool:
    """Claim event ID after successful email. Returns True if newly claimed."""
    if not await _claim_event_id(settings, event_id):
        _log.info("stripe.fulfilment.duplicate_event event_id=%s", event_id)
        return False
    return True


async def fulfil_team_purchase(
    settings: Settings,
    *,
    event_id: str,
    customer_email: str,
    org_name: str,
    term_months: int = 12,
    send_key_email: bool = True,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
    starts_at: str | None = None,
    purchased_at: datetime | None = None,
    billing_period: BillingPeriod | None = None,
) -> str | None:
    """Idempotently fulfil a Stripe purchase: generate + email a team license.

    ``renewal_mode`` is the mode the emitted key will carry (FAR-2136). The
    caller derives it from the Stripe event: a subscription invoice mints
    ``"auto"``, a one-off mints ``"manual"``. The default stays ``"manual"`` so
    a caller that does not state the mode can never promise a renewal that was
    not bought.

    ``starts_at`` is the customer-chosen licence start read from the
    checkout/subscription metadata (FAR-2146): an ISO 8601 date such as
    ``2027-03-12``. It is validated by :func:`resolve_starts_at` and a past
    date, one more than ``STARTS_AT_MAX_AHEAD_DAYS`` ahead, or an unparseable
    value raises :class:`StartsAtRejectedError` with a distinguishable
    ``reason`` — nothing is minted and the event is left unclaimed. An absent
    value mints exactly as before (the term starts now).

    ``purchased_at`` is the instant those date rules are judged against: when
    the purchase was paid (default: now). A redelivery days later must reach
    the same verdict as the first attempt, or a start of "today" could never
    be retried.

    ``billing_period`` is set for a renewal (FAR-2863). The key then covers
    exactly that period, and ``term_months`` and ``starts_at`` are not used.

    Ordering (FAR-180/FAR-2864): duplicate-check -> lease -> duplicate-check ->
    validate start -> generate -> email -> claim -> release. The event id is
    claimed ONLY AFTER a successful email send.

    Returns the delivered license key, or ``None`` when the event was already
    fulfilled. Raises :class:`LicenceNotDeliveredError` when generation or the
    email failed, and :class:`FulfilmentInProgressError` when another delivery
    holds the lease.
    """
    if await _check_duplicate_event(settings, event_id):
        return None

    token = await acquire_lease(
        settings,
        event_id,
        key_prefix=_LEASE_KEY_PREFIX,
        ttl_seconds=_LEASE_TTL_SECONDS,
        fallback=_leases,
        log_namespace=_DEDUP_LOG_NAMESPACE,
    )
    if token is None:
        _log.info("stripe.fulfilment.in_progress event_id=%s", event_id)
        raise FulfilmentInProgressError(event_id)
    try:
        # Checked again under the lease: the previous holder may have delivered
        # and released between the check above and the acquire.
        if await _check_duplicate_event(settings, event_id):
            return None

        if billing_period is not None:
            chosen_start: datetime | None = billing_period.start
            period_end: datetime | None = billing_period.end
            term_months = billing_period.months
        else:
            period_end = None
            try:
                chosen_start = resolve_starts_at(starts_at, now=purchased_at)
            except StartsAtRejectedError as exc:
                _log.exception(
                    "stripe.fulfilment.starts_at_rejected event_id=%s reason=%s value=%r detail=%s",
                    event_id,
                    exc.reason,
                    exc.value,
                    exc.detail,
                )
                raise

        license_data = _generate_and_verify_license(
            settings,
            org_name,
            term_months,
            event_id,
            renewal_mode,
            chosen_start,
            period_end,
        )
        if license_data is None:
            raise LicenceNotDeliveredError(REASON_LICENCE_GENERATION_FAILED)
        license_key, expires_at = license_data

        # A renewal's period has already begun, so its email states no later start.
        email_start = chosen_start.isoformat() if chosen_start is not None and billing_period is None else None
        if send_key_email and not await _send_license_email(
            settings,
            customer_email,
            license_key,
            expires_at,
            event_id,
            email_start,
        ):
            raise LicenceNotDeliveredError(REASON_LICENCE_EMAIL_FAILED)

        if not await _claim_event(settings, event_id):
            return None
    finally:
        await release_lease(
            settings,
            event_id,
            token,
            key_prefix=_LEASE_KEY_PREFIX,
            fallback=_leases,
            log_namespace=_DEDUP_LOG_NAMESPACE,
        )

    _log.info("stripe.fulfilment.license_generated event_id=%s org_name=%s", event_id, org_name)
    return license_key
