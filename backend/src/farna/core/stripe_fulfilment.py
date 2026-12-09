"""Stripe purchase fulfilment — idempotent license generation + email delivery.

Flow (FAR-178/180): Stripe webhook -> verify signature (in the route) ->
take the event's in-flight lease -> generate an Ed25519-signed team license ->
email it, with the public key that verifies it, to the customer -> claim the Stripe event id as delivered. The route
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
``2027-03-12``). UTC is the single calendar (FAR-2876): the accepted window is
``[UTC_today - 1 day, UTC_today + 91 days]`` — a one-day tolerance at each end
so a buyer in any time zone is never refused a date the checkout offered. A
date beyond that window is rejected with a distinct reason, never clamped. A
late payment is never refused for being in the past: the fulfilment path asks
for ``on_past="start_now"``, which starts the licence at the payment instant.
A key whose start is still in the future is VALID but not yet ACTIVE; the
instance parks it and activates it when the date arrives (``core.license``).

The chosen start moves the same ``term``-month window to a later date; it does
not extend the window past a previous expiry.
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from farna.core.email_service import EmailSendingError, send_email
from farna.core.event_dedup import LocalClaimRecord, acquire_lease, claim_event_id, is_event_claimed, release_lease
from farna.core.license import DEFAULT_RENEWAL_MODE, RENEWAL_MODE_AUTO, parse_and_verify
from farna.core.license_signing import generate_team_license, public_key_for_signing_key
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

_AUTO_RENEWAL_NOTE = "Your subscription renews every 12 months at the price you agreed at checkout until you cancel. To cancel, email admin@farnalabs.com before the renewal date."
_MANUAL_RENEWAL_NOTE = "This license does not renew automatically."

_COMPANY_NOTE = "Farna Labs Ltd, registered in Scotland, company number SC902134. Registered office: Farna Labs, Clyde Offices, 48 West George Street, Glasgow, G2 1BP."

_SET_BOTH_STEP = "Set both of these variables on the API and worker processes of your Farna Control instance, replacing any earlier values."
_WHERE_TO_SET_STEP = "Docker Compose: add both lines to your .env file, then run docker compose up -d. Helm: set both under backend.env. Native install: add both lines to config.env in the data directory."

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

#: The committed forward horizon in days. A start later than this (plus the
#: one-day tolerance below) is rejected — a licence bought today cannot
#: reasonably begin that far out.
STARTS_AT_MAX_AHEAD_DAYS = 90

#: One day of tolerance at each end of the accepted window. UTC is the single
#: calendar (FAR-2876), so this is what stops a buyer in the westernmost time
#: zone (local date still UTC yesterday) or the easternmost one (local date
#: already UTC tomorrow) being refused a date the other end accepted.
STARTS_AT_GRACE_DAYS = 1

#: The chosen start is earlier than one day before today (the grace day).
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


def _utc_date(instant: datetime) -> date:
    """The calendar date of *instant* in UTC — the single calendar for starts."""
    return instant.astimezone(UTC).date()


def _check_past_start(start: datetime, reference: datetime, value: str) -> None:
    """Reject a start earlier than the one-day grace before the reference date.

    UTC yesterday is accepted: a buyer whose local "today" is still UTC
    yesterday must not be refused. A start older than that was never a valid
    checkout date, so it is a mistake rather than a time-zone edge.
    """
    earliest = _utc_date(reference) - timedelta(days=STARTS_AT_GRACE_DAYS)
    if _utc_date(start) < earliest:
        raise StartsAtRejectedError(
            REASON_STARTS_AT_IN_PAST,
            f"The chosen licence start {value} has already passed: it is earlier than {earliest.isoformat()}, one day before the payment date {_utc_date(reference).isoformat()}, so no licence was issued.",
            value=value,
        )


def _check_future_horizon(start: datetime, reference: datetime, value: str) -> None:
    """Reject a start beyond the 90-day horizon plus its one-day tolerance."""
    latest = _utc_date(reference) + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS + STARTS_AT_GRACE_DAYS)
    if _utc_date(start) > latest:
        raise StartsAtRejectedError(
            REASON_STARTS_AT_TOO_FAR_AHEAD,
            f"The chosen licence start {value} is more than {STARTS_AT_MAX_AHEAD_DAYS} days ahead; the latest allowed start is {latest.isoformat()}, so no licence was issued.",
            value=value,
        )


def resolve_starts_at(
    raw: str | None,
    *,
    now: datetime | None = None,
    on_past: Literal["keep", "start_now"] = "keep",
) -> datetime | None:
    """Validate a customer-chosen licence start and return it as an aware instant.

    ``raw`` is the ``starts_at`` value from the checkout/subscription metadata:
    an ISO 8601 date (the expected form, e.g. ``2027-03-12``) or a full ISO
    8601 datetime with an offset. A bare date is interpreted at midnight UTC.
    An absent/blank value means "start now" and returns ``None`` — the
    behaviour of every purchase before FAR-2146.

    UTC is the single calendar (FAR-2876). A chosen date is judged by its UTC
    date against the window
    ``[UTC_today - ``STARTS_AT_GRACE_DAYS``, UTC_today + ``STARTS_AT_MAX_AHEAD_DAYS`` + ``STARTS_AT_GRACE_DAYS``]``.
    The one-day tolerance at each end is what lets the westernmost and
    easternmost time zones pick the same dates the checkout offered.

    ``on_past`` decides what happens when the chosen start is at or before the
    reference instant:

    - ``"keep"`` (default) — enforce the full window and return the parsed
      start unchanged. A start earlier than ``UTC_today - 1 day`` raises
      :data:`REASON_STARTS_AT_IN_PAST`; UTC yesterday is accepted as-is.
    - ``"start_now"`` — enforce only the forward horizon. A start at or before
      the reference resolves to the reference instant (the licence is active
      now) and is never refused for being in the past. This is the fulfilment
      path's mode, so an invoice paid days after the chosen start still gets a
      key (FAR-2876).

    Raises :class:`StartsAtRejectedError` with a DISTINGUISHABLE ``reason``
    rather than clamping a date the checkout offered:

    - :data:`REASON_STARTS_AT_IN_PAST` — a ``"keep"`` start earlier than
      ``UTC_today - 1 day``.
    - :data:`REASON_STARTS_AT_TOO_FAR_AHEAD` — later than
      ``UTC_today + 91 days`` (the 90-day horizon plus the one-day tolerance).
    - :data:`REASON_STARTS_AT_MALFORMED` — not a parseable ISO 8601 value.

    ``now`` is injectable so the boundary can be pinned in tests; it must be
    timezone-aware (a naive value is read as UTC).
    """
    value = (raw or "").strip()
    if not value:
        return None
    if on_past not in ("keep", "start_now"):
        raise ValueError(f"on_past must be 'keep' or 'start_now', not {on_past!r}")

    parsed = _parse_starts_at_value(value)
    start = _as_aware(parsed)
    reference = _as_aware(now) if now is not None else datetime.now(UTC)

    _check_future_horizon(start, reference, value)
    if on_past == "start_now":
        if start <= reference:
            _log.info(
                "stripe.fulfilment.starts_at_starts_now chosen_start=%s adjusted_start=%s reference=%s",
                start.isoformat(),
                reference.isoformat(),
                reference.isoformat(),
                extra={
                    "chosen_start": start.isoformat(),
                    "adjusted_start": reference.isoformat(),
                    "reference_instant": reference.isoformat(),
                },
            )
            return reference
        return start

    _check_past_start(start, reference, value)
    return start


def _starts_at_sentence(starts_at: str | None, *, active_now: bool = False) -> str:
    """The email sentence stating when the licence begins.

    A key whose window starts later is VALID but not yet ACTIVE, so the email
    must say so: otherwise the customer installs it and sees Community with no
    explanation of why. A start the fulfiller moved to the payment instant
    (a late payment) is stated as active now, never as the past date the buyer
    originally chose.
    """
    if active_now:
        return " It is <strong>active now</strong>."
    if not starts_at:
        return ""
    return f" It becomes active on <strong>{html.escape(starts_at)}</strong>."


def _renewal_note(renewal_mode: str) -> str:
    """The renewal sentence for a licence; only ``auto`` promises a renewal."""
    return _AUTO_RENEWAL_NOTE if renewal_mode == RENEWAL_MODE_AUTO else _MANUAL_RENEWAL_NOTE


def _licence_email_html(
    license_key: str,
    public_key: str,
    expires_at: str,
    starts_at: str | None = None,
    *,
    active_now: bool = False,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
) -> str:
    key_html = html.escape(license_key)
    expiry_html = html.escape(expires_at or "N/A")
    start_sentence = _starts_at_sentence(starts_at, active_now=active_now)
    return f"""\
<html>
<body style="font-family: Arial, sans-serif; line-height: 1.5; color: #1f2937;">
  <p>Thank you for purchasing <strong>Farna Control Team License</strong>. Your license key and the public key that verifies it are:</p>
  <pre style="background:#f3f4f6;padding:12px;border-radius:6px;overflow-x:auto;">FARNA_CONTROL_LICENSE_KEY={key_html}
FARNA_CONTROL_LICENSE_PUBLIC_KEY={html.escape(public_key)}</pre>
  <p>This license is valid until <strong>{expiry_html}</strong>.{start_sentence}</p>
  <p>To activate it:</p>
  <ol>
    <li>{html.escape(_SET_BOTH_STEP)} {html.escape(_WHERE_TO_SET_STEP)}</li>
    <li>Restart the API and worker processes, then confirm the <strong>Team</strong> badge in the sidebar.</li>
  </ol>
  <p>See the installation guide at https://farna.dev/control/docs for configuration instructions.</p>
  <p>{html.escape(_renewal_note(renewal_mode))}</p>
  <p style="font-size:12px;color:#6b7280;">{html.escape(_COMPANY_NOTE)}</p>
</body>
</html>
"""


def _licence_email_text(
    license_key: str,
    public_key: str,
    expires_at: str,
    starts_at: str | None = None,
    *,
    active_now: bool = False,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
) -> str:
    if active_now:
        start_sentence = " It is active now."
    elif starts_at:
        start_sentence = f" It becomes active on {starts_at}."
    else:
        start_sentence = ""
    return (
        "Thank you for purchasing Farna Control Team License.\n\n"
        "Your license key and the public key that verifies it are:\n\n"
        f"FARNA_CONTROL_LICENSE_KEY={license_key}\n"
        f"FARNA_CONTROL_LICENSE_PUBLIC_KEY={public_key}\n\n"
        f"This license is valid until {expires_at or 'N/A'}.{start_sentence}\n\n"
        "To activate it:\n\n"
        f"1. {_SET_BOTH_STEP} {_WHERE_TO_SET_STEP}\n"
        "2. Restart the API and worker processes, then confirm the Team badge in the sidebar.\n\n"
        "See https://farna.dev/control/docs for full instructions.\n\n"
        f"{_renewal_note(renewal_mode)}\n\n"
        f"{_COMPANY_NOTE}"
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
    *,
    active_now: bool = False,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
) -> bool:
    """Send the team license key, and the public key that verifies it, to *to*.

    The public key is derived from the deployment's signing key, so it always
    matches the licence. Without it the customer's instance cannot activate, so
    a failed derivation sends nothing.


    ``starts_at`` is the signed start of the licence window when it is later
    than now (FAR-2146); the email then states that the key becomes active
    then, so a customer does not install a valid-but-parked key and wonder why
    the instance still reports Community. ``active_now`` states instead that
    the licence is active now — used when a late payment moved the start to
    the payment instant (FAR-2876). ``renewal_mode`` selects the renewal
    sentence and must match the claim signed into the key.

    Returns True on success, False on failure — never raises. The caller
    (``fulfil_team_purchase``) relies on the bool to decide whether the
    event may be claimed: a False result leaves the event unclaimed so Stripe's
    retries re-attempt the email.
    """
    try:
        public_key = public_key_for_signing_key(settings.license_private_key or None)
    except ValueError:
        _log.exception("stripe.fulfilment.public_key_derivation_failed to=%s", to)
        return False
    try:
        return await asyncio.to_thread(
            send_email,
            settings,
            [to],
            "Your Farna Control Team License",
            _licence_email_html(license_key, public_key, expires_at, starts_at, active_now=active_now, renewal_mode=renewal_mode),
            _licence_email_text(license_key, public_key, expires_at, starts_at, active_now=active_now, renewal_mode=renewal_mode),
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
    *,
    active_now: bool = False,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
) -> bool:
    """Send license email. Returns True on success, False on failure."""
    if not await email_team_license(
        settings,
        customer_email,
        license_key,
        expires_at,
        starts_at,
        active_now=active_now,
        renewal_mode=renewal_mode,
    ):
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


def _email_start_state(
    chosen_start: datetime | None,
    reference: datetime,
    billing_period: BillingPeriod | None,
) -> tuple[str | None, bool]:
    """The email's start sentence input: ``(iso_start_to_state, active_now)``.

    A renewal's period has already begun, so its email states no later start.
    A first purchase whose start is at or before the reference is active now, so
    the email must say so rather than repeat a past date the buyer chose
    (FAR-2876). Otherwise the future start is stated as-is.
    """
    if billing_period is not None or chosen_start is None:
        return None, False
    if chosen_start <= reference:
        return None, True
    return chosen_start.isoformat(), False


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
    on_past: Literal["keep", "start_now"] = "keep",
) -> str | None:
    """Idempotently fulfil a Stripe purchase: generate + email a team license.

    ``renewal_mode`` is the mode the emitted key will carry (FAR-2136). The
    caller derives it from the Stripe event: a subscription invoice mints
    ``"auto"``, a one-off mints ``"manual"``. The default stays ``"manual"`` so
    a caller that does not state the mode can never promise a renewal that was
    not bought.

    ``starts_at`` is the customer-chosen licence start read from the
    checkout/subscription metadata (FAR-2146): an ISO 8601 date such as
    ``2027-03-12``. It is validated by :func:`resolve_starts_at` against the
    UTC window ``[UTC_today - 1 day, UTC_today + 91 days]``; a value beyond
    it or an unparseable value raises :class:`StartsAtRejectedError` with a
    distinguishable ``reason`` — nothing is minted and the event is left
    unclaimed. An absent value mints exactly as before (the term starts now).

    ``on_past`` is passed through to :func:`resolve_starts_at`. The Stripe
    webhook uses ``"start_now"`` so a late payment — an invoice paid after the
    chosen start — is never refused: the licence starts at ``purchased_at`` and
    the email says it is active now (FAR-2876). The default ``"keep"`` enforces
    the full window and mints the chosen start unchanged.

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

        reference = _as_aware(purchased_at) if purchased_at is not None else datetime.now(UTC)
        if billing_period is not None:
            chosen_start: datetime | None = billing_period.start
            period_end: datetime | None = billing_period.end
            term_months = billing_period.months
        else:
            period_end = None
            try:
                chosen_start = resolve_starts_at(starts_at, now=reference, on_past=on_past)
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

        # A renewal's period has already begun, so its email states no later
        # start. A start at or before the reference is active now, and the email
        # must say so rather than repeat a past date the buyer chose.
        email_start, active_now = _email_start_state(chosen_start, reference, billing_period)
        if send_key_email and not await _send_license_email(
            settings,
            customer_email,
            license_key,
            expires_at,
            event_id,
            email_start,
            active_now=active_now,
            renewal_mode=renewal_mode,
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
