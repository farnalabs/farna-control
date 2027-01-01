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

Renewals
--------
A renewal is minted for the billed period the route reads from the invoice
(:class:`BillingPeriod`). Any ``starts_at`` metadata is ignored: the renewal
covers exactly the billed period.

First purchase
--------------
A first purchase always starts at the payment instant (``purchased_at``,
default now): the signed key carries ``starts_at`` there and expires 12 months
later, and the email says the licence is active now. A ``starts_at`` value in
the invoice, subscription or parent metadata is ignored — a future, out-of-range
or malformed value never delays the licence and never refuses a paid invoice.
The invoice amount does not gate fulfilment: a zero-value first invoice (a
fully discounted subscription) still mints its 12-month key, and the product
offers no free trial.

A key whose signed ``starts_at`` is still in the future is VALID but not yet
ACTIVE: the instance parks it and activates it when the date arrives
(``core.license``). This fulfilment path never mints a future-dated
first-purchase key; the parking support covers keys minted elsewhere.
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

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


def _starts_at_sentence(starts_at: str | None, *, active_now: bool = False) -> str:
    """The email sentence stating when the licence begins.

    A key whose window starts later is VALID but not yet ACTIVE, so the email
    must say so: otherwise the customer installs it and sees Community with no
    explanation of why. ``active_now`` states instead that the licence is
    already active — the first-purchase path starts at the payment instant.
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
    than now; the email then states that the key becomes active then, so a
    customer does not install a valid-but-parked key and wonder why the
    instance still reports Community. ``active_now`` states instead that the
    licence is active now — the first purchase path starts at the payment
    instant. ``renewal_mode`` selects the renewal sentence and must match the
    claim signed into the key.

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


def _email_start_state(billing_period: BillingPeriod | None) -> bool:
    """Whether the email must state the licence is active now.

    A first purchase starts at the payment instant, so its email says it is
    active now. A renewal's period has already begun, so its email states no
    start at all.
    """
    return billing_period is None


async def fulfil_team_purchase(
    settings: Settings,
    *,
    event_id: str,
    customer_email: str,
    org_name: str,
    term_months: int = 12,
    send_key_email: bool = True,
    renewal_mode: str = DEFAULT_RENEWAL_MODE,
    purchased_at: datetime | None = None,
    billing_period: BillingPeriod | None = None,
) -> str | None:
    """Idempotently fulfil a Stripe purchase: generate + email a team license.

    ``renewal_mode`` is the mode the emitted key will carry (FAR-2136). The
    caller derives it from the Stripe event: a subscription invoice mints
    ``"auto"``, a one-off mints ``"manual"``. The default stays ``"manual"`` so
    a caller that does not state the mode can never promise a renewal that was
    not bought.

    A first purchase always starts at ``purchased_at`` — the payment instant,
    defaulting to now. The signed key carries ``starts_at`` at that instant and
    expires 12 months later, and the email says the licence is active now. Any
    ``starts_at`` metadata is ignored; it never delays the licence and never
    refuses a paid invoice.

    ``purchased_at`` is when the purchase was paid (default: now). A redelivery
    days later keeps the same start, because the key starts at the payment
    instant rather than at the moment the retry runs.

    ``billing_period`` is set for a renewal (FAR-2863). The key then covers
    exactly that period, and ``term_months`` is not used.

    Ordering (FAR-180/FAR-2864): duplicate-check -> lease -> duplicate-check ->
    generate -> email -> claim -> release. The event id is claimed ONLY AFTER a
    successful email send.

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
        period_end: datetime | None
        if billing_period is not None:
            licence_start = billing_period.start
            period_end = billing_period.end
            term_months = billing_period.months
        else:
            licence_start = reference
            period_end = None

        license_data = _generate_and_verify_license(
            settings,
            org_name,
            term_months,
            event_id,
            renewal_mode,
            licence_start,
            period_end,
        )
        if license_data is None:
            raise LicenceNotDeliveredError(REASON_LICENCE_GENERATION_FAILED)
        license_key, expires_at = license_data

        if send_key_email and not await _send_license_email(
            settings,
            customer_email,
            license_key,
            expires_at,
            event_id,
            active_now=_email_start_state(billing_period),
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
