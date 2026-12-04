"""Stripe purchase webhook — verify Stripe-Signature and fulfil purchases.

URL: POST /api/v1/webhooks/stripe

Auth: the ``Stripe-Signature`` header (``t=<timestamp>,v1=<signature>``). The
signature is an HMAC-SHA256 hex digest of ``"<timestamp>.<raw_body>"`` using the
webhook secret, with a ±300s replay window. Verification is against the RAW
request body bytes and FAILS CLOSED: any missing/invalid signature returns 400
and never reaches fulfilment.

Events handled (all idempotent, keyed on the Stripe event id):
  * ``invoice.paid`` — the authoritative "money received" signal. This is the
    ONLY event that triggers fulfilment. For a card-paid subscription checkout
    Stripe sends BOTH ``checkout.session.completed`` and ``invoice.paid`` for
    the same purchase, so fulfilling on both would issue two licences/emails.
    ``checkout.session.completed`` is therefore treated purely as an ack
    (returns 200, awaits the corresponding ``invoice.paid``).
  * ``checkout.session.completed`` — acknowledged but NEVER fulfilled; the
    first payment is signalled by the matching ``invoice.paid``.

Delivery contract (FAR-2864)
----------------------------
A 2xx tells Stripe the event is finished, so a paid purchase is answered 2xx
only once its key has been emailed (or the event needs no key). Fulfilment is
awaited by the request:

  * delivered now, or already delivered on an earlier delivery -> 200;
  * generation or email failed -> 503 ``licence_not_delivered``; the event stays
    unclaimed and Stripe's redelivery (up to three days in live mode) retries;
  * still running after :data:`_FULFILMENT_RESPONSE_WAIT_SECONDS`, or another
    delivery holds the event's lease -> 503 ``fulfilment_in_progress``. The
    running attempt is NOT cancelled (cancelling mid-send would leave the
    outcome unknown); it records delivery or reports its own failure, and a
    later redelivery sees which;
  * no customer email on the invoice -> 200, because redelivery cannot add one;
    the operator is told the buyer has no key.

Which invoices buy a term (FAR-2863)
------------------------------------
``billing_reason`` on the invoice decides:

  * ``subscription_cycle`` (renewal) -> a key for exactly the period of the
    invoice's non-proration subscription line, ``renewal_mode`` ``auto``. The
    original ``starts_at`` is still in the subscription metadata and is
    ignored. Invoice-level ``period_start`` / ``period_end`` are NOT the term
    paid for and are never read. No single usable line period -> 422
    ``renewal_period_unusable``;
  * ``subscription_update``, ``subscription_threshold``,
    ``automatic_pending_invoice_item_invoice``, ``upcoming`` -> no key (a
    proration or usage charge is not a new term): 200 plus an operator alert to
    check it;
  * everything else (``subscription_create``, ``manual``, ``quote_accept``, the
    legacy ``subscription``, or no value) -> a first purchase: the chosen-start
    rules below apply and the term is 12 months.

Operator alerts
---------------
Fulfilment is deliberately narrow (one event mints a licence), but the OPERATOR
must see every commercially meaningful event — a card-testing probe once reached
3-D Secure and nobody noticed until it was found by accident. So a fixed set of
event types (:data:`_ALERT_EVENTS`) additionally emails ``ALERT_EMAIL_TO``
through the same SMTP path the readiness/watchdog alerts use. An alert never
changes what an event fulfils or the response.

An ``invoice.paid`` alert is sent according to the outcome. It reads as a sale
only once the key is delivered (or already was). A buyer left without a key, or
an invoice that needs a human check, raises an ``ACTION REQUIRED`` alert. That
one is deduped separately from the sale alert, so redeliveries do not repeat it
and it never suppresses the later sale alert, which says the earlier failure is
resolved. An ``ACTION REQUIRED`` alert that cannot be sent is logged at error
level, and an unsent one stays unclaimed so a redelivery tries it again.

Three rules keep the alerts safe:

  * **An alert failure is not a webhook failure.** Sending an alert can never
    raise, so a broken SMTP server leaves the response as the event's own
    outcome decided it; the failure is logged with the event id and type.
  * **Test-mode events never alert.** A ``livemode`` event is real money; a
    test-mode one is sandbox noise and must never page an operator as though it
    were a sale (see :func:`_is_live_event`).
  * **Stripe retries, so alerts are deduped by event id** on the same Redis
    substrate ``stripe_fulfilment`` uses for idempotency, under its own key
    namespace — no new table (``core.event_dedup`` is the shared helper).

Chosen licence start (FAR-2146)
-------------------------------
A first purchase may state when its licence should begin, as ``starts_at`` in
the checkout/subscription metadata (an ISO 8601 date such as ``2027-03-12``).
UTC is the single calendar (FAR-2876): the accepted window is
``[UTC_today - 1 day, UTC_today + 91 days]`` — a one-day tolerance at each end
so a buyer in any time zone can choose the same dates the checkout offered.
The value is validated HERE, before fulfilment, and an over-eager future start
or an unparseable value is rejected with 422 and a machine-readable ``error``
code (``starts_at_too_far_ahead`` / ``starts_at_malformed``), never silently
clamped. Fulfilment is asked for ``on_past="start_now"``: a chosen start at or
before the payment instant — including an invoice paid days after the chosen
start — is never refused, and the licence (and the email) says it is active
now. The rules are judged at the time the payment event was created, so a
redelivery days later reaches the same verdict as the first attempt. A refused
event is left unclaimed, so the rejection is visible in Stripe's webhook log
rather than becoming a licence that begins on the wrong day.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel

from farna.api.constants import MSG_NOT_FOUND
from farna.core.alert_context import (
    alert_context_html,
    alert_context_text,
    alert_recipients,
    alerting_enabled_for_environment,
    stamp_stdout,
)
from farna.core.audit_coverage import audited_system, bind_audit_org
from farna.core.email_service import EmailSendingError, send_email
from farna.core.event_dedup import LocalClaimRecord, claim_event_id, is_event_claimed
from farna.core.license import DEFAULT_RENEWAL_MODE, RENEWAL_MODE_AUTO
from farna.core.stripe_fulfilment import (
    BillingPeriod,
    FulfilmentInProgressError,
    LicenceNotDeliveredError,
    StartsAtRejectedError,
    fulfil_team_purchase,
    resolve_starts_at,
)
from farna.core.trigger_engine import TimestampExpiredError, verify_timestamp
from farna.db.models.organisation import SYSTEM_ORG_ID
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["stripe-webhook"])

#: Stripe event type names, defined once: each is read by the subject map, the
#: amount/string maps and the dispatch branches, and a typo in one copy would
#: silently stop that event alerting (sonar S1192).
_EVENT_INVOICE_PAID = "invoice.paid"
_EVENT_CHECKOUT_COMPLETED = "checkout.session.completed"
_EVENT_CHECKOUT_EXPIRED = "checkout.session.expired"
_EVENT_PAYMENT_REQUIRES_ACTION = "payment_intent.requires_action"
_EVENT_PAYMENT_FAILED = "payment_intent.payment_failed"
_EVENT_DISPUTE_CREATED = "charge.dispute.created"
_EVENT_CHARGE_REFUNDED = "charge.refunded"
_EVENT_EARLY_FRAUD_WARNING = "radar.early_fraud_warning.created"

# The ONLY event that triggers fulfilment. Stripe sends BOTH
# ``checkout.session.completed`` and ``invoice.paid`` for a single card-paid
# subscription checkout (distinct event ids), so fulfilling on both would
# double-issue licences. ``invoice.paid`` is the authoritative "money received"
# signal; ``checkout.session.completed`` is ack-only (see the route handler).
_FULFILMENT_EVENTS = frozenset({_EVENT_INVOICE_PAID})

#: The ``Invoice.billing_reason`` of a renewal.
_BILLING_REASON_RENEWAL = "subscription_cycle"

#: Reasons for a paid invoice that buys no new term (see the module docstring).
#: Anything not listed here or above is treated as a first purchase.
_BILLING_REASONS_WITHOUT_NEW_TERM = frozenset({"subscription_update", "subscription_threshold", "automatic_pending_invoice_item_invoice", "upcoming"})

#: The longest billed period a renewal key is minted for: the product is sold
#: annually, so anything longer means the line was misread or mispriced.
_MAX_RENEWAL_PERIOD = timedelta(days=400)

#: How long the response waits for fulfilment before answering 503 and leaving
#: the attempt running. Kept short so Stripe does not time the delivery out.
_FULFILMENT_RESPONSE_WAIT_SECONDS = 10.0

#: Machine-readable ``error`` codes of the webhook's non-2xx fulfilment answers.
_ERROR_NOT_DELIVERED = "licence_not_delivered"
_ERROR_IN_PROGRESS = "fulfilment_in_progress"
_ERROR_RENEWAL_PERIOD = "renewal_period_unusable"

#: Strong references to running attempts: one can outlive its request.
_fulfilment_attempts: set[asyncio.Task[None]] = set()

#: Every event type that additionally emails the operator, mapped to the human
#: framing used as the subject line's tail. ``invoice.paid`` reads as a SALE,
#: never as an incident. Deliberately generous — volume is not the concern, a
#: silently missed card-testing probe or dispute is. NOT a fulfilment list: only
#: ``invoice.paid`` mints a licence, so every alert here is additive.
_ALERT_SUBJECT_KIND = {
    _EVENT_INVOICE_PAID: "New sale",
    _EVENT_CHECKOUT_COMPLETED: "Checkout completed",
    _EVENT_CHECKOUT_EXPIRED: "Checkout expired",
    _EVENT_PAYMENT_REQUIRES_ACTION: "Payment requires action",
    _EVENT_PAYMENT_FAILED: "Payment failed",
    _EVENT_DISPUTE_CREATED: "Dispute opened",
    _EVENT_CHARGE_REFUNDED: "Refund issued",
    _EVENT_EARLY_FRAUD_WARNING: "Early fraud warning",
}

#: The alertable types. Derived from the subject map so the two can never drift
#: (a type added to one is a type in both).
_ALERT_EVENTS = frozenset(_ALERT_SUBJECT_KIND)

#: The subject framing of an ``ACTION REQUIRED`` alert. All of them concern a
#: paid invoice with no delivered key, which must never be titled as a sale.
_ACTION_REQUIRED_KIND = "Invoice paid, no licence delivered"

#: Where each alertable object carries the money. Stripe names the same amount
#: differently per object (``amount_paid`` on an Invoice, ``amount_total`` on a
#: Checkout Session, ``amount`` elsewhere); anything unlisted uses ``amount``.
#: A ``radar.early_fraud_warning.created`` object carries no amount of its own.
_AMOUNT_FIELD_BY_TYPE = {
    _EVENT_INVOICE_PAID: "amount_paid",
    _EVENT_CHECKOUT_COMPLETED: "amount_total",
    _EVENT_CHECKOUT_EXPIRED: "amount_total",
}

#: Plain string fields worth quoting per type, in display order.
_STRING_DETAIL_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    _EVENT_CHECKOUT_COMPLETED: (("Payment status", "payment_status"), ("Checkout mode", "mode")),
    _EVENT_CHECKOUT_EXPIRED: (("Payment status", "payment_status"), ("Checkout mode", "mode")),
    _EVENT_PAYMENT_REQUIRES_ACTION: (("Status", "status"),),
    _EVENT_PAYMENT_FAILED: (("Status", "status"),),
    _EVENT_DISPUTE_CREATED: (("Dispute reason", "reason"), ("Dispute status", "status")),
    _EVENT_EARLY_FRAUD_WARNING: (("Fraud type", "fraud_type"),),
}

#: Metadata keys whose NAME looks credential-shaped are never rendered: the
#: alert body is an email, and one careless ``api_key`` metadata entry must not
#: ride along into an inbox.
_SENSITIVE_METADATA_MARKERS = ("key", "secret", "token", "password", "card", "cvc")

#: Most metadata pairs the alert body will carry, and the longest value kept.
#: Bounded so a pathological metadata blob cannot bloat the email.
_METADATA_PAIR_LIMIT = 10
_METADATA_VALUE_LIMIT = 200

#: Alert dedup window. Mirrors ``stripe_fulfilment``'s idempotency TTL — far
#: past Stripe's retry window, so a redelivered event never re-emails.
_ALERT_CLAIM_TTL_SECONDS = 90 * 24 * 3600

#: Redis key namespace for alert dedup, distinct from fulfilment's, plus the
#: log namespace the shared dedup helper reports failures under.
_ALERT_KEY_PREFIX = "stripe:alerted:"
_ALERT_DEDUP_LOG_NAMESPACE = "stripe.alert"

#: Process-local fallback when Redis is unavailable (single process only, the
#: same limitation ``stripe_fulfilment`` documents for its own fallback).
_alerted_event_ids = LocalClaimRecord()

#: The inline error-path alert is bounded so a slow/retrying SMTP server cannot
#: hold the 422 open. The normal alert runs as a background task instead; this
#: bound is only for the refused-``starts_at`` path, which drops its queued
#: task and must still alert. A timed-out send is logged and abandoned —
#: Stripe's retry re-runs the whole path.
_INLINE_ALERT_TIMEOUT_SECONDS = 5.0

_DASHBOARD_BASE = "https://dashboard.stripe.com"


class StripeWebhookResponse(BaseModel):
    received: bool
    event_id: str


def verify_stripe_signature(
    secret: str,
    signature_header: str | None,
    payload: bytes,
) -> bool:
    """Verify a ``Stripe-Signature`` header against the raw request body.

    Header format: ``t=<unix_ts>,v1=<hex_hmac_sha256>`` where the HMAC input is
    ``"<unix_ts>.<raw_body>"`` keyed with *secret*. Returns True only when the
    signature matches (constant-time) AND the timestamp is within the ±300s
    replay window (replay protection). Fails closed on any malformed input.
    """
    if not secret or not signature_header:
        return False
    parts: dict[str, str] = {}
    for item in signature_header.split(","):
        key, _, value = item.partition("=")
        if key and value:
            parts[key] = value
    timestamp = parts.get("t")
    signature = parts.get("v1")
    if not timestamp or not signature:
        return False
    # Reuse the shared ±300s replay-window check from core/trigger_engine rather
    # than re-implementing timestamp tolerance inline (see review feedback).
    try:
        verify_timestamp(timestamp)
    except TimestampExpiredError:
        return False
    signed_payload = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    # Compare as UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on str
    # operands containing non-ASCII characters. ``signature`` is
    # attacker-controlled and arrives latin-1-decoded from the header, so a high
    # byte must fail closed with False instead of escaping as an uncaught 500.
    return hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8"))


def _event_object(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    return obj if isinstance(obj, dict) else {}


def _renewal_mode_for(event: dict[str, Any]) -> str:
    """Return the ``renewal_mode`` the purchase's licence must carry (FAR-2136).

    Stripe's Invoice object already answers this in the event: an invoice
    raised by a subscription names it (see :func:`_subscription_id`) and a
    one-off invoice does not. That is the whole signal — no Stripe API call and
    no seller-side record of what a customer bought.

    Staleness is accepted deliberately, not engineered around: a subscription
    cancelled AFTER this purchase leaves the minted key claiming ``"auto"``,
    and a self-hosted instance has no phone-home to learn otherwise. The
    consequence is mild and already covered — the customer does not renew, the
    licence lapses into the delivery grace window, and the grace dialog offers
    BOTH the renew path and the buy-a-new-licence path. Tracking cancellation
    would add seller-side state (and a callback the instance cannot receive)
    for a case that flow already handles.
    """
    return RENEWAL_MODE_AUTO if _subscription_id(_event_object(event)) else DEFAULT_RENEWAL_MODE


def _subscription_id(obj: dict[str, Any]) -> str | None:
    """The subscription *obj* names, or ``None``.

    Stripe API 2025-03-31.basil replaced ``Invoice.subscription`` with
    ``parent.subscription_details.subscription``, which counts only when
    ``parent.type`` is ``subscription_details``. Earlier API versions, and
    objects such as a Checkout Session, carry the top-level ``subscription``.
    Either may be an id or an expanded object.
    """
    top_level = _related_id(obj, "subscription")
    if top_level:
        return top_level
    parent = obj.get("parent")
    if not isinstance(parent, dict) or parent.get("type") != "subscription_details":
        return None
    details = parent.get("subscription_details")
    return _related_id(details, "subscription") if isinstance(details, dict) else None


def _metadata_sources(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Every place Stripe can carry our metadata for an event's object.

    Which object holds it depends on how the purchase was created, so all three
    shapes are returned, in precedence order:

    1. the object's own ``metadata``;
    2. ``subscription_details.metadata`` (the subscription's metadata, copied
       onto the invoice);
    3. ``parent.subscription_details.metadata`` (the newer Invoice API shape).

    ONE definition, shared by the licence-start read (FAR-2146) and the operator
    alert body, so the two can never disagree about where ``starts_at`` lives.
    """
    candidates: list[Any] = [obj.get("metadata")]
    subscription_details = obj.get("subscription_details")
    if isinstance(subscription_details, dict):
        candidates.append(subscription_details.get("metadata"))
    parent = obj.get("parent")
    if isinstance(parent, dict):
        parent_subscription_details = parent.get("subscription_details")
        if isinstance(parent_subscription_details, dict):
            candidates.append(parent_subscription_details.get("metadata"))
    return [candidate for candidate in candidates if isinstance(candidate, dict)]


def _extract_starts_at(event: dict[str, Any]) -> str | None:
    """Read the chosen licence start from the event's metadata (FAR-2146).

    Returns the first non-blank ``starts_at`` string from any
    :func:`_metadata_sources` location, or ``None`` when no object states one —
    which mints from now, exactly as before FAR-2146.
    """
    for metadata in _metadata_sources(_event_object(event)):
        raw = metadata.get("starts_at")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _purchased_at(event: dict[str, Any]) -> datetime | None:
    """When the payment event was created (never later than now), or ``None``."""
    created = event.get("created")
    if not isinstance(created, int) or isinstance(created, bool) or created <= 0:
        return None
    now = datetime.now(UTC)
    return datetime.fromtimestamp(min(created, int(now.timestamp())), UTC)


def _is_term_line(line: dict[str, Any]) -> bool:
    """Is this invoice line the subscription's own charge for a period?

    Stripe API 2025-03-31.basil and later describe that in ``line.parent``;
    earlier versions used top-level ``type`` / ``proration``. Prorations and
    one-off invoice items are not a term, and an absent ``proration`` flag is
    not assumed to be false.
    """
    parent = line.get("parent")
    if isinstance(parent, dict):
        if parent.get("type") != "subscription_item_details":
            return False
        details = parent.get("subscription_item_details")
        return isinstance(details, dict) and details.get("proration") is False
    return line.get("type") == "subscription" and line.get("proration") is False


def _line_period(line: dict[str, Any]) -> BillingPeriod | None:
    """A line's ``period`` as a plausible billed period, or ``None``."""
    period = line.get("period")
    if not isinstance(period, dict):
        return None
    start = _int_field(period, "start")
    end = _int_field(period, "end")
    if start is None or end is None or start <= 0 or not 0 < end - start <= _MAX_RENEWAL_PERIOD.total_seconds():
        return None
    try:
        return BillingPeriod(start=datetime.fromtimestamp(start, UTC), end=datetime.fromtimestamp(end, UTC))
    except (OverflowError, OSError, ValueError):
        return None


def _renewal_period(obj: dict[str, Any]) -> BillingPeriod | None:
    """The period a renewal invoice charged for, or ``None`` if it cannot be told.

    Read from the subscription line items, which Stripe writes: invoice-level
    ``period_start`` / ``period_end`` bound when items could be added to the
    invoice (on a renewal, the cycle just ended). Metadata is never consulted.
    Missing, malformed or disagreeing line periods all return ``None``; the
    event only carries the first page of lines, so a term line beyond it also
    reads as missing.
    """
    lines = obj.get("lines")
    data = lines.get("data") if isinstance(lines, dict) else None
    if not isinstance(data, list):
        return None
    periods = {_line_period(line) for line in data if isinstance(line, dict) and _is_term_line(line)}
    return periods.pop() if len(periods) == 1 else None


def _extract_customer(event: dict[str, Any]) -> tuple[str | None, str]:
    """Extract ``(customer_email, org_name)`` from a checkout session or invoice event."""
    obj = _event_object(event)
    email: str | None = obj.get("customer_email") or None
    if not email:
        customer_details = obj.get("customer_details")
        if isinstance(customer_details, dict):
            email = customer_details.get("email") or None

    name: str | None = None
    customer_details = obj.get("customer_details")
    if isinstance(customer_details, dict):
        name = customer_details.get("name") or None
    if not name:
        name = obj.get("customer_name") or None

    # Prefer a stable org identifier. The Stripe customer id never changes for a
    # given buyer, whereas a display name or email can vary between purchases —
    # build_team_payload derives org_id from org_name, so an unstable name
    # would fragment a customer into multiple orgs across purchases.
    customer_id = obj.get("customer")
    if name:
        org_name = name
    elif isinstance(customer_id, str) and customer_id:
        org_name = f"Customer {customer_id}"
    elif email:
        org_name = f"Customer {email}"
    else:
        org_name = "Modulo Team License customer"
    return email, org_name


# ---------------------------------------------------------------------------
# Operator alerts
#
# One email per commercially meaningful Stripe event (see _ALERT_EVENTS). The
# rendering helpers below read ONLY fields Stripe already hands us — never a
# card number, CVC or expanded payment-method object — and everything is
# HTML-escaped because the values are third-party data rendered into an email.
# ---------------------------------------------------------------------------


def _is_live_event(event: dict[str, Any], settings: Settings) -> bool:
    """Is this event about REAL money?

    Stripe stamps ``livemode`` on every event and that flag is authoritative
    when present: ``True`` is a live charge, ``False`` is test mode. When the
    flag is missing or not a bool the ACCOUNT mode decides — the configured
    secret key's ``sk_live_`` prefix, which is how this instance identifies
    itself to Stripe.

    The fallback is deliberately asymmetric. An absent flag on a live-keyed
    instance alerts, because hiding a real charge is far worse than one extra
    email; an absent flag on a test-keyed instance stays quiet, because a
    sandbox must never page an operator as though money moved.
    """
    livemode = event.get("livemode")
    if isinstance(livemode, bool):
        return livemode
    return settings.stripe_secret_key.startswith("sk_live_")


def _alert_customer_email(obj: dict[str, Any]) -> str | None:
    """The buyer's email, from wherever this event's object carries it.

    Depends on the object: an Invoice has ``customer_email``, a Checkout
    Session ``customer_details.email``, a PaymentIntent ``receipt_email`` and a
    Charge ``billing_details.email``.
    """
    candidates: list[Any] = [obj.get("customer_email"), obj.get("receipt_email")]
    for holder_field in ("customer_details", "billing_details"):
        holder = obj.get(holder_field)
        if isinstance(holder, dict):
            candidates.append(holder.get("email"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


#: Stripe's currencies whose minor unit is NOT 1/100. Everything else uses the
#: default exponent of 2. Sourced from Stripe's currency documentation; a
#: currency added there later falls back to 2, which is the only safe default.
_ZERO_DECIMAL_CURRENCIES = frozenset(
    {
        "bif",
        "clp",
        "djf",
        "gnf",
        "jpy",
        "kmf",
        "krw",
        "mga",
        "pyg",
        "rwf",
        "ugx",
        "vnd",
        "vuv",
        "xaf",
        "xof",
        "xpf",
    }
)
_THREE_DECIMAL_CURRENCIES = frozenset({"bhd", "iqd", "jod", "kwd", "lyd", "omr", "tnd"})


def _currency_exponent(code: str) -> int:
    """How many decimal places *code*'s minor unit has (JPY 0, KWD 3, else 2)."""
    if code in _ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in _THREE_DECIMAL_CURRENCIES:
        return 3
    return 2


def _format_money(amount: int, currency: str | None) -> str:
    """``4900``/``gbp`` -> ``"49.00 GBP (4,900 minor units)"``.

    Both numbers are shown on purpose: the major-unit figure is what an
    operator reads, and the minor-unit figure is exactly what Stripe sent. The
    major figure honours the currency's exponent — dividing everything by 100
    would report 4900 JPY as ``49.00 JPY`` and 4900 KWD as ``49.00 KWD`` — so a
    zero- or three-decimal currency is never misreported.
    """
    code = (currency or "").strip().upper() or "unknown currency"
    exponent = _currency_exponent(code.casefold())
    major = amount / (10**exponent)
    return f"{major:,.{exponent}f} {code} ({amount:,} minor units)"


def _int_field(obj: dict[str, Any], field: str) -> int | None:
    value = obj.get(field)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _primary_amount(event_type: str, obj: dict[str, Any]) -> tuple[int, str | None] | None:
    """The amount this event is about: (minor units, currency), or None."""
    field = _AMOUNT_FIELD_BY_TYPE.get(event_type, "amount")
    amount = _int_field(obj, field)
    if amount is None:
        return None
    currency = obj.get("currency")
    return amount, currency if isinstance(currency, str) else None


def _metadata_entries(metadata: dict[str, Any], seen: set[str]) -> Iterator[tuple[str, str]]:
    """Renderable ``(label, value)`` entries from one metadata dict.

    Marks every key it inspects in *seen*, so a key repeated on a later object
    is skipped (the first location wins, matching ``_extract_starts_at``'s
    precedence). Non-string/blank entries and credential-shaped KEYS are
    dropped: the alert body leaves the process as mail, so one careless
    ``api_key`` entry must not ride along.
    """
    for key, value in metadata.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            continue
        if key in seen:
            continue
        seen.add(key)
        if any(marker in key.lower() for marker in _SENSITIVE_METADATA_MARKERS):
            continue
        yield f"Metadata {key}", value[:_METADATA_VALUE_LIMIT]


def _metadata_pairs(obj: dict[str, Any]) -> list[tuple[str, str]]:
    """The metadata we set on the purchase (``starts_at`` and friends).

    Bounded (``_METADATA_PAIR_LIMIT`` keys) so a pathological metadata blob
    cannot bloat the email. See :func:`_metadata_entries` for the per-key rules.
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for metadata in _metadata_sources(obj):
        for entry in _metadata_entries(metadata, seen):
            pairs.append(entry)
            if len(pairs) >= _METADATA_PAIR_LIMIT:
                return pairs
    return pairs


def _failure_summary(obj: dict[str, Any]) -> str | None:
    """The decline reason on a failed PaymentIntent — never card data.

    ``last_payment_error`` carries ``type`` / ``code`` / ``decline_code`` /
    ``message`` and, in some shapes, an expanded payment method. Only the four
    failure fields are read; nothing card-shaped is ever copied.
    """
    error = obj.get("last_payment_error")
    if not isinstance(error, dict):
        return None
    parts = [f"{field}={value}" for field in ("type", "code", "decline_code", "message") if isinstance(value := error.get(field), str) and value]
    return ", ".join(parts) or None


def _next_action_summary(obj: dict[str, Any]) -> str | None:
    """The action the payer must take (``use_stripe_sdk`` for 3-D Secure)."""
    action = obj.get("next_action")
    if not isinstance(action, dict):
        return None
    action_type = action.get("type")
    return action_type if isinstance(action_type, str) and action_type else None


def _related_id(obj: dict[str, Any], field: str) -> str | None:
    """A related object's id, whether Stripe sent an id or an expanded object."""
    value = obj.get(field)
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        nested = value.get("id")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _dashboard_url(event_type: str, obj: dict[str, Any]) -> str | None:
    """The Stripe dashboard page for the event's object, when it has one.

    Alerts are only ever sent for LIVE events (:func:`_is_live_event`), so the
    live dashboard is the right destination and no ``/test`` prefix applies. A
    Checkout Session has no dashboard page of its own, so its PaymentIntent is
    linked instead; an Early Fraud Warning links the payment it concerns.
    """
    object_id = obj.get("id")
    if not isinstance(object_id, str) or not object_id:
        return None
    if event_type == _EVENT_INVOICE_PAID:
        return f"{_DASHBOARD_BASE}/invoices/{object_id}"
    if event_type.startswith("checkout.session."):
        payment_intent = _related_id(obj, "payment_intent")
        return f"{_DASHBOARD_BASE}/payments/{payment_intent}" if payment_intent else None
    if event_type == _EVENT_DISPUTE_CREATED:
        return f"{_DASHBOARD_BASE}/disputes/{object_id}"
    if event_type == _EVENT_EARLY_FRAUD_WARNING:
        related = _related_id(obj, "payment_intent") or _related_id(obj, "charge")
        return f"{_DASHBOARD_BASE}/payments/{related}" if related else None
    if event_type == _EVENT_CHARGE_REFUNDED:
        # A charge id resolves on the payments page, but the PaymentIntent is
        # the unambiguous link when the event carries one.
        related = _related_id(obj, "payment_intent") or object_id
        return f"{_DASHBOARD_BASE}/payments/{related}"
    return f"{_DASHBOARD_BASE}/payments/{object_id}"


def _amount_detail_lines(event_type: str, obj: dict[str, Any]) -> list[tuple[str, str]]:
    """The money an event is about: the primary amount plus, on a refund, the refunded amount."""
    details: list[tuple[str, str]] = []
    amount = _primary_amount(event_type, obj)
    if amount is not None:
        details.append(("Amount", _format_money(*amount)))
    if event_type == _EVENT_CHARGE_REFUNDED:
        refunded = _int_field(obj, "amount_refunded")
        if refunded is not None:
            currency = obj.get("currency")
            details.append(("Refunded", _format_money(refunded, currency if isinstance(currency, str) else None)))
    return details


def _identity_detail_lines(obj: dict[str, Any]) -> list[tuple[str, str]]:
    """Who paid and which objects the event names (buyer email plus every id)."""
    details: list[tuple[str, str]] = []
    email = _alert_customer_email(obj)
    if email:
        details.append(("Customer", email))
    object_id = obj.get("id")
    if isinstance(object_id, str) and object_id:
        details.append(("Object", object_id))
    for label, related in (
        ("Payment intent", _related_id(obj, "payment_intent")),
        ("Charge", _related_id(obj, "charge")),
        ("Subscription", _subscription_id(obj)),
    ):
        if related:
            details.append((label, related))
    return details


def _status_detail_lines(event_type: str, obj: dict[str, Any]) -> list[tuple[str, str]]:
    """The per-type status fields, decline reason and payer next action."""
    details: list[tuple[str, str]] = []
    for label, field in _STRING_DETAIL_FIELDS.get(event_type, ()):
        value = obj.get(field)
        if isinstance(value, str) and value:
            details.append((label, value))
    failure = _failure_summary(obj)
    if failure:
        details.append(("Failure detail", failure))
    next_action = _next_action_summary(obj)
    if next_action:
        details.append(("Next action", next_action))
    return details


def _alert_detail_lines(event: dict[str, Any]) -> list[tuple[str, str]]:
    """The commercially useful facts of *event*, as (label, value) pairs."""
    event_type = event["type"]
    obj = _event_object(event)
    details: list[tuple[str, str]] = [("Event", f"{event.get('id')} ({event_type})")]
    details.extend(_amount_detail_lines(event_type, obj))
    details.extend(_identity_detail_lines(obj))
    details.extend(_status_detail_lines(event_type, obj))
    details.extend(_metadata_pairs(obj))
    return details


def _render_event_alert(
    settings: Settings,
    event: dict[str, Any],
    note: str | None = None,
    *,
    action_required: bool = False,
) -> tuple[str, str, str]:
    """Render one event's ``(subject, body_html, body_text)``.

    ``note`` carries something the event itself cannot say, such as that a paid
    invoice's licence was not delivered. ``action_required`` flags the subject,
    so an operator never reads a blocked purchase as a completed sale.
    """
    event_type = event["type"]
    kind = _ACTION_REQUIRED_KIND if action_required else _ALERT_SUBJECT_KIND[event_type]
    details = _alert_detail_lines(event)
    if note:
        details.append(("Note", note))
    values = dict(details)

    subject_prefix = "[Farna Control Billing] ACTION REQUIRED" if action_required else "[Farna Control Billing]"
    subject_parts = [f"{subject_prefix} {kind}"]
    if "Amount" in values:
        # The readable figure only — the minor-unit form belongs in the body.
        subject_parts.append(values["Amount"].split(" (")[0])
    if "Customer" in values:
        subject_parts.append(values["Customer"])
    subject = " — ".join(subject_parts)

    link = _dashboard_url(event_type, _event_object(event))
    text_lines = [f"{label}: {value}" for label, value in details]
    if link:
        text_lines.append(f"Dashboard: {link}")
    body_text = "\n".join([f"Farna Control billing: {kind}", "", *text_lines, "", alert_context_text(settings)])

    rows = "".join(f"<tr><th align='left'>{html.escape(label)}</th><td>{html.escape(value)}</td></tr>" for label, value in details)
    if link:
        escaped_link = html.escape(link, quote=True)
        rows += f"<tr><th align='left'>Dashboard</th><td><a href='{escaped_link}'>{escaped_link}</a></td></tr>"
    body_html = f"<html><body><h2>Farna Control billing: {html.escape(kind)}</h2><table cellpadding='4'>{rows}</table>{alert_context_html(settings)}</body></html>"
    return subject, body_html, body_text


def _action_alert_id(event_id: str) -> str:
    """The dedup id of an event's ``ACTION REQUIRED`` alert."""
    return f"{event_id}:action_required"


async def _is_alert_claimed(settings: Settings, alert_id: str) -> bool:
    return await is_event_claimed(
        settings,
        alert_id,
        key_prefix=_ALERT_KEY_PREFIX,
        fallback=_alerted_event_ids,
        log_namespace=_ALERT_DEDUP_LOG_NAMESPACE,
    )


async def _deliver_event_alert(
    settings: Settings,
    event: dict[str, Any],
    note: str | None = None,
    *,
    action_required: bool = False,
) -> bool:
    """Send one operator alert, or explain in the log why none was sent.

    Returns True when the operator has this alert (sent now or earlier).
    """
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    alert_id = _action_alert_id(event_id) if action_required else event_id

    if not alerting_enabled_for_environment(settings):
        _log.info(
            "stripe.alert.skipped_environment event_id=%s event=%s environment=%s",
            event_id,
            event_type,
            settings.environment,
        )
        return False
    recipients = alert_recipients(settings)
    if not (settings.smtp_host and recipients):
        _log.info("stripe.alert.skipped_unconfigured event_id=%s event=%s", event_id, event_type)
        return False
    if not _is_live_event(event, settings):
        _log.info("stripe.alert.skipped_test_mode event_id=%s event=%s livemode=%r", event_id, event_type, event.get("livemode"))
        return False
    if await _is_alert_claimed(settings, alert_id):
        _log.info("stripe.alert.duplicate event_id=%s event=%s", event_id, event_type)
        return True

    subject, body_html, body_text = _render_event_alert(settings, event, note, action_required=action_required)
    try:
        delivered = await asyncio.to_thread(send_email, settings, recipients, subject, body_html, body_text)
    except EmailSendingError:
        _log.exception("stripe.alert.send_failed event_id=%s event=%s", event_id, event_type)
        return False
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("stripe.alert.send_failed_unexpected event_id=%s event=%s", event_id, event_type)
        return False
    if not delivered:
        _log.error("stripe.alert.send_failed event_id=%s event=%s — email service declined the send", event_id, event_type)
        return False

    await claim_event_id(
        settings,
        alert_id,
        key_prefix=_ALERT_KEY_PREFIX,
        ttl_seconds=_ALERT_CLAIM_TTL_SECONDS,
        fallback=_alerted_event_ids,
        log_namespace=_ALERT_DEDUP_LOG_NAMESPACE,
    )
    # fly logs renders JSON logs unreliably, so an alert also gets a plain
    # stdout stamp — best effort, and it never carries ALERT_CONTEXT.
    stamp_stdout(
        f"[stripe-alert] {_ALERT_SUBJECT_KIND.get(event_type, event_type)} sent | event_id={event_id} type={event_type}",
        logger=_log,
        log_event="stripe.alert.stamp_print_failed",
    )
    return True


async def _send_event_alert(
    settings: Settings,
    event: dict[str, Any],
    note: str | None = None,
    *,
    action_required: bool = False,
) -> None:
    """Email the operator about one Stripe event. NEVER raises.

    A slow or broken SMTP server must not change what the webhook answers. Every
    failure is logged with the event id and type so the miss is visible, and an
    ``ACTION REQUIRED`` alert that did not reach the operator is logged at error
    level with its note.
    """
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    delivered = False
    try:
        delivered = await _deliver_event_alert(settings, event, note, action_required=action_required)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("stripe.alert.failed event_id=%s event=%s", event_id, event_type)
    if action_required and not delivered:
        _log.error(
            "stripe.alert.action_required_not_sent event_id=%s event=%s note=%s",
            event_id,
            event_type,
            note,
        )


async def _send_sale_alert(settings: Settings, event: dict[str, Any]) -> None:
    """The alert for a delivered purchase, closing any earlier failure warning."""
    note = None
    try:
        if await _is_alert_claimed(settings, _action_alert_id(str(event.get("id") or ""))):
            note = "Resolved: an earlier attempt failed, and the licence key has now been delivered."
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("stripe.alert.failed event_id=%s", event.get("id"))
    await _send_event_alert(settings, event, note)


async def _send_event_alert_bounded(settings: Settings, event: dict[str, Any], note: str) -> None:
    """Deliver an ``ACTION REQUIRED`` alert without holding the response open.

    A non-2xx response drops queued background tasks, so a refusal's alert has
    to run inline. It is BOUNDED: the response waits at most
    ``_INLINE_ALERT_TIMEOUT_SECONDS``, and a slow or retrying SMTP server is
    logged and abandoned (Stripe's redelivery runs the whole path again).
    """
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    try:
        await asyncio.wait_for(
            _send_event_alert(settings, event, note, action_required=True),
            timeout=_INLINE_ALERT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        _log.error(
            "stripe.alert.inline_timeout event_id=%s event=%s timeout=%ss note=%s",
            event_id,
            event_type,
            _INLINE_ALERT_TIMEOUT_SECONDS,
            note,
        )


async def _refuse_paid_invoice(settings: Settings, event: dict[str, Any], reason: str, detail: str) -> HTTPException:
    """Alert that a paid invoice was refused a licence; returns the 422 to raise."""
    await _send_event_alert_bounded(
        settings,
        event,
        f"The licence was NOT issued and the buyer has NO new key: the invoice was paid but was rejected ({reason}). Redelivery cannot change the invoice, so the customer must be fulfilled manually.",
    )
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"error": reason, "detail": detail},
    )


async def _fulfil_and_report(settings: Settings, event: dict[str, Any], fulfilment: dict[str, Any]) -> None:
    """One fulfilment attempt, which tells the operator if it fails.

    The report lives in the attempt, not in the request, so a failure that
    arrives after the response stopped waiting is still reported.
    """
    try:
        await fulfil_team_purchase(settings, **fulfilment)
    except (FulfilmentInProgressError, asyncio.CancelledError):
        raise
    except Exception as exc:
        reason = exc.reason if isinstance(exc, LicenceNotDeliveredError | StartsAtRejectedError) else "unexpected_error"
        _log.exception("stripe.webhook.licence_not_delivered event_id=%s reason=%s", event.get("id"), reason)
        await _send_event_alert(
            settings,
            event,
            f"The licence was NOT delivered: the buyer has NO key yet ({reason}). Stripe redelivers the event (for up to three days in live mode) and each redelivery tries again. This warning is not repeated; a later New sale alert confirms delivery. If none arrives, fulfil the customer manually.",
            action_required=True,
        )
        raise


def _forget_attempt(task: asyncio.Task[None]) -> None:
    _fulfilment_attempts.discard(task)
    if not task.cancelled():
        # Already logged by the attempt; retrieving it stops asyncio reporting
        # it again when nobody was left waiting.
        task.exception()


def _retry_later(error: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"error": error, "detail": detail},
    )


async def _await_fulfilment(settings: Settings, event: dict[str, Any], fulfilment: dict[str, Any]) -> None:
    """Return once the key is delivered; otherwise raise the 503 Stripe retries."""
    task = asyncio.create_task(_fulfil_and_report(settings, event, fulfilment))
    _fulfilment_attempts.add(task)
    task.add_done_callback(_forget_attempt)
    # ``wait`` (not ``wait_for``): giving up on the response must not cancel a
    # send that may already be on the wire.
    done, _ = await asyncio.wait({task}, timeout=_FULFILMENT_RESPONSE_WAIT_SECONDS)
    if not done:
        _log.warning("stripe.webhook.fulfilment_still_running event_id=%s", event["id"])
        raise _retry_later(_ERROR_IN_PROGRESS, "Fulfilment is still running; redeliver the event later.")
    try:
        task.result()
    except FulfilmentInProgressError as exc:
        raise _retry_later(_ERROR_IN_PROGRESS, "Another delivery of this event is being fulfilled.") from exc
    except Exception as exc:
        raise _retry_later(_ERROR_NOT_DELIVERED, "The licence key was not delivered; redeliver the event later.") from exc


async def _dispatch_fulfilment(background_tasks: BackgroundTasks, settings: Settings, event: dict[str, Any]) -> None:
    """Fulfil a paid ``invoice.paid`` event, raising unless Stripe may stop."""
    event_type = event["type"]
    obj = _event_object(event)
    billing_reason = obj.get("billing_reason")
    if not isinstance(billing_reason, str):
        billing_reason = None
    if billing_reason in _BILLING_REASONS_WITHOUT_NEW_TERM:
        _log.warning("stripe.webhook.no_new_term event_id=%s billing_reason=%s", event["id"], billing_reason)
        background_tasks.add_task(
            _send_event_alert,
            settings,
            event,
            f"No licence was issued: a {billing_reason} invoice is not treated as buying a new term. Check it, and issue a key manually if the customer is owed one.",
            action_required=True,
        )
        return
    customer_email, org_name = _extract_customer(event)
    if not customer_email:
        _log.error(
            "stripe.webhook.no_customer_email event=%s event_id=%s — paid invoice, no licence delivered",
            event_type,
            event["id"],
        )
        background_tasks.add_task(
            _send_event_alert,
            settings,
            event,
            "The licence was NOT delivered: the buyer has NO key, because the paid invoice has no customer email. This is not retried; the customer must be fulfilled manually.",
            action_required=True,
        )
        return

    fulfilment: dict[str, Any] = {"event_id": event["id"], "customer_email": customer_email, "org_name": org_name}
    if billing_reason == _BILLING_REASON_RENEWAL:
        period = _renewal_period(obj)
        if period is None:
            _log.error("stripe.webhook.renewal_period_unusable event_id=%s", event["id"])
            raise await _refuse_paid_invoice(
                settings,
                event,
                _ERROR_RENEWAL_PERIOD,
                "The renewal invoice carries no single usable subscription line period, so no licence was issued.",
            )
        fulfilment.update(renewal_mode=RENEWAL_MODE_AUTO, billing_period=period)
    else:
        starts_at = _extract_starts_at(event)
        purchased_at = _purchased_at(event)
        # Validate the customer-chosen start AT THE BOUNDARY (FAR-2146), so an
        # out-of-window or malformed date is reported to the caller. A past
        # start is NOT a rejection under FAR-2876: on_past="start_now" resolves
        # it to the payment instant (a late payment still gets a key), and only
        # the forward horizon above can refuse a well-formed date.
        try:
            resolve_starts_at(starts_at, now=purchased_at, on_past="start_now")
        except StartsAtRejectedError as exc:
            _log.exception(
                "stripe.webhook.starts_at_rejected event=%s event_id=%s reason=%s value=%r detail=%s",
                event_type,
                event["id"],
                exc.reason,
                exc.value,
                exc.detail,
            )
            raise await _refuse_paid_invoice(settings, event, exc.reason, exc.detail) from exc
        fulfilment.update(
            renewal_mode=_renewal_mode_for(event),
            starts_at=starts_at,
            purchased_at=purchased_at,
            on_past="start_now",
        )

    _log.info(
        "stripe.webhook.fulfilling event=%s event_id=%s billing_reason=%s renewal_mode=%s",
        event_type,
        event["id"],
        billing_reason,
        fulfilment["renewal_mode"],
    )
    await _await_fulfilment(settings, event, fulfilment)
    background_tasks.add_task(_send_sale_alert, settings, event)


# FAR-1516: signature-verified ingress with no tenant at the request boundary
# (the org is resolved later, inside the fulfilment background task), so the
# receipt is recorded with a SYSTEM actor under the system sentinel org. The org
# is published only AFTER the signature verifies — an event must never claim
# signature_verified for a request that failed verification.
@router.post(
    "/stripe",
    dependencies=[
        Depends(
            audited_system(
                "stripe_webhook_received",
                "stripe_event",
                actor_source="signature_verified",
            )
        )
    ],
)
async def stripe_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
) -> StripeWebhookResponse:
    if not settings.stripe_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_NOT_FOUND)

    raw_body = await request.body()
    signature_header = request.headers.get("Stripe-Signature")
    if not signature_header:
        _log.warning("stripe.webhook.invalid_signature")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature")
    if not verify_stripe_signature(settings.stripe_webhook_secret, signature_header, raw_body):
        _log.warning("stripe.webhook.invalid_signature")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature")
    bind_audit_org(request, SYSTEM_ORG_ID)

    try:
        event = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload",
        ) from exc
    if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not isinstance(event.get("type"), str):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid event payload")

    event_type = event["type"]
    if event_type in _ALERT_EVENTS and event_type not in _FULFILMENT_EVENTS:
        # A fulfilment event's alert depends on its outcome, so
        # _dispatch_fulfilment sends it. Unlisted (unknown or unsubscribed)
        # types get no alert and keep the log-and-200 behaviour.
        background_tasks.add_task(_send_event_alert, settings, event)

    if event_type == _EVENT_CHECKOUT_COMPLETED:
        # Deliberate no-op: checkout completion is NOT a fulfilment event —
        # invoice.paid is the authoritative "money received" signal. Stripe
        # sends both for a card-paid subscription; fulfilling on both would
        # generate two licence keys for one purchase. Log for observability
        # and return without dispatching.
        _log.info("stripe.webhook.checkout_completed_noop event_id=%s", event["id"])
        return StripeWebhookResponse(received=True, event_id=event["id"])

    if event_type in _FULFILMENT_EVENTS:
        await _dispatch_fulfilment(background_tasks, settings, event)
    else:
        _log.info("stripe.webhook.unhandled_event event=%s event_id=%s", event_type, event["id"])

    return StripeWebhookResponse(received=True, event_id=event["id"])
